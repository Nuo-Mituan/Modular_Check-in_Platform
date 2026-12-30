"""Admission, ordering and recovery of the single ring writer."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import settings as config
from app.models import ExecutionLog, RingLog
from app.services import maintenance
from app.services.ring_log import RingLogStore, _recovery_delay


@settings(max_examples=50)
@given(capacity=st.integers(1, 8), actions=st.lists(st.booleans(), min_size=1, max_size=80))
@pytest.mark.property
def test_queue_order(capacity: int, actions: list[bool]) -> None:
    """ADR-INVARIANT: ring-queue-order"""
    with patch.object(config, "ring_queue_max", capacity):
        store = RingLogStore()
    store._initialized = True  # Drive the queue synchronously without a background consumer.
    accepted, consumed, dropped = 0, 0, 0
    for take in actions:
        if take and consumed < accepted:
            item = store._queue.get_nowait()
            consumed += 1
            assert item.seq == consumed
            store._queue.task_done()
        else:
            seq = store.append_system("INFO", "row", block=False)
            if accepted - consumed == capacity:
                dropped += 1
                assert seq == 0
            else:
                accepted += 1
                assert seq == accepted
        assert store._queue.next_seq == accepted + 1 and store._dropped == dropped
        assert store._queue.qsize() == accepted - consumed


@given(failures=st.integers(1, 50), steps=st.integers(1, 20))
@pytest.mark.property
def test_recovery_probe(failures: int, steps: int) -> None:
    """ADR-INVARIANT: ring-writer-recovery"""
    store = RingLogStore()
    with (
        patch.object(config, "ring_write_retries", steps),
        patch.object(store, "_write_batch", side_effect=[OSError()] * failures + [None]),
    ):
        previous = 0.0
        for _ in range(failures):
            store._commit_batch([])
            delay = _recovery_delay(store._write_failures)
            assert store._writer_failed and delay is not None and 0 < delay <= 5
            assert delay >= previous
            previous = delay
        store._commit_batch([])
        assert not store._writer_failed and _recovery_delay(store._write_failures) is None
        assert store._queue.next_seq == 1 and store._queue.empty()


@settings(max_examples=24, deadline=None)
@given(
    entries=st.lists(
        st.tuples(
            st.integers(-1, 1),
            st.sampled_from(["success", "failed", "running"]),
            st.integers(0, 3),
        ),
        max_size=10,
    ),
    rollback=st.booleans(),
)
@pytest.mark.property
def test_retention_snapshot(entries: list[tuple[int, str, int]], rollback: bool) -> None:
    """ADR-INVARIANT: execution-retention-snapshot"""

    async def check() -> None:
        cutoff = datetime(2026, 5, 1, tzinfo=timezone.utc)
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(ExecutionLog.__table__.create)
                await conn.run_sync(RingLog.__table__.create)
            async with AsyncSession(engine) as db:
                expected_rows: set[int] = set()
                expected_bodies: set[int] = set()
                history = [*entries, (-1, "success", 2)]
                seq = 0
                for i, (delta, status, count) in enumerate(history, 1):
                    db.add(
                        ExecutionLog(
                            id=i,
                            module_id=1,
                            module_key="m",
                            module_name="m",
                            status=status,
                            started_at=cutoff + timedelta(seconds=delta),
                        )
                    )
                    if delta >= 0 or status == "running":
                        expected_rows.add(i)
                    for _ in range(count):
                        seq += 1
                        db.add(
                            RingLog(
                                seq=seq,
                                scope_type="module",
                                scope_key="m",
                                ref_type="execution",
                                ref_id=i,
                            )
                        )
                        if i in expected_rows:
                            expected_bodies.add(seq)
                await db.commit()
                with patch.object(maintenance, "_BATCH", 2):
                    deleted = await maintenance._delete_history_snapshot(db, cutoff=cutoff)
                assert deleted == (len(history) - len(expected_rows), seq - len(expected_bodies))
                if rollback:
                    await db.rollback()
                    expected_rows = set(range(1, len(history) + 1))
                    expected_bodies = set(range(1, seq + 1))
                else:
                    await db.commit()
                assert set(await db.scalars(select(ExecutionLog.id))) == expected_rows
                assert set(await db.scalars(select(RingLog.seq))) == expected_bodies
        finally:
            await engine.dispose()

    asyncio.run(check())
