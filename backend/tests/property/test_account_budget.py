"""Cover combinations of account timeout, remaining retry budget and outcome."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from hypothesis import given, settings, strategies as st

from app.services import execution
from app.timeutils import utcnow


@settings(max_examples=35, deadline=None)
@given(timeout=st.sampled_from([None, 0, 5, 10]), remaining=st.sampled_from([None, -1, 0, 5, 20]),
       outcome=st.sampled_from(["success", "network", "cancel"]))
@pytest.mark.property
def test_account_budget(timeout, remaining, outcome):
    """ADR-INVARIANT: account-run-budget"""
    async def check():
        now = utcnow()
        deadline = None if remaining is None else now + timedelta(seconds=remaining)
        expired = remaining is not None and remaining <= 0
        expected = min([n for n in (remaining, timeout) if n] or [None])
        original_timeout = asyncio.timeout

        async def run(params):
            if outcome == "cancel":
                raise asyncio.CancelledError
            if outcome == "network":
                raise TimeoutError("请求超时")
            return {"success": True}

        runner = SimpleNamespace(run=run)
        with (
            patch.object(execution, "utcnow", return_value=now),
            patch.object(execution, "load_runner_async", AsyncMock(return_value=runner)) as load,
            patch.object(execution, "unload_runner") as unload,
            patch.object(asyncio, "timeout", wraps=original_timeout) as timer,
        ):
            result, cancelled = await execution._run_one_account(
                module_key="demo", module_directory=None, index=1, total=1,
                account={"params": {}}, capture=Mock(), timeout=timeout, deadline=deadline,
            )
        if not expired:
            timer.assert_called_once_with(expected)
        assert result.deadline_reached == expired
        assert result.success == (not expired and outcome == "success")
        assert result.retryable == (not expired and outcome == "network")
        assert cancelled == (not expired and outcome == "cancel")
        assert unload.call_count == load.await_count == int(not expired)

    asyncio.run(check())
