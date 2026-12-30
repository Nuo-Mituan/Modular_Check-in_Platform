"""Ring-buffer ordering, quotas, per-module isolation and restart tests."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.config import settings
from app.database import SessionLocal, init_db
from app.models import ExecutionLog, Module
from app.services import capture
from app.services.hub import ExecutionHub
from app.services.maintenance import purge_old_logs
from app.services.ring_log import RingLogReadError, RingLogStore, _QueuedWrite, ring_log


def _scope(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


@pytest.mark.asyncio
async def test_fifo_scope_quota_and_restart_preserves_seq() -> None:
    await init_db()
    scope = _scope("ring-fifo")
    old_rows = settings.ring_module_max_rows
    old_bytes = settings.ring_module_max_bytes
    settings.ring_module_max_rows = 3
    settings.ring_module_max_bytes = 10 * 1024 * 1024
    try:
        seqs = [
            ring_log.append_execution(
                module_key=scope, log_id=1, text=f"row-{index}\n"
            )
            for index in range(6)
        ]
        rows = ring_log.read_scope("module", scope)
        assert len(rows) == 3
        assert [row["seq"] for row in rows] == seqs[-3:]
        assert [row["text"] for row in rows] == ["row-3\n", "row-4\n", "row-5\n"]
        assert all(
            rows[index + 1]["seq"] == rows[index]["seq"] + 1
            for index in range(len(rows) - 1)
        )

        ring_log.close()
        ring_log.initialize()
        resumed = ring_log.append_execution(
            module_key=scope, log_id=1, text="after-restart\n"
        )
        assert resumed > seqs[-1]
        rows = ring_log.read_scope("module", scope)
        assert rows[-1]["text"] == "after-restart\n"
        assert len(rows) == 3
        assert all(
            rows[index + 1]["seq"] == rows[index]["seq"] + 1
            for index in range(len(rows) - 1)
        )
    finally:
        settings.ring_module_max_rows = old_rows
        settings.ring_module_max_bytes = old_bytes


@pytest.mark.asyncio
async def test_bytes_quota_and_module_isolation() -> None:
    await init_db()
    scope_a = _scope("ring-a")
    scope_b = _scope("ring-b")
    old_rows = settings.ring_module_max_rows
    old_bytes = settings.ring_module_max_bytes
    settings.ring_module_max_rows = 100
    settings.ring_module_max_bytes = 1000
    try:
        for index in range(10):
            ring_log.append_execution(
                module_key=scope_a, log_id=2, text="A" * 200 + f"-{index}"
            )
        for index in range(3):
            ring_log.append_execution(
                module_key=scope_b, log_id=3, text="B" * 50 + f"-{index}"
            )
        rows_a = ring_log.read_scope("module", scope_a)
        rows_b = ring_log.read_scope("module", scope_b)
        assert sum(row["byte_size"] for row in rows_a) <= 1000
        assert len(rows_a) == 4
        assert rows_a[-1]["text"].endswith("-9")
        assert len(rows_b) == 3
        assert rows_b[-1]["text"].endswith("-2")
        # Module B never gets evicted because module A is full.
        assert all(row["text"].startswith("B") for row in rows_b)
    finally:
        settings.ring_module_max_rows = old_rows
        settings.ring_module_max_bytes = old_bytes


@pytest.mark.asyncio
async def test_retention_immediate_and_validation() -> None:
    await init_db()
    scope = _scope("ring-retention")
    old_rows = settings.ring_module_max_rows
    old_bytes = settings.ring_module_max_bytes
    settings.ring_module_max_rows = 100
    settings.ring_module_max_bytes = 10 * 1024 * 1024
    old_days = ring_log.get_retention_days()
    try:
        old = datetime.now(settings.timezone_info) - timedelta(days=3)
        # An unlinked legacy body is eligible for timestamp-based trimming.
        ring_log.append_execution(
            module_key=scope, log_id=-4, text="expired\n", created_at=old
        )
        ring_log.append_execution(module_key=scope, log_id=-4, text="fresh\n")
        removed = ring_log.set_retention_days(1)
        assert removed >= 1
        rows = ring_log.read_scope("module", scope)
        assert [row["text"] for row in rows] == ["fresh\n"]
        with pytest.raises(ValueError):
            ring_log.set_retention_days(0)
        with pytest.raises(ValueError):
            ring_log.set_retention_days(366)
        with pytest.raises(ValueError):
            ring_log.set_retention_days(True)
    finally:
        ring_log.set_retention_days(old_days)
        settings.ring_module_max_rows = old_rows
        settings.ring_module_max_bytes = old_bytes


@pytest.mark.asyncio
async def test_startup_retention_purges_old_history_and_files() -> None:
    await init_db()
    key = _scope("ring-legacy")
    async with SessionLocal() as db:
        module = Module(
            key=key,
            name="Legacy Log Test",
            description="",
            author="",
            default_cron="0 8 * * *",
            cron="0 8 * * *",
            default_start_time="08:00",
            default_end_time="10:00",
            default_repeat_cycle="daily",
            default_repeat_sub_value="",
            start_time="08:00",
            end_time="10:00",
            repeat_cycle="daily",
            repeat_sub_value="",
            enabled=False,
            param_schema=[],
        )
        db.add(module)
        await db.commit()
        await db.refresh(module)
        old_log = ExecutionLog(
            module_id=module.id,
            module_key=key,
            module_name="Legacy Log Test",
            trigger="manual",
            status="success",
            started_at=datetime.now(timezone.utc) - timedelta(days=40),
            finished_at=datetime.now(timezone.utc) - timedelta(days=40),
            duration_ms=1,
        )
        db.add(old_log)
        await db.commit()
        log_id = old_log.id

    legacy_dir = settings.logs_dir / "executions" / key
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = legacy_dir / "old.log"
    legacy_file.write_text("legacy file\n", encoding="utf-8")
    old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).timestamp()
    os.utime(legacy_file, (old_ts, old_ts))

    removed_rows, removed_files = await purge_old_logs(31)
    assert removed_rows >= 1
    assert removed_files >= 1
    async with SessionLocal() as db:
        assert await db.get(ExecutionLog, log_id) is None
    assert not legacy_file.exists()


@pytest.fixture
async def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[RingLogStore]:
    path = tmp_path / "ring.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(settings, "ring_queue_max", 1)
    await asyncio.to_thread(path.touch)
    isolated = RingLogStore()
    await asyncio.to_thread(isolated.initialize)
    monkeypatch.setattr(capture, "ring_log", isolated)
    try:
        yield isolated
    finally:
        await asyncio.to_thread(isolated.close)


def _prepare_audit(store: RingLogStore) -> None:
    with closing(store._connect()) as conn:
        conn.execute("CREATE TABLE push_outbox (idempotency_key, claim_token, status, audit_seq)")
        conn.execute("INSERT INTO push_outbox VALUES ('event', 'token', 'processing', NULL)")


@pytest.mark.asyncio
async def test_capture_async_path_does_not_block_on_full_queue(
    store: RingLogStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await asyncio.to_thread(_prepare_audit, store)
    writing, waiting, committing = threading.Event(), threading.Event(), threading.Event()
    resume, commit = threading.Event(), threading.Event()
    write = store._write_batch
    capacity = store._queue.not_full
    wait = capacity.wait

    def observe_wait(timeout: float | None = None) -> bool:
        waiting.set()
        return wait(timeout)

    def pause(items: list[_QueuedWrite]) -> None:
        if not writing.is_set():
            writing.set()
            assert resume.wait(5)
        if items[0].receipt is not None:
            committing.set()
            assert commit.wait(5)
        write(items)

    monkeypatch.setattr(store, "_write_batch", pause)
    monkeypatch.setattr(capacity, "wait", observe_wait)
    assert store.append_system("INFO", "first", block=False) == 1
    assert await asyncio.to_thread(writing.wait, 2)
    assert store.append_system("INFO", "full", block=False) == 2
    audit = asyncio.create_task(
        asyncio.to_thread(
            store.append_push,
            "audit",
            audit_event=("event", "token"),
        )
    )
    output = capture.OutputCapture(ExecutionHub(), 999001, 1000, "nonblocking")
    watchdog = threading.Timer(2, resume.set)
    try:
        assert await asyncio.to_thread(waiting.wait, 2)
        watchdog.start()
        # Call from the loop itself. Only the watchdog can unblock a broken writer.
        output.write("payload")
        await asyncio.sleep(0)
        assert not resume.is_set() and not audit.done()
        assert output.ring_failed and output.last_seq == 0 and output.getvalue() == "payload"
        assert store._dropped == 1 and store._queue.next_seq == 3
        resume.set()
        assert await asyncio.to_thread(committing.wait, 2)
        assert not audit.done()
    finally:
        watchdog.cancel()
        resume.set()
        commit.set()
        seq = await audit
    assert seq == 3
    rows, total = await store.read_page_async(page=1, page_size=10)
    assert total == 3 and [row["seq"] for row in rows] == [3, 2, 1]


@pytest.mark.asyncio
async def test_writer_recovers_without_audit_after_idle_failure(
    store: RingLogStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[float] = []
    restored = threading.Event()
    write = store._write_batch

    def outage(items: list[_QueuedWrite]) -> None:
        attempts.append(time.monotonic())
        if not restored.is_set():
            raise sqlite3.OperationalError("temporary disk failure")
        write(items)

    monkeypatch.setattr(store, "_write_batch", outage)
    assert store.append_system("INFO", "failed", block=False) == 1
    await store.flush_async()
    assert store._writer_failed and store._queue.empty()
    async with asyncio.timeout(3):
        while len(attempts) < 3:
            await asyncio.sleep(0.01)
    assert attempts[1] - attempts[0] >= 0.05 and attempts[2] - attempts[1] >= 0.1
    assert store.append_system("INFO", "still unavailable", block=False) == 0
    restored.set()
    async with asyncio.timeout(3):
        while store._writer_failed:
            await asyncio.sleep(0.01)
    assert store.append_system("INFO", "recovered", block=False) == 2
    rows = await store.read_scope_async("system", "system")
    assert [(row["seq"], row["text"]) for row in rows] == [(2, "recovered")]


@pytest.mark.asyncio
async def test_normal_write_can_recover_immediately(
    store: RingLogStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as fault:
        fault.setattr(store, "_connect", Mock(side_effect=sqlite3.OperationalError("disk error")))
        assert store.append_system("INFO", "failed", block=False) == 1
        await store.flush_async()
        assert store._writer_failed
    assert store.append_execution(module_key="test", log_id=1, text="ok", block=False) == 2
    assert [row["text"] for row in await store.read_execution_async(1)] == ["ok"]
    assert not store._writer_failed


async def test_shutdown_wakes_capacity_waiters_and_commits_accepted_audit(
    store: RingLogStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await asyncio.to_thread(_prepare_audit, store)
    active, resume = threading.Event(), threading.Event()
    queued, waiting = threading.Event(), threading.Event()
    write = store._write_batch
    put, wait = store._queue.put_nowait, store._queue.not_full.wait

    def pause(items: list[_QueuedWrite]) -> None:
        active.set()
        assert resume.wait(5)
        write(items)

    def observe_put(item: _QueuedWrite) -> None:
        put(item)
        if item.receipt is not None:
            queued.set()

    def observe_wait(timeout: float | None = None) -> bool:
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(store, "_write_batch", pause)
    monkeypatch.setattr(store._queue, "put_nowait", observe_put)
    monkeypatch.setattr(store._queue.not_full, "wait", observe_wait)
    assert store.append_system("INFO", "first", block=False) == 1
    assert await asyncio.to_thread(active.wait, 2)
    writer = store._writer
    try:
        audit = asyncio.create_task(
            asyncio.to_thread(
                store.append_push,
                "audit",
                block=False,
                audit_event=("event", "token"),
            )
        )
        assert await asyncio.to_thread(queued.wait, 2)
        pending = asyncio.create_task(asyncio.to_thread(store.append_system, "INFO", "waiting"))
        assert await asyncio.to_thread(waiting.wait, 2)
        shutdown = asyncio.create_task(asyncio.to_thread(store.close))
        assert await asyncio.wait_for(pending, 2) == 0
        assert not audit.done() and not shutdown.done()
    finally:
        resume.set()
    async with asyncio.timeout(3):
        assert await audit == 2
        await shutdown
    assert writer is not None and not writer.is_alive()
    await asyncio.to_thread(store.initialize)
    assert store.append_system("INFO", "restart", block=False) == 3
    rows, total = await store.read_page_async(page=1, page_size=5)
    assert total == 3 and [row["text"] for row in rows] == ["restart", "audit", "first"]


async def test_close_interrupts_degraded_writer_backoff(
    store: RingLogStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ring_write_retries", 1)
    monkeypatch.setattr(store, "_connect", Mock(side_effect=OSError("persistent failure")))
    writer = store._writer
    assert store.append_system("INFO", "unavailable", block=False)
    await store.flush_async()
    async with asyncio.timeout(2):
        while store._write_failures < 2:
            await asyncio.sleep(0.01)
        await asyncio.to_thread(store.close)
    assert writer is not None and not writer.is_alive()
    assert not store._writer_failed and store._queue.empty()


async def test_idle_writer_recovers_after_real_sqlite_lock(
    store: RingLogStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ring_busy_timeout_seconds", 0.03)
    other = await asyncio.to_thread(store._connect)
    try:
        await asyncio.to_thread(other.execute, "BEGIN IMMEDIATE")
        assert store.append_system("INFO", "locked", block=False) == 1
        await store.flush_async()
        async with asyncio.timeout(2):
            while store._write_failures < 2:
                await asyncio.sleep(0.01)
        assert store._queue.empty() and store._writer_failed
    finally:
        await asyncio.to_thread(other.close)
    async with asyncio.timeout(2):
        while store._writer_failed:
            await asyncio.sleep(0.01)
    assert store.append_system("INFO", "restored", block=False) == 2
    assert [r["text"] for r in await store.read_scope_async("system", "system")] == ["restored"]


def test_connection_setup_failure_releases_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = Mock()
    conn.execute.side_effect = sqlite3.OperationalError("setup failure")
    monkeypatch.setattr(sqlite3, "connect", Mock(return_value=conn))
    with pytest.raises(RingLogReadError) as error:
        RingLogStore().read_execution(1)
    assert isinstance(error.value.__cause__, sqlite3.OperationalError)
    conn.close.assert_called_once_with()
