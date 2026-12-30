"""Planning boundaries, independent ownership and daily report readiness."""

import asyncio
from datetime import date, datetime, time, timedelta

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings as config
from app.models import Module, ModuleGroup, ModuleGroupMember
from app.scheduling import GROUP_PLAN_TIME, dispatch_periods
from app.services import schedules, push_state


@settings(deadline=None)
@given(start=st.integers(0, 8), span=st.integers(0, 10))
@pytest.mark.property
def test_plan_before_first_possible_start(start, span):
    """ADR-INVARIANT: schedule-planning-window"""
    day = date(2028, 2, 28)
    periods = dispatch_periods(day, f"00:{start:02}", f"00:{start+span:02}", "daily", "", GROUP_PLAN_TIME)
    advance = start < 5 or (start == 5 and not span)
    assert periods == ([day, day + timedelta(days=1)] if advance else [day])


@settings(deadline=None)
@given(enabled=st.booleans(), broken=st.booleans(), group=st.sampled_from([None, "normal", "execution"]))
@pytest.mark.property
def test_only_unmanaged_can_plan(enabled, broken, group):
    """ADR-INVARIANT: schedule-independent-owner"""
    async def check():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                for model in (Module, ModuleGroup, ModuleGroupMember):
                    await conn.run_sync(model.__table__.create)
            async with async_sessionmaker(engine).begin() as db:
                db.add(Module(id=1, name="m", key="m", enabled=enabled, load_error="err" if broken else None))
                if group:
                    db.add(ModuleGroup(id=1, name="g", type=group))
                    db.add(ModuleGroupMember(module_id=1, group_id=1, position=0))
                eligible = await db.scalar(schedules._independent_modules())
                assert bool(eligible) == (enabled and not broken and group != "execution")
        finally:
            await engine.dispose()

    asyncio.run(check())


@given(second=st.sampled_from([-1, 0, 1, 299, 300, 301, 600]), fixed=st.booleans(),
       day_delta=st.sampled_from([-1, 0, 1]), due=st.booleans())
@pytest.mark.property
def test_wait_only_for_plannable_groups(second, fixed, day_delta, due):
    """ADR-INVARIANT: push-daily-plan-readiness"""
    day = date(2026, 5, 7)
    end = datetime.combine(day, time(8), tzinfo=config.timezone_info)
    group = ModuleGroup(start_time="08:00" if fixed else "07:55", end_time="08:00",
                        repeat_cycle="weekly", repeat_sub_value="4" if due else "1")
    now = end + timedelta(seconds=second, days=day_delta)
    assert push_state._awaiting_plan(group, day, now) == (
        due and day_delta == 0 and (second <= 300 if fixed else second < 0)
    )
