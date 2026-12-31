"""SQLite writer failures, concurrent consumers and overlapping daily deliveries."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from freezegun import freeze_time
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models import Base, Module, PushBatch, PushOutbox, PushPool, PushRecord, RingLog
from app.services import maintenance, push_delivery as delivery, push_lock, push_outbox as outbox, push_pool, push_state
from app.services.lock_registry import KeyLockRegistry
from app.services.ring_log import RingLogStore


@pytest.fixture
async def env(tmp_path, monkeypatch):
    path = tmp_path / "delivery.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    store = RingLogStore()
    store._path = path
    await asyncio.to_thread(store.initialize)
    for component in (outbox, delivery, push_state, push_pool, maintenance):
        monkeypatch.setattr(component, "SessionLocal", sessions)
    monkeypatch.setattr(push_lock, "_locks", KeyLockRegistry[str]())
    monkeypatch.setattr(outbox, "ring_log", store)
    monkeypatch.setattr(maintenance, "ring_log", store)
    monkeypatch.setattr(delivery, "ring_log", store)
    monkeypatch.setattr(settings, "timezone", "Asia/Shanghai")
    monkeypatch.setattr(settings, "push_retry_attempts", 1)
    monkeypatch.setattr(settings, "push_retry_base_seconds", 0)
    monkeypatch.setattr(delivery, "load_push_config", AsyncMock(return_value={"channel": "fake", "config": {}}))
    monkeypatch.setattr(delivery, "load_unified_settings", AsyncMock(return_value={
        "timeout_enabled": True, "timeout_time": "13:00",
    }))
    send = AsyncMock(return_value={"sent": True})
    monkeypatch.setattr(delivery, "send_message", send)
    try:
        yield SimpleNamespace(db=sessions, store=store, path=path, send=send, engine=engine)
    finally:
        await asyncio.to_thread(store.close)
        await engine.dispose()


async def _enqueue(env):
    async with env.db.begin() as db:
        outbox.enqueue(db, idempotency_key="stable", kind="audit", message="stored once")


async def _audit_state(env):
    await env.store.flush_async()
    async with env.db() as db:
        row = (await db.scalars(select(PushOutbox))).one()
        logs = list(await db.scalars(select(RingLog).where(RingLog.scope_type == "push")))
        return row, logs


async def test_writer_commit_failure_is_retryable(env, monkeypatch):
    await _enqueue(env)
    failed = threading.Event()

    class FailingCommit(sqlite3.Connection):
        def commit(self) -> None:
            assert self.in_transaction and self.execute("SELECT count(*) FROM ring_logs").fetchone()[0] == 1
            failed.set()
            raise sqlite3.OperationalError("injected audit commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(env.store, "_connect", lambda: sqlite3.connect(env.path, factory=FailingCommit))
        result = await outbox.drain()
        row, logs = await _audit_state(env)
        assert failed.is_set() and not logs
        assert (result, row.status, row.attempts, row.processed_at) == (0, "pending", 1, None)
        assert "injected audit commit failure" in row.last_error
    assert await outbox.drain() == 1
    row, logs = await _audit_state(env)
    assert row.status == "processed" and row.last_error is None
    assert len(logs) == 1 and row.audit_seq == logs[0].seq and logs[0].text == row.message
    assert not env.store.stats()["writer_failed"]


async def test_concurrent_drains_claim_before_writing(env, monkeypatch):
    await _enqueue(env)
    entered, resume = threading.Event(), threading.Event()
    original = env.store.append_push
    calls = []

    def paused(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            entered.set()
            assert resume.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(env.store, "append_push", paused)
    first = asyncio.create_task(outbox.drain())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        other = await asyncio.wait_for(outbox.drain(), 3)
    finally:
        resume.set()
        done = await first
    row, logs = await _audit_state(env)
    assert (done, other, len(calls), len(logs), row.status) == (1, 0, 1, 1, "processed")


@pytest.mark.parametrize("evict", [False, True])
async def test_restart_after_commit_before_ack(env, monkeypatch, evict):
    await _enqueue(env)
    committed, resume = threading.Event(), threading.Event()
    original = env.store.append_push

    def interrupted(*args, **kwargs):
        seq = original(*args, **kwargs)
        env.store.flush()
        committed.set()
        assert resume.wait(5)
        return seq

    with monkeypatch.context() as patch:
        patch.setattr(env.store, "append_push", interrupted)
        consumer = asyncio.create_task(outbox.drain())
        try:
            assert await asyncio.to_thread(committed.wait, 5)
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer
        finally:
            resume.set()
    row, logs = await _audit_state(env)
    assert row.status != "processed" and len(logs) == 1
    if evict:
        async with env.db.begin() as db:
            await db.execute(delete(RingLog))
    await asyncio.to_thread(env.store.close)
    await asyncio.to_thread(env.store.initialize)
    with freeze_time(datetime.now(timezone.utc) + timedelta(hours=1), real_asyncio=True):
        assert await outbox.drain() == 1
    row, replayed = await _audit_state(env)
    assert [log.seq for log in replayed] == ([] if evict else [logs[0].seq])
    assert row.status == "processed" and row.audit_seq == logs[0].seq


async def _due(env, *, skipped=False):
    cycle = push_pool.cycle_id_for()
    now = datetime.now(timezone.utc)
    async with env.db.begin() as db:
        db.add(Module(id=1, name="x", key="x", enabled=True, push_unified=True))
        db.add(PushBatch(id=1, cycle_id=cycle, status="pending", expected_count=1,
                         idempotency_key=f"unified:{cycle}", trigger_at=now - timedelta(hours=1),
                         timeout_at=now.replace(hour=5, minute=0, second=0, microsecond=0)))
        db.add(PushPool(cycle_id=cycle, module_id=1, module_key="x", module_name="x",
                        status="skipped" if skipped else "pending"))
    return cycle


@pytest.mark.parametrize("ok", [True, False])
async def test_sweep_counts_real_result_and_emits_one_completion(env, ok):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        await _due(env)
        env.send.return_value = {"sent": ok, "error": None if ok else "unavailable"}
        stats = await delivery.flush_due_batches()
        row, logs = await _audit_state(env)
        complete = [log for log in logs if log.text.startswith("统一汇总完成")]
        assert [(log.text, log.level, log.ref_type, log.ref_id) for log in complete] == [
            (row.message, "INFO" if ok else "ERROR", "push", 1),
        ]
        assert row.status == "processed"
        assert (stats.sent, stats.failed, stats.noop, stats.total_processed) == (int(ok), int(not ok), 0, 1)
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.delivery_claim_token is None and batch.delivery_started_at is None
            assert batch.details_cleared is ok
            assert await db.scalar(select(func.count()).select_from(PushPool)) == int(not ok)


async def test_sweep_classifies_failed_primary_then_fallback_once(env):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        env.send.return_value = {"sent": False, "error": "offline"}
        stats = await delivery.flush_due_batches()
        assert (stats.sent, stats.failed, stats.retried) == (0, 1, 0)
        clock.tick(timedelta(hours=1))
        env.send.return_value = {"sent": True}
        stats = await delivery.flush_due_batches()
        assert (stats.sent, stats.failed, stats.retried) == (1, 0, 1)
        assert not await delivery.flush_batch(cycle, mode="timeout")
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.status == "timeout" and batch.details_cleared
            assert await db.scalar(select(PushPool)) is None
            assert len(list(await db.scalars(select(PushRecord)))) == 2


async def test_fallback_failure_keeps_details_after_nine_minutes(env):
    with freeze_time("2026-05-07 13:01:00+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        env.send.return_value = {"sent": False, "error": "offline"}
        assert await delivery.flush_batch(cycle, mode="timeout") is True
        clock.tick(timedelta(minutes=9))
        stats = await delivery.flush_due_batches()
        assert not await delivery.flush_batch(cycle, mode="timeout")
        assert stats.total_processed == stats.retried == 0 and env.send.await_count == 1
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.status == "failed" and not batch.details_cleared and batch.error == "offline"
            assert batch.timeout_count == 1 and batch.delivery_started_at is None
            assert (await db.scalar(select(PushPool))).status == "timeout"
        clock.tick(timedelta(days=1))
        assert (await delivery.flush_due_batches()).expired == 1
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.status == "expired" and batch.details_cleared and batch.timeout_count == 1
            assert await db.scalar(select(PushPool)) is None


@pytest.mark.parametrize("takeover", [False, True])
async def test_timeout_cannot_race_main_or_be_overwritten(env, monkeypatch, takeover):
    entered, resume = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(settings, "push_retry_attempts", 2)

    async def send(*_args, **_kwargs):
        if not entered.is_set():
            entered.set()
            await resume.wait()
            return {"sent": not takeover}
        return {"sent": True}

    env.send.side_effect = send
    with freeze_time("2026-05-07 12:59:59+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        first = asyncio.create_task(delivery.flush_batch(cycle))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not push_lock.get_cycle_lock(cycle).locked()
            clock.tick(timedelta(hours=1) if takeover else timedelta(seconds=1))
            stats = await delivery.flush_due_batches()
        finally:
            resume.set()
            result = await first
        assert result is not takeover
        assert (stats.sent, stats.failed, stats.retried) == (int(takeover), 0, int(takeover))
        assert stats.contended == int(not takeover)
        assert env.send.await_count == 1 + int(takeover)
        assert {call.kwargs["idempotency_key"] for call in env.send.await_args_list} == {f"unified:{cycle}"}
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.status == ("timeout" if takeover else "sent") and batch.retry_count == 0
            assert len(list(await db.scalars(select(PushRecord)))) == 1


async def test_interrupted_timeout_can_only_resume_as_timeout(env):
    with freeze_time("2026-05-07 13:02:00+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        async with env.db.begin() as db:
            start = datetime.now(timezone.utc)
            await db.execute(update(PushBatch).values(delivery_started_at=start,
                             delivery_claim_token="lost", timeout_attempted_at=start))
        assert not await delivery.flush_batch(cycle)
        clock.tick(timedelta(hours=1))
        assert not await delivery.flush_batch(cycle)
        stats = await delivery.flush_due_batches()
        assert stats.sent == stats.retried == 1 and env.send.await_count == 1
        async with env.db() as db:
            assert (await db.get(PushBatch, 1)).status == "timeout"


async def test_noop_sweep_is_neither_failed_nor_sent(env):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        await _due(env, skipped=True)
        stats = await delivery.flush_due_batches()
        assert (stats.noop, stats.failed, stats.sent) == (1, 0, 0)
        env.send.assert_not_awaited()


async def test_delivery_remains_successful_if_outbox_ack_is_interrupted(env, monkeypatch):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        await _due(env)
        with monkeypatch.context() as patch:
            patch.setattr(outbox, "_finish_claim", AsyncMock(side_effect=RuntimeError("injected ack interruption")))
            stats = await delivery.flush_due_batches()
            assert stats.sent == 1 and stats.failed == 0
        await delivery.flush_due_batches()
        row, logs = await _audit_state(env)
        assert row.status == "processed"
        assert len([log for log in logs if log.text.startswith("统一汇总完成")]) == 1
        env.send.assert_awaited_once()


async def test_lost_timeout_replays_its_original_plan_after_setting_changes(env, monkeypatch):
    with freeze_time("2026-05-07 13:01:00+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        env.send.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await delivery.flush_batch(cycle, mode="timeout")
        changed = AsyncMock(return_value={"timeout_enabled": False, "timeout_time": "19:30"})
        monkeypatch.setattr(delivery, "load_unified_settings", changed)
        clock.tick(timedelta(hours=1))
        env.send.side_effect = None
        stats = await delivery.flush_due_batches()
        assert stats.sent == stats.retried == 1 and env.send.await_count == 2
        async with env.db() as db:
            assert (await db.get(PushBatch, 1)).status == "timeout"


async def test_old_consumer_cannot_ack_or_overwrite_an_expired_claim(env):
    await _enqueue(env)
    with freeze_time("2026-05-07 13:01:00+08:00", real_asyncio=True) as clock:
        first = await outbox._claim(1, "first")
        clock.tick(timedelta(minutes=6))
        second = await outbox._claim(1, "second")
        assert len(first) == len(second) == 1
        await asyncio.to_thread(env.store.append_push, "old", audit_event=("stable", "first"))
        assert await outbox._finish_claim("first", first, {}) == 0
        row, logs = await _audit_state(env)
        assert not logs and row.claim_token == "second" and row.audit_seq is None
        await asyncio.to_thread(env.store.append_push, "new", audit_event=("stable", "second"))
        assert await outbox._finish_claim("second", second, {}) == 1
        row, logs = await _audit_state(env)
        assert row.status == "processed" and [log.text for log in logs] == ["new"]


async def test_lease_snapshot_rolls_back_if_the_claim_cannot_commit(env):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        cycle = await _due(env)
        from sqlalchemy.exc import IntegrityError
        async with env.db.begin() as db:
            await (await db.connection()).exec_driver_sql(
                "CREATE TRIGGER fail_summary BEFORE UPDATE OF summary ON push_batches "
                "BEGIN SELECT RAISE(ABORT, 'injected claim failure'); END"
            )
        with pytest.raises(IntegrityError, match="injected claim failure"):
            await delivery.flush_batch(cycle)
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.delivery_claim_token is None and batch.delivery_started_at is None
            assert batch.status == "pending" and batch.summary is None
            assert (await db.scalar(select(PushPool))).status == "pending"
            assert await db.scalar(select(PushRecord)) is None
        env.send.assert_not_awaited()


async def test_upgrade_distinguishes_confirmed_and_interrupted_legacy_claims(tmp_path):
    from app.migrations import _migrate_push_columns

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    try:
        async with engine.begin() as conn:
            sql = conn.exec_driver_sql
            await sql("CREATE TABLE push_outbox(id INTEGER PRIMARY KEY, status TEXT, message TEXT)")
            await sql("INSERT INTO push_outbox VALUES (1,'pending','before'), (2,'processed','done')")
            await sql("CREATE TABLE push_pool (cycle_id TEXT)")
            await sql("CREATE TABLE push_batches(id INTEGER PRIMARY KEY, cycle_id TEXT, status TEXT, "
                      "delivery_started_at DATETIME, delivery_claim_token TEXT, timeout_attempted_at DATETIME, "
                      "flushed_at DATETIME, details_cleared BOOLEAN)")
            await sql("INSERT INTO push_batches VALUES "
                      "(1,'2026-05-01','failed','12:00','a',NULL,'12:02',0),"
                      "(2,'2026-05-02','failed','13:00','b','13:00','13:01',0),"
                      "(3,'2026-05-03','failed','13:00','c','13:00','12:02',0),"
                      "(4,'2026-05-04','pending','12:00','d',NULL,NULL,0)")
            await sql("INSERT INTO push_pool VALUES ('2026-05-01'), ('2026-05-03'), ('2026-05-04')")
            for _ in range(2):
                await _migrate_push_columns(conn)
                assert [row[2] for row in (await sql(
                    "PRAGMA index_info(ix_push_outbox_retention)"
                )).all()] == ["status", "processed_at", "id"]
                assert (await sql("SELECT status,message,level,batch_id,audit_seq,claim_token,claimed_at "
                                  "FROM push_outbox ORDER BY id")).all() == [
                    ("pending", "before", "INFO", None, None, None, None),
                    ("processed", "done", "INFO", None, None, None, None),
                ]
                assert (await sql("SELECT delivery_claim_token,delivery_started_at,details_cleared "
                                  "FROM push_batches ORDER BY id")).all() == [
                    (None, None, 0), (None, None, 1), ("c", "13:00", 0), ("d", "12:00", 0),
                ]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("expired", [False, True])
async def test_supplement_recovery_marks_last_detail_cleared(env, expired):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        cycle = await _due(env)
        async with env.db.begin() as db:
            await db.execute(update(PushBatch).values(status="sent", summary="original", failed_count=1))
            db.add(PushRecord(kind="supplement", cycle_id=cycle, module_id=1, channel="fake", status="pending",
                              created_at=datetime.now(timezone.utc) - timedelta(hours=25)))
        env.send.return_value = {"sent": not expired}
        assert await delivery.recover_pending_supplements() == 1
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert await db.scalar(select(PushPool)) is None
            assert batch.details_cleared and batch.summary == "original" and batch.failed_count == 1
            assert (await db.scalar(select(PushRecord.status))) == ("failed" if expired else "success")


async def test_record_filters_follow_pending_recovery_and_group_delivery(env):
    from app.routers.push import push_records

    async with env.db.begin() as db:
        db.add(PushRecord(kind="group_independent", module_name="group", status="success"))
        db.add(PushRecord(kind="supplement", channel="fake", status="pending",
                          created_at=datetime.now(timezone.utc) - timedelta(minutes=6)))
    params = {"page": 1, "page_size": 15}
    grouped = await push_records(kind="group_independent", status="success", **params)
    assert grouped.total == 1 and grouped.items[0].module_name == "group"
    waiting = await push_records(kind="supplement", status="pending", **params)
    assert waiting.total == 1
    assert await delivery.recover_pending_supplements() == 1
    assert (await push_records(kind=None, status="pending", **params)).total == 0
    sent = await push_records(kind="supplement", status="success", **params)
    assert sent.total == 1 and sent.items[0].id == waiting.items[0].id


async def test_retention_uses_confirmed_time_in_short_batches(env, monkeypatch):
    monkeypatch.setattr(outbox, "PROCESSED_BATCH_SIZE", 2, raising=False)
    now = datetime(2026, 7, 1, tzinfo=timezone.utc)
    boundary = now - timedelta(days=30)
    old = boundary - timedelta(microseconds=1)

    def row(key, **values):
        defaults = dict(status="processed", processed_at=old, audit_seq=1,
                        created_at=now - timedelta(days=90))
        return PushOutbox(idempotency_key=key, message=f"audit {key}", **{**defaults, **values})

    async with env.db.begin() as db:
        db.add_all([row(f"expired-{i}") for i in range(5)])
        db.add_all([
            row("boundary", processed_at=boundary), row("recent", processed_at=now),
            row("unconfirmed", audit_seq=None), row("undated", processed_at=None),
            row("claimed", claim_token="held"), row("claimed-at", claimed_at=now),
            row("pending", status="pending", audit_seq=None),
            row("processing", status="processing", claimed_at=now, claim_token="other", audit_seq=None),
            row("dead", status="dead", created_at=now, audit_seq=None),
        ])
    batches = []

    @event.listens_for(env.engine.sync_engine, "before_cursor_execute")
    def count(conn, cursor, statement, params, context, multiple):
        if statement.startswith("DELETE FROM push_outbox"):
            batches.append(id(conn))

    async def keys():
        async with env.db() as db:
            return set(await db.scalars(select(PushOutbox.idempotency_key)))

    with freeze_time(now, real_asyncio=True) as clock:
        await maintenance.purge_old_logs(days=60)
        assert len(await keys()) == 14
        batches.clear()
        await maintenance.purge_old_logs(days=1)
        assert len(batches) == 3
        retained = {"boundary", "recent", "unconfirmed", "undated", "claimed", "claimed-at",
                    "pending", "processing", "dead"}
        assert await keys() == retained
        await maintenance.purge_old_logs(days=1)
        assert await keys() == retained
        clock.tick(timedelta(microseconds=1))
        await maintenance.purge_old_logs(days=1)
        assert await keys() == retained - {"boundary"}
        assert await outbox.drain() == 1  # Pending recovered. The other claim is still active.
        clock.tick(timedelta(minutes=6))
        assert await outbox.drain() == 1
        async with env.db() as db:
            assert await db.scalar(select(func.count()).select_from(RingLog)) == 2


async def test_replay_inside_retention_reuses_receipt_until_expiry(env):
    with freeze_time("2026-01-01 01:00:00+00:00", real_asyncio=True) as clock:
        await _enqueue(env)
        assert await outbox.drain() == 1
        original, logs = await _audit_state(env)
        assert len(logs) == 1
        clock.tick(timedelta(days=29))
        await maintenance.purge_old_logs(days=1)
        async with env.db.begin() as db:
            await db.execute(update(PushOutbox).values(status="processing", claim_token="lost"))
        clock.tick(timedelta(days=2))
        await maintenance.purge_old_logs(days=1)
        assert await outbox.drain() == 1
        row, replayed = await _audit_state(env)
        assert not replayed and row.audit_seq == original.audit_seq
        assert row.status == "processed" and row.processed_at > original.processed_at
        assert await outbox.cleanup_processed_outbox() == 0
        clock.tick(timedelta(days=40))
        assert await outbox.cleanup_processed_outbox() == 1
        assert await outbox.cleanup_processed_outbox() == 0


async def test_queue_number_without_a_receipt_does_not_confirm_audit(env, monkeypatch):
    await _enqueue(env)
    monkeypatch.setattr(env.store, "append_push", lambda *_args, **_kwargs: 42)
    for _ in range(outbox.MAX_OUTBOX_ATTEMPTS):
        assert await outbox.drain() == 0
    row, logs = await _audit_state(env)
    assert not logs and row.audit_seq is None and row.status == "dead"
    assert row.attempts == outbox.MAX_OUTBOX_ATTEMPTS and row.claim_token is None


async def test_sweep_cannot_restore_invalidated_timeout(env, monkeypatch):
    with freeze_time("2026-05-07 13:01:00+08:00", real_asyncio=True):
        cycle = await _due(env)

        async def change_schedule(db):
            async with env.db.begin() as editor:
                await push_state.invalidate_report_time(editor, cycle)
            return {"timeout_enabled": True, "timeout_time": "12:55"}

        monkeypatch.setattr(delivery, "load_unified_settings", change_schedule)
        await delivery.flush_due_batches()
        env.send.assert_not_awaited()
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.trigger_at is None and batch.timeout_at is None
            assert (await db.scalar(select(PushPool.status))) == "pending"


@pytest.mark.parametrize("sent", [False, True])
async def test_late_result_during_delivery_has_separate_supplement_outcome(env, monkeypatch, sent):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        cycle = await _due(env)

        async def late_result(*args, **kwargs):
            if str(kwargs.get("idempotency_key")).startswith("supplement:"):
                raise RuntimeError("supplement unavailable")
            async with env.db() as db:
                decision = await push_state.apply_or_probe(db, cycle, 1, {"status": "success", "message": "late"})
                assert decision.applied
            return {"sent": sent}

        env.send.side_effect = late_result
        stats = await delivery.flush_due_batches()
        assert (stats.sent, stats.failed) == (int(sent), int(not sent))
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert (await db.scalar(select(PushPool.status))) == "success"
            assert not batch.details_cleared
            if sent:
                assert env.send.await_count == 2
                record = await db.scalar(select(PushRecord).where(PushRecord.kind == "supplement"))
                assert record.status == "pending" and "RuntimeError" in record.error
                assert batch.status == "sent" and batch.failed_count == 1
                assert await db.scalar(select(PushOutbox.id).where(PushOutbox.kind == "supplement_failed"))
            else:
                env.send.assert_awaited_once()
                assert await db.scalar(select(PushRecord).where(PushRecord.kind == "supplement")) is None
                assert batch.status == "failed" and batch.success_count == 1 and batch.failed_count == 0


async def test_oversize_audit_does_not_rollback_other_queued_logs(env, monkeypatch):
    await _enqueue(env)
    entered, queued, release = threading.Event(), threading.Event(), threading.Event()
    write = env.store._write_batch
    put = env.store._queue.put_nowait

    def pause(items):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        write(items)

    def observe(item):
        put(item)
        if item.receipt is not None:
            queued.set()

    monkeypatch.setattr(env.store, "_write_batch", pause)
    monkeypatch.setattr(env.store._queue, "put_nowait", observe)
    with monkeypatch.context() as patch:
        patch.setattr(settings, "ring_push_max_bytes", 3)
        await asyncio.to_thread(env.store.append_system, "INFO", "first")
        assert await asyncio.to_thread(entered.wait, 5)
        consumer = asyncio.create_task(outbox.drain())
        try:
            assert await asyncio.to_thread(queued.wait, 5)
            await asyncio.to_thread(env.store.append_system, "INFO", "second")
        finally:
            release.set()
        assert await consumer == 0
        row, logs = await _audit_state(env)
        assert row.status == "pending" and row.audit_seq is None and not logs
        async with env.db() as db:
            assert list(await db.scalars(select(RingLog.text).where(RingLog.scope_type == "system")
                                         .order_by(RingLog.seq))) == ["first", "second"]
    assert await outbox.drain() == 1


async def test_attempt_logging_error_does_not_change_actual_delivery(env, monkeypatch):
    append = env.store.append_push

    def fail_attempt(message, *args, **kwargs):
        if message.startswith("统一汇总 attempt="):
            raise RuntimeError("attempt log failed")
        return append(message, *args, **kwargs)

    monkeypatch.setattr(env.store, "append_push", fail_attempt)
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        await _due(env)
        stats = await delivery.flush_due_batches()
        assert stats.sent == 1 and stats.failed == 0
        row, logs = await _audit_state(env)
        assert row.status == "processed" and len(logs) == 1 and "status=sent" in logs[0].text
        env.send.assert_awaited_once()


async def test_lease_covers_connection_time_across_inner_retries(env, monkeypatch):
    monkeypatch.setattr(settings, "push_http_timeout_seconds", 1)
    monkeypatch.setattr(settings, "push_connect_timeout_seconds", 60)
    monkeypatch.setattr(settings, "push_retry_attempts", 3)
    now = datetime.now(timezone.utc)
    batch = PushBatch(status="pending", delivery_started_at=now - timedelta(seconds=300),
                      delivery_claim_token="held", timeout_at=now)
    assert not push_state.can_deliver(batch, now, timeout=True)
    assert push_state.can_deliver(batch, now + timedelta(hours=1), timeout=True)


def test_delivery_does_not_import_the_pool_facade():
    import ast
    from pathlib import Path

    tree = ast.parse(Path(delivery.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = [name.name for name in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
            assert not any(name.split(".")[-1] == "push_pool" for name in modules)


@pytest.mark.parametrize("group", [True, False])
@pytest.mark.parametrize("mode, sent", [("single", True), ("single", False), ("none", False)])
async def test_supplement_facade_preserves_message_and_mode(env, monkeypatch, group, mode, sent):
    from app.services import push

    config = {"channel": "fake", "config": {}, "title_template": "{module_name}",
              "body_template": "{account} / {result} / {details}"}
    monkeypatch.setattr(settings, "push_after_flush_mode", mode)
    monkeypatch.setattr(push, "SessionLocal", env.db)
    monkeypatch.setattr(push, "ring_log", env.store)
    monkeypatch.setattr(delivery, "load_push_config", AsyncMock(return_value=config))
    monkeypatch.setattr(push, "load_push_config", AsyncMock(return_value=config))
    monkeypatch.setattr(push, "send_message", env.send)
    env.send.return_value = {"sent": sent, "channel": "fake"}
    cycle = "2026-05-07"
    if group:
        result = await push_pool._send_group_supplement(2, "group", cycle, "success", "ok", "info")
    else:
        result = await push_pool._supplement_after_flush(1, "m1", "module", cycle, "schedule", "success", "ok")
    assert result is sent
    if mode == "none":
        env.send.assert_not_awaited()
    else:
        env.send.assert_awaited_once()
        title, body = env.send.await_args.args[2:4]
        assert title == ("group" if group else "module")
        expected = "分组 / ok / info\n" if group else "— / ok / "
        assert body.startswith(expected + "批次 " + cycle + " 已汇总，补发")
        if group:
            assert body.endswith("本次组级结果")
        else:
            assert body.endswith("本条手动补执行结果")


@pytest.mark.parametrize("original,current,reported,attempts,expected", [
    ("route_a", "route_b", None, 0, "pending"),
    ("route_a", "none", None, 0, "pending"),
    ("none", "route_b", None, 0, "pending"),
    ("route_a", "route_a", "route_b", 1, "pending"),
    ("route_a", "route_a", "route_a", 1, "success"),
])
async def test_recover_only_original_legacy_channel(env, monkeypatch, original, current, reported, attempts, expected):
    async with env.db.begin() as db:
        db.add(PushRecord(kind="supplement", channel=original, status="pending", title="t", body="b",
                          created_at=datetime.now(timezone.utc) - timedelta(minutes=6)))
    monkeypatch.setattr(delivery, "load_push_config", AsyncMock(return_value={"channel": current, "config": {}}))
    env.send.return_value = {"sent": True, "channel": reported}
    assert await delivery.recover_pending_supplements() == attempts
    assert env.send.await_count == attempts
    async with env.db() as db:
        item = await db.scalar(select(PushRecord))
        assert item.channel == original and item.status == expected
        if expected == "pending":
            assert item.error and "渠道" in item.error
        else:
            assert not item.error


@pytest.mark.parametrize("change", ["target", "template", "timeout", "unchanged"])
async def test_config_revision_binds_destination_not_timeout_or_template(env, change):
    from app.models import User
    from app.services import push

    async with env.db.begin() as db:
        db.add(User(id=1, username="owner", password_hash="unused"))
    async with env.db() as db:
        first = await push.save_push_config(db, "bark", {"key": "dummy-address"}, "t", "b")
        if change == "timeout":
            await push.save_unified_settings(db, timeout_enabled=True, timeout_time="21:00")
        else:
            await push.save_push_config(db, "bark", {"key": "changed" if change == "target" else "dummy-address"},
                                        "t-new" if change == "template" else "t", "b")
        current = await push.load_push_config(db)
    assert first["config_revision"] and "dummy-address" not in first["config_revision"]
    assert (first["config_revision"] == current["config_revision"]) == (change != "target")
    assert "config_revision" not in await asyncio.to_thread(push.public_push_config, current)


async def test_pending_revision_rejects_same_channel_different_destination(env, monkeypatch):
    config = {"channel": "route_a", "config": {"key": "dummy-address"}, "config_revision": "r1",
              "title_template": "{module_name}", "body_template": "{details}"}
    monkeypatch.setattr(delivery, "load_push_config", AsyncMock(return_value=config))
    env.send.return_value = {"sent": False, "error": "temporarily unavailable"}
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True) as clock:
        assert not await delivery._supplement_after_flush(1, "m", "M", "2026-05-07", "schedule", "success", "ok")
        clock.tick(360)
        config.update(config_revision="r2", config={"key": "other-address"})
        env.send.return_value = {"sent": True}
        assert await delivery.recover_pending_supplements() == 0
        async with env.db() as db:
            row = await db.scalar(select(PushRecord))
            assert row.config_revision == "r1" and row.status == "pending" and "配置" in row.error
            assert "dummy-address" not in str(row.__dict__)
        env.send.assert_awaited_once()


async def test_supplement_upgrade_legacy_database_is_idempotent(tmp_path):
    from app.migrations import _add_supplement_columns
    from sqlalchemy import inspect

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE push_pool(id INTEGER PRIMARY KEY)")
            await connection.exec_driver_sql("CREATE TABLE push_records(id INTEGER PRIMARY KEY, channel TEXT, status TEXT)")
            await connection.exec_driver_sql("INSERT INTO push_records VALUES(1, 'route_a', 'pending')")
            for _ in range(2):
                await connection.run_sync(_add_supplement_columns)
            columns = await connection.run_sync(lambda c: inspect(c).get_columns("push_records"))
            pool = await connection.run_sync(lambda c: inspect(c).get_columns("push_pool"))
            assert "owner_created_at" in {c["name"] for c in pool}
            assert {"owner_created_at", "config_revision", "claim_token", "claimed_at", "supplement_pool_id", "supplement_group_id"} <= {c["name"] for c in columns}
            row = (await connection.exec_driver_sql("SELECT channel,status,config_revision,claim_token FROM push_records")).one()
            assert row == ("route_a", "pending", None, None)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("mode", ["single", "none"])
@pytest.mark.parametrize("fallback", [False, True])
async def test_restart_after_report_commit_recovers_only_scheduled_rows(env, monkeypatch, mode, fallback):
    from app.models import ModuleGroup, ModuleGroupMember
    from app.services import push_supplements as supplements

    monkeypatch.setattr(settings, "push_after_flush_mode", mode)
    config = {"channel": "fake", "config_revision": "rev", "config": {},
              "title_template": "{module_name}", "body_template": "{details}"}
    monkeypatch.setattr(delivery, "load_push_config", AsyncMock(return_value=config))
    with freeze_time("2026-05-07 23:59:50+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        async with env.db.begin() as db:
            await db.execute(update(PushBatch).values(expected_count=3))
            db.add(ModuleGroup(id=1, name="group", type="execution", push_unified=True))
            db.add(ModuleGroupMember(module_id=2, group_id=1, position=0))
            for mid in (2, 3):
                db.add(Module(id=mid, key=f"m{mid}", name=f"m{mid}", enabled=True, push_unified=True))
                db.add(PushPool(cycle_id=cycle, module_id=mid, module_key="group:1" if mid == 2 else "m3",
                                module_name="group" if mid == 2 else "retry", group_id=1 if mid == 2 else None,
                                status="pending"))

        async def arrive(*args, **kwargs):
            for mid, trigger in [(1, "schedule"), (3, "retry")]:
                async with env.db() as db:
                    decision = await push_state.apply_or_probe(db, cycle, mid, {"trigger": trigger, "status": "success", "message": "late"})
                    assert decision.applied
            await push_pool.record_group_unified_result(1, cycle_id=cycle, status="success", message="group late", details="group detail")
            return {"sent": True, "channel": "fake"}

        env.send.side_effect = arrive
        with monkeypatch.context() as patch:
            patch.setattr(delivery, "_drain_committed_audits", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await delivery.flush_batch(cycle, mode="timeout" if fallback else "main")
        env.send.assert_awaited_once()
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            snapshot = (batch.status, batch.summary, batch.expected_count, batch.failed_count, batch.timeout_count)
            assert snapshot[0] == ("timeout" if fallback else "sent")
            assert "late" not in batch.summary and not batch.details_cleared
            assert await db.scalar(select(func.count()).select_from(PushPool)) == 2
            pending = list(await db.scalars(select(PushRecord).where(PushRecord.status == "pending")))
            assert len(pending) == (2 if mode == "single" else 0)
            if pending:
                assert {r.supplement_group_id for r in pending} == {None, 1}
                assert {r.module_id for r in pending} == {None, 1}
                assert {r.config_revision for r in pending} == {"rev"}
                assert all(r.batch_id == 1 and r.supplement_pool_id and r.channel == "fake" for r in pending)
                assert len({r.idempotency_key for r in pending}) == 2
                assert {r.idempotency_key for r in pending} == {
                    supplements.business_key(cycle, 1, None, (await db.get(Module, 1)).created_at),
                    supplements.business_key(cycle, None, 1, (await db.get(ModuleGroup, 1)).created_at),
                }
        # Audit recovery cannot deliver, create, or acknowledge a supplement.
        await env.engine.dispose()
        clock.tick(15)
        await outbox.drain()
        env.send.assert_awaited_once()
        env.send.side_effect = None
        env.send.return_value = {"sent": True, "channel": "fake"}
        recovered = await asyncio.gather(*(delivery.recover_pending_supplements() for _ in range(3)))
        assert sum(recovered) == len(pending)
        assert await delivery.recover_pending_supplements() == 0
        assert not await delivery.flush_batch(cycle)
        assert env.send.await_count == 1 + len(pending)
        assert {c.kwargs["idempotency_key"] for c in env.send.await_args_list[1:]} == {r.idempotency_key for r in pending}
        if pending:
            assert any("group detail" in c.args[3] for c in env.send.await_args_list)
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert (batch.status, batch.summary, batch.expected_count, batch.failed_count, batch.timeout_count) == snapshot
            assert batch.details_cleared == bool(pending)
            assert await db.scalar(select(func.count()).select_from(PushPool)) == (0 if pending else 2)
            assert list(await db.scalars(select(PushRecord.status))) == ["success"] * (1 + len(pending))


async def test_claim_timeout_reuses_key_and_rejects_old_owner(env):
    from app.services import push_supplements as supplements

    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        async with env.db.begin() as db:
            await db.execute(update(PushBatch).values(status="sent"))
            db.add(PushRecord(kind="supplement", channel="fake", status="pending", cycle_id=cycle,
                              idempotency_key="stable", module_id=1, supplement_pool_id=1,
                              next_attempt_at=datetime.now(timezone.utc)))
        async with env.db.begin() as db:
            old = await supplements.claim(db, 1)
        assert await delivery.recover_pending_supplements() == 0
        clock.tick(301)
        assert await delivery.recover_pending_supplements() == 1
        env.send.assert_awaited_once()
        assert env.send.await_args.kwargs["idempotency_key"] == "stable"
        async with env.db.begin() as db:
            assert not await supplements.finish(db, old, {"sent": False})
            assert (await db.get(PushRecord, 1)).status == "success"
            assert await db.scalar(select(PushPool.id)) is None


async def test_repeated_terminal_result_shares_business_key(env, monkeypatch):
    config = {"channel": "fake", "config": {}, "title_template": "{module_name}", "body_template": "{details}"}
    monkeypatch.setattr(delivery, "load_push_config", AsyncMock(return_value=config))
    cycle = await _due(env)
    async with env.db.begin() as db:
        await db.execute(update(PushBatch).values(status="sent", summary="original"))
        await db.execute(delete(PushPool))
    await asyncio.gather(*(push_pool.record_unified_result(1, cycle_id=cycle, trigger="schedule", status="success",
                                                           message="same", details="body") for _ in range(4)))
    env.send.assert_awaited_once()
    async with env.db() as db:
        assert (await db.scalars(select(PushRecord.status))).one() == "success"
        assert (await db.get(PushBatch, 1)).summary == "original"


async def test_reporting_and_supplement_registration_roll_back_together(env, monkeypatch):
    from app.services import push_supplements as supplements

    cycle = await _due(env)
    register = supplements.register

    async def late(*args, **kwargs):
        async with env.db() as db:
            assert (await push_state.apply_or_probe(db, cycle, 1, {"status": "success"})).applied
        return {"sent": True}

    async def interrupted(db, config, **kwargs):
        assert await register(db, config, **kwargs) is not None
        raise RuntimeError("stop before commit")

    env.send.side_effect = late
    monkeypatch.setattr(supplements, "register", interrupted)
    with pytest.raises(RuntimeError, match="stop before commit"):
        await delivery.flush_batch(cycle)
    env.send.assert_awaited_once()
    async with env.db() as db:
        batch = await db.get(PushBatch, 1)
        assert batch.status == "pending" and batch.delivery_claim_token
        assert await db.scalar(select(PushPool.status)) == "success"
        assert await db.scalar(select(PushRecord.id)) is None
        assert await db.scalar(select(PushOutbox.id)) is None


async def test_supplement_lease_covers_configured_request_retries(env, monkeypatch):
    from app.services import push_supplements as supplements

    monkeypatch.setattr(settings, "push_connect_timeout_seconds", 60)
    monkeypatch.setattr(settings, "push_http_timeout_seconds", 120)
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True) as clock:
        async with env.db.begin() as db:
            db.add(PushRecord(kind="supplement", status="pending", channel="fake",
                              next_attempt_at=datetime.now(timezone.utc)))
        async with env.db.begin() as db:
            assert await supplements.claim(db, 1)
        clock.tick(301)
        assert await delivery.recover_pending_supplements() == 0
        env.send.assert_not_awaited()
        clock.tick(900)
        assert await delivery.recover_pending_supplements() == 1
        env.send.assert_awaited_once()


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("mode", ["single", "none"])
async def test_repeated_failure_or_disabled_supplement_is_idempotent(env, monkeypatch, group, mode):
    monkeypatch.setattr(settings, "push_after_flush_mode", mode)
    env.send.return_value = {"sent": False, "channel": "fake", "error": "offline"}
    cycle = "2026-05-07"

    async def submit():
        if group:
            return await push_pool._send_group_supplement(1, "G", cycle, "failed", "late", "body")
        return await push_pool._supplement_after_flush(1, "m", "M", cycle, "schedule", "failed", "late")

    assert not any(await asyncio.gather(*(submit() for _ in range(3))))
    assert env.send.await_count == int(mode == "single")
    async with env.db() as db:
        if mode == "single":
            assert (await db.scalars(select(PushRecord.status))).one() == "pending"
        else:
            assert await db.scalar(select(PushRecord.id)) is None
            assert (await db.scalars(select(PushOutbox.kind))).one() == (
                "group_supplement_fail" if group else "supplement_unhandled"
            )


async def test_legacy_detail_cleared_on_success_after_retry(env):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)
        async with env.db.begin() as db:
            await db.execute(update(PushBatch).values(status="sent", summary="original"))
            db.add(PushRecord(kind="supplement", channel="fake", status="pending", cycle_id=cycle, module_id=1,
                              created_at=datetime.now(timezone.utc) - timedelta(minutes=6)))
        env.send.side_effect = [{"sent": False}, {"sent": True}]
        assert await delivery.recover_pending_supplements() == 1
        async with env.db() as db:
            assert await db.scalar(select(PushPool.id)) == 1
        clock.tick(301)
        assert await delivery.recover_pending_supplements() == 1
        async with env.db() as db:
            assert await db.scalar(select(PushPool.id)) is None
            assert (await db.get(PushBatch, 1)).details_cleared
        assert len({c.kwargs["idempotency_key"] for c in env.send.await_args_list}) == 1


async def test_report_destination_switch_before_immediate_supplement_waits_for_original(env, monkeypatch):
    original = {"channel": "fake", "config_revision": "original", "config": {"key": "dummy-address"}}
    changed = {"channel": "other", "config_revision": "new", "config": {"key": "other-address"}}
    config = AsyncMock(return_value=original)
    monkeypatch.setattr(delivery, "load_push_config", config)
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True) as clock:
        cycle = await _due(env)

        async def arrive(*args, **kwargs):
            async with env.db() as db:
                assert (await push_state.apply_or_probe(db, cycle, 1, {"status": "success", "message": "late"})).applied
            config.return_value = changed
            return {"sent": True, "channel": "fake"}

        env.send.side_effect = arrive
        assert await delivery.flush_batch(cycle)
        env.send.assert_awaited_once()
        async with env.db() as db:
            pending = await db.scalar(select(PushRecord).where(PushRecord.kind == "supplement"))
            assert (pending.channel, pending.config_revision, pending.status) == ("fake", "original", "pending")
            assert "渠道已变更" in pending.error and "dummy-address" not in str(pending.__dict__)
            assert await db.scalar(select(PushPool.id)) == pending.supplement_pool_id
        config.return_value = original
        env.send.side_effect = None
        env.send.return_value = {"sent": True, "channel": "fake", "response": "delivered to dummy-address"}
        assert await delivery.recover_pending_supplements() == 0
        clock.tick(301)
        assert await delivery.recover_pending_supplements() == 1
        assert [call.args[0] for call in env.send.await_args_list] == ["fake", "fake"]
        async with env.db() as db:
            saved = await db.get(PushRecord, pending.id)
            assert saved.status == "success" and "dummy-address" not in saved.response
            assert (await db.get(PushBatch, 1)).details_cleared


@pytest.mark.parametrize("trigger", ["retry", "manual", "test"])
async def test_closed_group_report_ignores_other_triggers(env, trigger):
    from app.models import ModuleGroup

    cycle = await _due(env)
    async with env.db.begin() as db:
        await db.execute(update(PushBatch).values(status="sent", summary="original"))
        db.add(ModuleGroup(id=1, type="execution", name="g", push_unified=True))
    await push_pool.record_group_unified_result(1, cycle_id=cycle, status="success", message="ok", details="ok", trigger=trigger)
    env.send.assert_not_awaited()
    async with env.db() as db:
        assert await db.scalar(select(PushRecord.id)) is None
        assert (await db.get(PushBatch, 1)).summary == "original"


@pytest.mark.parametrize("bad", [{"sent": "false"}, {"sent": 1}, {}, {"sent": True, "channel": "elsewhere"}])
async def test_invalid_delivery_receipt_keeps_details(env, bad):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        await _due(env)
        env.send.return_value = bad
        assert (await delivery.flush_due_batches()).failed == 1
        async with env.db() as db:
            assert (await db.get(PushBatch, 1)).status == "failed"
            assert await db.scalar(select(PushPool.id))
            assert await db.scalar(select(PushRecord.status)) == "failed"


@pytest.mark.parametrize("payload", [b"ok\xff", {"ok": True}, object(), "x\x00\ud800"])
async def test_receipt_payload_cannot_lose_success(env, payload):
    with freeze_time("2026-05-07 12:00:00+08:00", real_asyncio=True):
        await _due(env)
        env.send.return_value = {"sent": True, "response": payload, "extra": object()}
        assert (await delivery.flush_due_batches()).sent == 1
        assert (await delivery.flush_due_batches()).sent == 0
        env.send.assert_awaited_once()
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.status == "sent" and batch.delivery_claim_token is None
            record = (await db.scalars(select(PushRecord))).one()
            assert record.status == "success" and isinstance(record.response, str)


@pytest.mark.parametrize("group", [True, False])
async def test_supplement_does_not_reuse_receipt_after_recreation(env, group):
    from app.models import ModuleGroup

    cycle = push_pool.cycle_id_for()
    created = datetime.now(timezone.utc) - timedelta(minutes=5)
    model = ModuleGroup if group else Module

    def make_owner(stamp):
        if group:
            return ModuleGroup(id=1, type="execution", name="G", push_unified=True, created_at=stamp)
        return Module(id=1, key="m", name="M", enabled=True, push_unified=True, created_at=stamp)

    async def callback(stamp):
        report = push_pool.record_group_unified_result if group else push_pool.record_unified_result
        await report(1, cycle_id=cycle, status="success", trigger="schedule", message="ok",
                     details="body", owner_created_at=stamp)

    async with env.db.begin() as db:
        db.add(PushBatch(cycle_id=cycle, status="sent", idempotency_key="done"))
        db.add(make_owner(created))
    await callback(created)
    next_stamp = created + timedelta(minutes=1)
    async with env.db.begin() as db:
        await db.execute(delete(model))
        db.add(make_owner(next_stamp))
    await callback(created)
    assert env.send.await_count == 1
    await asyncio.gather(callback(next_stamp), callback(next_stamp))
    assert env.send.await_count == 2
    async with env.db() as db:
        rows = list(await db.scalars(select(PushRecord)))
        assert {r.owner_created_at for r in rows} == {created, next_stamp}
        assert len({r.idempotency_key for r in rows}) == 2 and all(r.status == "success" for r in rows)


async def test_existing_numeric_supplement_key_is_resumed_once(env):
    from app.services import push_supplements as supplements

    cycle = push_pool.cycle_id_for()
    old_key = supplements.business_key(cycle, 1, None)
    now = datetime.now(timezone.utc)
    async with env.db.begin() as db:
        db.add(Module(id=1, key="m", name="M", created_at=now - timedelta(hours=1)))
        db.add(PushRecord(kind="supplement", module_id=1, module_key="m", status="pending",
                          channel="fake", cycle_id=cycle, idempotency_key=old_key, next_attempt_at=now))
    notify = delivery._supplement_after_flush
    assert not await notify(1, "m", "M", cycle, "schedule", "success", "late")
    assert await delivery.recover_pending_supplements() == 1
    assert await notify(1, "m", "M", cycle, "schedule", "success", "late")
    env.send.assert_awaited_once()
    assert env.send.await_args.kwargs["idempotency_key"] == old_key


async def test_invalid_supplement_receipt_keeps_original_detail(env):
    from app.services import push_supplements as supplements

    cycle = await _due(env)
    async with env.db.begin() as db:
        record_id = await supplements.register(
            db, {"channel": "fake"}, cycle_id=cycle, module_id=1, group_id=None,
            module_key="x", module_name="x", status="failed", message="late", details="", pool_id=1)
    env.send.return_value = {"sent": "false", "response": b"rejected"}
    assert await delivery._deliver_supplement(record_id) is False
    async with env.db() as db:
        assert await db.get(PushPool, 1)
        record = await db.get(PushRecord, record_id)
        assert record.status == "pending" and record.claim_token is None


@pytest.mark.parametrize("early,missing", [(True, False), (False, False), (False, True)])
async def test_cross_day_independent_budget_survives_restart(env, monkeypatch, early, missing):
    from app.models import ModuleSchedule
    from app.services import scheduler

    monkeypatch.setattr(scheduler, "SessionLocal", env.db)
    monkeypatch.setattr(scheduler.scheduler_service, "refresh_unified_sweep", AsyncMock())
    with freeze_time("2026-05-07 23:59:00+08:00", real_asyncio=True) as clock:
        cycle = push_pool.cycle_id_for()
        start = datetime.now(timezone.utc)
        deadline = start + timedelta(seconds=300)
        async with env.db.begin() as db:
            db.add(Module(id=1, key="x", name="X", enabled=True, push_unified=True, execution_timeout_seconds=300))
            db.add(ModuleSchedule(module_id=1, period_start=datetime.fromisoformat(cycle).date(),
                                  scheduled_at=start, status="running"))
            db.add(PushBatch(cycle_id=cycle, status="pending", expected_count=1, idempotency_key="midnight",
                             trigger_at=None if missing else deadline))
            db.add(PushPool(cycle_id=cycle, module_id=1, module_key="x", module_name="X", status="pending"))
        clock.tick(70)
        assert (await delivery.flush_due_batches()).total_processed == 0
        await env.engine.dispose()
        assert await scheduler.scheduler_service._next_unified_sweep_at() == deadline
        async with env.db() as db:
            assert (await db.get(PushBatch, 1)).trigger_at == deadline
        if early:
            await push_pool.record_unified_result(1, cycle_id=cycle, trigger="schedule",
                                                  status="success", message="done", details="completed")
        else:
            clock.tick(230)
            assert (await delivery.flush_due_batches()).sent == 1
        assert (await delivery.flush_due_batches()).total_processed == 0
        env.send.assert_awaited_once()
        assert cycle in env.send.await_args.args[2]
        delivery.load_unified_settings.assert_not_awaited()
        async with env.db() as db:
            batch = await db.get(PushBatch, 1)
            assert batch.status == "sent" and batch.success_count == int(early)
            assert batch.failed_count == int(not early)


async def test_abandoned_cross_day_history_expires(env):
    with freeze_time("2026-05-07 23:59:00+08:00", real_asyncio=True) as clock:
        await _due(env)
        async with env.db.begin() as db:
            await db.execute(update(PushBatch).values(trigger_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                                                      timeout_at=None))
        clock.tick(86700)
        assert (await delivery.flush_due_batches()).expired == 1
        env.send.assert_not_awaited()


@pytest.mark.parametrize("sent,payload", [(True, b"ok"), (True, {"message": "ok"}), (True, object()), ("false", "bad")])
async def test_driver_receipt_for_test_api_and_independent_send(env, monkeypatch, sent, payload):
    from app.routers import push as routes
    from app.services import push

    config = {"channel": "fake", "config": {"value": "private-value"},
              "title_template": "{module_name}", "body_template": "{details}"}
    monkeypatch.setattr(push, "load_push_config", AsyncMock(return_value=config))
    monkeypatch.setattr(push, "SessionLocal", env.db)
    monkeypatch.setattr(push, "ring_log", env.store)
    sender = AsyncMock(return_value={"sent": sent, "response": payload, "ignored": object()})
    monkeypatch.setattr(push.driver_registry, "_sender", lambda key: SimpleNamespace(send=sender))
    result = await routes.test_push()
    assert result.success is result.sent is (sent is True)
    assert result.response is None or isinstance(result.response, str)
    await push.send_independent_group(1, group_name="group", cycle_id=push_pool.cycle_id_for(),
                                      message="ok", details="body", status="success")
    async with env.db() as db:
        assert (await db.scalars(select(PushRecord.status))).one() == ("success" if sent is True else "failed")
