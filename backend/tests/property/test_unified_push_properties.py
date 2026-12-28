"""Invariants for shared delivery leases, audit receipts and daily plans."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, Module, PushBatch, PushOutbox, PushPool, RingLog
from app.services import push_outbox, push_plan, push_pool, push_state
from app.services.ring_log import RingLogStore


@asynccontextmanager
async def _database():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "audit.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        try:
            with (
                patch.object(push_outbox, "SessionLocal", sessions),
                patch.object(push_state, "SessionLocal", sessions),
                patch.object(push_pool, "SessionLocal", sessions),
            ):
                yield sessions, path
        finally:
            await engine.dispose()


@settings(deadline=None, max_examples=6)
@given(records=st.integers(1, 3), consumers=st.integers(1, 3))
@pytest.mark.property
def test_replayed_receipts_do_not_duplicate_audits(records, consumers):
    """ADR-INVARIANT: push-audit-commit-once"""
    async def check():
        async with _database() as (sessions, path):
            store = RingLogStore()
            store._path = path
            await asyncio.to_thread(store.initialize)
            try:
                with patch.object(push_outbox, "ring_log", store):
                    async with sessions.begin() as db:
                        for i in range(records):
                            push_outbox.enqueue(db, idempotency_key=f"key-{i}", kind="audit", message="same text")
                    await asyncio.gather(*(push_outbox.drain() for _ in range(consumers)))
                    async with sessions.begin() as db:
                        await db.execute(update(PushOutbox).values(status="pending", processed_at=None))
                    await push_outbox.drain()
                    await store.flush_async()
                    async with sessions() as db:
                        assert await db.scalar(select(func.count()).select_from(RingLog)) == records
                        receipts = list(await db.scalars(select(PushOutbox.audit_seq)))
                        assert len(set(receipts)) == records and None not in receipts
            finally:
                await asyncio.to_thread(store.close)

    asyncio.run(check())


@settings(deadline=None, max_examples=12)
@given(
    days=st.sampled_from([1, 30, 31, 90]),
    entries=st.lists(st.tuples(
        st.sampled_from(["processed", "pending", "processing", "dead"]),
        st.sampled_from([None, 1, 30, 31, 91]), st.booleans(), st.booleans(),
    ), min_size=1, max_size=15),
)
@pytest.mark.property
def test_outbox_retention(days, entries):
    """ADR-INVARIANT: push-audit-retention"""
    async def check():
        now = datetime(2026, 5, 1, tzinfo=timezone.utc)
        expected = set()
        async with _database() as (sessions, _):
            async with sessions.begin() as db:
                for i, (status, age, confirmed, claimed) in enumerate(entries, 1):
                    db.add(PushOutbox(
                        id=i, idempotency_key=str(i), status=status,
                        processed_at=now - timedelta(days=age) if age else None,
                        audit_seq=i if confirmed else None, claim_token="in use" if claimed else None,
                    ))
                    if status != "processed" or not confirmed or claimed or not age or age <= max(30, days):
                        expected.add(i)
            cutoff = now - timedelta(days=days)
            with patch.object(push_outbox, "utcnow", return_value=now):
                assert await push_outbox.cleanup_processed_outbox(cutoff) == len(entries) - len(expected)
                assert await push_outbox.cleanup_processed_outbox(cutoff) == 0
            async with sessions() as db:
                assert set(await db.scalars(select(PushOutbox.id))) == expected

    asyncio.run(check())


@given(age=st.integers(0, 119), primary=st.booleans(), candidate=st.booleans())
@pytest.mark.property
def test_active_owner_excludes_both_modes(age, primary, candidate):
    """ADR-INVARIANT: push-delivery-owner"""
    now = datetime.now(timezone.utc)
    start = now - timedelta(seconds=age)
    batch = PushBatch(status="pending", delivery_started_at=start, delivery_claim_token="held",
                      timeout_attempted_at=None if primary else start, trigger_at=start, timeout_at=start)
    assert push_state.has_active_delivery(batch, now)
    assert not push_state.can_deliver(batch, now, timeout=candidate)


@given(age=st.integers(0, 86_400), confirmed=st.booleans())
@pytest.mark.property
def test_only_unattempted_failed_batches_allow_fallback(age, confirmed):
    """ADR-INVARIANT: push-fallback-terminal"""
    now = datetime.now(timezone.utc)
    when = now - timedelta(seconds=age)
    batch = PushBatch(status="failed", flushed_at=when, trigger_at=when, timeout_at=when,
                      timeout_attempted_at=when if confirmed else None)
    assert not push_state.can_deliver(batch, now, timeout=False)
    assert push_state.can_deliver(batch, now, timeout=True) is (not confirmed)


@settings(deadline=None, max_examples=10)
@given(statuses=st.lists(st.sampled_from(["pending", "failed", "skipped", "success", "timeout"]),
                         min_size=1, max_size=12))
@pytest.mark.property
def test_pool_counts_reflect_uncommitted_changes(statuses):
    """ADR-INVARIANT: push-pool-counts"""
    async def check():
        async with _database() as (sessions, _), sessions.begin() as db:
            batch = PushBatch(cycle_id="2026-05-01", status="pending")
            db.add(batch)
            for i, status in enumerate(statuses, 1):
                db.add(Module(id=i, key=str(i), name=str(i)))
                db.add(PushPool(cycle_id=batch.cycle_id, module_id=i, module_name=str(i),
                                module_key=str(i), status=status))
            await push_state._refresh_batch_counts(db, batch)
            assert batch.expected_count == len(statuses)
            for status in set(statuses):
                assert getattr(batch, status + "_count") == statuses.count(status)

    asyncio.run(check())


@given(members=st.lists(st.tuples(st.integers(0, 3600), st.integers(1, 10)), min_size=1, max_size=8),
       gap=st.integers(0, 360), cutoff=st.integers(-600, 50000))
@pytest.mark.property
def test_budget_includes_only_intra_module_gaps(members, gap, cutoff):
    """ADR-INVARIANT: push-serial-budget"""
    base = datetime(2026, 5, 1, tzinfo=timezone.utc)
    fallback = base + timedelta(seconds=cutoff)
    deadline = push_plan.serial_deadline(base, members, gap, fallback)
    steps = sum(sum([timeout] * count + [gap] * (count - 1)) for timeout, count in members)
    if any(timeout == 0 for timeout, _ in members):
        steps = max(steps, cutoff)
    assert deadline == base + timedelta(seconds=steps)


@settings(deadline=None)
@given(state=st.sampled_from(["sent", "timeout", "expired", "failed", "sending"]))
@pytest.mark.property
def test_refresh_preserves_frozen_plans(state):
    """ADR-INVARIANT: push-plan-refresh"""
    async def check():
        now = datetime.now(timezone.utc)
        cycle = push_plan.cycle_id_for()
        async with _database() as (sessions, _):
            async with sessions.begin() as db:
                db.add(Module(id=1, key="x", name="x", enabled=True, push_unified=True))
                db.add(PushBatch(cycle_id=cycle, status="pending" if state == "sending" else state,
                                 trigger_at=now, timeout_at=now, expected_count=3, summary="snapshot",
                                 timeout_attempted_at=now if state == "failed" else None,
                                 delivery_claim_token="owner" if state == "sending" else None,
                                 delivery_started_at=now if state == "sending" else None))
            with patch.object(push_pool, "_remove_unified_job"):
                await push_pool.configure_daily_batch(cycle)
            async with sessions() as db:
                batch = await db.scalar(select(PushBatch))
                assert (batch.trigger_at, batch.timeout_at, batch.expected_count, batch.summary) == (
                    now, now, 3, "snapshot",
                )

    asyncio.run(check())
