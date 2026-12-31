"""Properties for commit visibility, runner isolation and due occurrence ownership."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import module_loader as loader
from app.config import settings as config
from app.models import Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule, ModuleSchedule
from app.scheduling import random_scheduled_at
from app.services import execution, module_groups, push_state, schedules
from app.services.module_retries import RetryAttempt


@settings(deadline=None)
@given(committed=st.booleans(), status=st.sampled_from(["success", "failed"]), retry=st.booleans())
@pytest.mark.property
def test_only_committed_attempts_are_visible(committed, status, retry) -> None:
    """ADR-INVARIANT: execution-commit-before-publish"""

    async def check() -> None:
        now = datetime.now(timezone.utc)
        attempt = RetryAttempt("2026-04-12", "chain", True, None, []) if retry else None
        finalize = AsyncMock(return_value=None, side_effect=None if committed else OSError("commit"))
        with (
            patch.object(execution, "_finalize", finalize),
            patch.object(execution, "SessionLocal", side_effect=OSError("offline")),
            patch.object(execution, "hub") as hub,
            patch.object(execution, "_send_execution_notification") as notify,
            patch.object(execution, "finish_retry") as finish,
        ):
            try:
                await execution._complete_attempt(
                    7, 8, now, "retry" if retry else "schedule",
                    execution.ExecutionOutcome(status, "business result"),
                    Mock(ring_failed=False), 90, False, attempt, module_key="m",
                )
            except execution.ExecutionError:
                assert not committed
            assert hub.finish.call_count == notify.await_count == int(committed)
            assert finish.await_count == int(committed and retry)
            assert hub.abort.call_count == int(not committed)

    asyncio.run(check())


@settings(max_examples=8, deadline=None)
@given(keys=st.lists(st.sampled_from(["alpha", "beta", "gamma"]), min_size=2, max_size=6))
@pytest.mark.property
def test_loads_keep_their_own_local_imports(keys) -> None:
    """ADR-INVARIANT: runner-import-isolation"""

    async def check() -> None:
        old_path = list(sys.path)
        before = {name for name in sys.modules if name.startswith("_checkin_pkg_")}
        loaded = await asyncio.gather(*(loader.load_runner_async(key) for key in keys))
        try:
            assert [item.run({}) for item in loaded] == keys
            assert len({item.name for item in loaded}) == len(keys)
        finally:
            for item in loaded:
                loader.unload_runner(item)
        assert old_path == sys.path
        assert {name for name in sys.modules if name.startswith("_checkin_pkg_")} == before
        assert "batch_four_local" not in sys.modules

    with TemporaryDirectory() as root, patch.object(config, "modules_dir", Path(root)):
        for key in set(keys):
            directory = Path(root) / key
            directory.mkdir()
            (directory / "batch_four_local.py").write_text(f"KEY = {key!r}\n")
            (directory / "main.py").write_text(
                "import batch_four_local\ndef run(params): return batch_four_local.KEY\n"
            )
        asyncio.run(check())


@settings(deadline=None)
@given(scheduled=st.booleans(), enabled=st.booleans())
@pytest.mark.property
def test_group_source_and_suppression(scheduled, enabled) -> None:
    """ADR-INVARIANT: group-attempt-source"""
    member = Module(id=7, key="m7", name="module", enabled=enabled, load_error=None, push_unified=True)
    membership = ModuleGroupMember(group_id=1, module_id=7, position=0)
    with (
        patch.object(execution, "run_scheduled_result", return_value=None) as run,
        patch("app.services.push_pool.record_unified_result") as record,
    ):
        day = "2026-12-30" if scheduled else None
        assert asyncio.run(module_groups._run_group_members([(membership, member)], cycle_id=day)) == 0
        if enabled:
            run.assert_awaited_once_with(7, suppress_push=True, trigger="schedule" if scheduled else "manual", cycle_id=day)
        else:
            run.assert_not_awaited()
        record.assert_not_awaited()


@given(minute=st.sampled_from([0, 3, 5, 600, 1439]), seconds=st.integers(-3600, 650))
@pytest.mark.property
def test_fixed_times_keep_the_original_instant(minute, seconds) -> None:
    """ADR-INVARIANT: fixed-occurrence-window"""
    tz = config.timezone_info
    due = datetime(2026, 4, 3, tzinfo=tz) + timedelta(minutes=minute)
    clock = due.strftime("%H:%M")
    now = due + timedelta(seconds=seconds)
    expected = due.astimezone(timezone.utc) if seconds <= 300 and now.date() <= due.date() else None
    assert random_scheduled_at(due.date(), clock, clock, tz, now=now) == expected


@settings(max_examples=22, deadline=None)
@given(group=st.booleans(), age=st.sampled_from([-1, 0, 1, 299, 300, 301, 7200]))
@pytest.mark.property
def test_only_the_current_due_generation_is_claimable(group, age) -> None:
    """ADR-INVARIANT: schedule-claim-identity"""

    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        due = datetime(2026, 4, 3, 10, tzinfo=config.timezone_info)
        now = due + timedelta(seconds=age)
        try:
            async with engine.begin() as conn:
                for model in (Module, ModuleGroup, ModuleGroupMember, ModuleSchedule, ModuleGroupSchedule):
                    await conn.run_sync(model.__table__.create)
            async with factory.begin() as db:
                db.add(Module(id=1, key="m", name="m", enabled=True))
                db.add(ModuleGroup(id=1, name="g", type="execution"))
                row = ModuleGroupSchedule(group_id=1) if group else ModuleSchedule(module_id=1)
                row.period_start = due.date()
                row.scheduled_at = due.astimezone(timezone.utc)
                row.generated_at = row.scheduled_at - timedelta(hours=1)
                db.add(row)
            plan = schedules.ScheduleIdentity.of(row)
            with patch.object(schedules, "SessionLocal", factory):
                claim = schedules.claim_group_for_execution if group else schedules.claim_schedule_for_execution
                for changed in (
                    replace(plan, owner_id=2), replace(plan, schedule_id=99),
                    replace(plan, period_start=due.date() - timedelta(days=1)),
                    replace(plan, scheduled_at=plan.scheduled_at - timedelta(seconds=1)),
                    replace(plan, generated_at=plan.generated_at - timedelta(microseconds=1)),
                ):
                    assert not await claim(changed, now=now)
                assert await claim(plan, now=now) is (0 <= age <= 300)
                assert not await claim(plan, now=now)
        finally:
            await engine.dispose()

    asyncio.run(check())


@settings(max_examples=10, deadline=None)
@given(elapsed=st.integers(301, 7200))
@pytest.mark.property
def test_running_groups_keep_their_original_pool_slot(elapsed) -> None:
    """ADR-INVARIANT: group-report-business-day"""

    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        due = datetime.now(timezone.utc) - timedelta(seconds=elapsed)
        day = due.astimezone(config.timezone_info).date()
        try:
            async with engine.begin() as conn:
                for model in (Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule):
                    await conn.run_sync(model.__table__.create)
            async with factory.begin() as db:
                db.add(Module(id=1, key="m", name="m", enabled=True))
                db.add(ModuleGroup(id=1, name="g", type="execution", push_unified=True))
                db.add(ModuleGroupMember(group_id=1, module_id=1, position=0))
                db.add(ModuleGroupSchedule(group_id=1, period_start=day, scheduled_at=due, status="running"))
            async with factory() as db:
                groups = await push_state._load_expected_groups(db, day, day.isoformat())
                assert [g.id for g, _ in groups] == [1]
                assert not await push_state._load_expected_groups(db, day + timedelta(days=1))
        finally:
            await engine.dispose()

    asyncio.run(check())
