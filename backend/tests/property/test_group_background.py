"""A group run has a single owner up to and including cancellation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from hypothesis import given, settings, strategies as st

from app.services import execution, module_groups as groups
from app.services.scheduler import scheduler_service
from app.timeutils import utcnow


@settings(deadline=None, max_examples=12)
@given(clicks=st.integers(2, 8), cancel_before_start=st.booleans())
@pytest.mark.property
def test_one_background_group_worker(clicks, cancel_before_start):
    """ADR-INVARIANT: group-background-run"""
    async def check():
        group = SimpleNamespace(id=974, type="execution", created_at=utcnow(), members=[1])
        entered = asyncio.Event()

        async def busy(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        with (
            patch.object(execution, "_background_tasks", set()),
            patch.object(groups, "_execute_group_locked", side_effect=busy) as worker,
            patch.object(scheduler_service, "refresh_group", AsyncMock()),
        ):
            runs = [await groups.start_group_run(group) for _ in range(clicks)]
            assert len({run.run_id for run in runs}) == 1
            assert groups.is_group_executing(group.id) and execution.active_task_count() == 1
            if not cancel_before_start:
                await asyncio.wait_for(entered.wait(), 1)
            await execution.shutdown_background_tasks()
            assert worker.await_count == int(not cancel_before_start)
            assert not groups.is_group_executing(group.id) and not groups._group_lock(group.id).locked()
            assert runs[0].status == "cancelled" and not execution.active_task_count()

    asyncio.run(check())
