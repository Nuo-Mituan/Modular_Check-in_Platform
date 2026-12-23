"""Verify the timeout retry window and the scope of history cleanup."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models import ExecutionLog, RingLog
from app.services.module_retries import can_start_retry, clear_recovered_timeouts, next_retry_at


@given(
    finished_at=st.datetimes(
        min_value=datetime(2000, 1, 1),
        max_value=datetime(2100, 1, 1),
        timezones=st.just(timezone.utc),
    ),
    cutoff_offset=st.one_of(st.none(), st.integers(-5000, 10000), st.just(3600)),
    scheduler_delay=st.integers(0, 20000),
)
@pytest.mark.property
def test_retry_window(finished_at, cutoff_offset, scheduler_delay) -> None:
    """ADR-INVARIANT: module-timeout-retry-window"""
    cutoff = (
        finished_at + timedelta(seconds=cutoff_offset) if cutoff_offset is not None else None
    )
    due = next_retry_at(finished_at, cutoff)
    if cutoff_offset is not None and cutoff_offset <= 3600:
        assert due is None
    else:
        assert due == finished_at + timedelta(hours=1)
        assert not can_start_retry(due - timedelta(microseconds=1), due, cutoff)
        now = due + timedelta(seconds=scheduler_delay)
        assert can_start_retry(now, due, cutoff) == (cutoff is None or now < cutoff)


@settings(max_examples=25, deadline=None)
@given(
    history=st.lists(st.tuples(
        st.sampled_from([1, 2]), st.sampled_from(["current", "other", None]),
        st.sampled_from(["failed", "success", "running"]),
    ), max_size=12),
    success=st.booleans(),
)
@pytest.mark.property
def test_retry_history(history, success) -> None:
    """ADR-INVARIANT: module-timeout-retry-history"""
    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(ExecutionLog.__table__.create)
                await conn.run_sync(RingLog.__table__.create)
            async with AsyncSession(engine, expire_on_commit=False) as db:
                rows = [(1, "current", "failed"), *history]
                final_id = len(rows) + 1
                rows.append((1, "current", "running"))
                expected = set()
                for i, (module, group, status) in enumerate(rows, 1):
                    db.add(ExecutionLog(
                        id=i, module_id=module, module_key=str(module), module_name="test",
                        retry_group_id=group, status=status, trigger="retry",
                    ))
                    db.add(RingLog(
                        seq=i, scope_type="module", scope_key=str(module),
                        ref_type="execution", ref_id=i,
                    ))
                    if not success or (module, group, status) != (1, "current", "failed"):
                        expected.add(i)
                await db.commit()
                final = await db.get(ExecutionLog, final_id)
                assert final is not None
                final.status = "success" if success else "failed"
                await clear_recovered_timeouts(db, final)
                assert set(await db.scalars(select(ExecutionLog.id))) == expected
                assert set(await db.scalars(select(RingLog.ref_id))) == expected
                # A failed outer commit must leave the previous history intact.
                await db.rollback()
                original = set(range(1, final_id + 1))
                assert set(await db.scalars(select(ExecutionLog.id))) == original
                assert set(await db.scalars(select(RingLog.ref_id))) == original
        finally:
            await engine.dispose()

    asyncio.run(check())
