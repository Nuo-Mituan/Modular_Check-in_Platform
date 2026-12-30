"""Ownership during handoff, thread cancellation and group progress."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from hypothesis import given, settings, strategies as st

from app.models import Module, ExecutionLog
from app.services import execution, module_groups
from app.timeutils import utcnow


@settings(deadline=None)
@given(cancellations=st.integers(0, 4), failed=st.booleans())
@pytest.mark.property
def test_sync_worker_drain(cancellations, failed):
    """ADR-INVARIANT: sync-runner-lifetime"""
    async def check():
        late = asyncio.get_running_loop().create_future()
        worker = execution._SyncWorker(late)
        draining = asyncio.create_task(worker.drain())
        for _ in range(cancellations):
            await asyncio.sleep(0)
            draining.cancel()
            await asyncio.sleep(0)
            assert not draining.done() and not late.done()
        if failed:
            late.set_exception(RuntimeError("late"))
        else:
            late.set_result({"success": True})
        assert await draining == bool(cancellations)
        assert late.done() and not late.cancelled()

    asyncio.run(check())


@settings(max_examples=20, deadline=None)
@given(changed=st.sets(st.sampled_from(["taken", "owner", "start", "trigger", "finished"])))
@pytest.mark.property
def test_recovery_checks_ownership(changed):
    """ADR-INVARIANT: execution-start-ownership"""
    async def check():
        now = utcnow()
        module = Module(id=1, key="m", created_at=now, last_run_at=now, last_status="running")
        log = ExecutionLog(id=2, module_id=1, module_key="m", trigger="manual",
                           started_at=now, status="running")
        start = execution._StartedExecution(1, execution.ModuleIdentity.of(module), 2, now,
                                           "manual", None, taken="taken" in changed)
        if "owner" in changed:
            module.created_at += timedelta(seconds=1)
        if "start" in changed:
            log.started_at += timedelta(seconds=1)
        if "trigger" in changed:
            log.trigger = "test"
        if "finished" in changed:
            log.status = "success"
        db = AsyncMock()
        db.get.side_effect = [log, module]
        with patch.object(execution, "SessionLocal") as factory, patch.object(execution, "hub"):
            factory.return_value.__aenter__.return_value = db
            await start.recover()
            assert db.commit.await_count == int(not changed)
            assert (log.status == "failed") == (not changed)

    asyncio.run(check())


@settings(max_examples=24, deadline=None)
@given(statuses=st.lists(st.sampled_from(["success", "failed", None]), min_size=1, max_size=12))
@pytest.mark.property
def test_group_counts_committed_prefix(statuses):
    """ADR-INVARIANT: group-committed-results"""
    members = [(None, SimpleNamespace(id=i, enabled=True, load_error=None)) for i in range(len(statuses))]
    expected = next((i for i, status in enumerate(statuses) if status != "success"), len(members))
    outcomes = [execution.CommittedExecution(i, s) if s else None for i, s in enumerate(statuses)]
    with (
        patch.object(execution, "run_scheduled_result", side_effect=outcomes) as run,
        patch.object(module_groups, "SessionLocal", Mock(side_effect=AssertionError("history read"))),
    ):
        assert asyncio.run(module_groups._run_group_members(members, scheduled=False)) == expected
        assert run.await_count == min(expected + 1, len(members))
