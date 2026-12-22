"""Invariants for account selection and the hourly retry deadline."""

from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, strategies as st

from app.services.execution import AccountResult, ExecutionOutcome
from app.services.module_retries import (
    RETRY_TIMEOUT,
    next_retry_at,
    only_timeout_failures,
    retry_accounts,
)


@given(
    st.lists(
        st.tuples(
            st.booleans(),
            st.sampled_from(["连接超时", "请求超时", "账号执行超时", "登录失败", "已签到"]),
        ),
        max_size=50,
    ),
    st.sampled_from(["manual", "schedule", "retry", "test"]),
    st.booleans(),
    st.one_of(st.none(), st.integers(-86400, 86400), st.just(3600)),
)
@pytest.mark.property
def test_only_timeouts_before_cutoff(results, trigger, cancelled, seconds_left) -> None:
    """ADR-INVARIANT: module-timeout-retry"""
    accounts = [
        AccountResult(i, str(i), "", success, reason, 10)
        for i, (success, reason) in enumerate(results)
    ]
    outcome = ExecutionOutcome("failed", "汇总", cancelled, account_results=accounts)
    saved = retry_accounts(outcome, trigger)
    expected = {
        str(i)
        for i, (success, reason) in enumerate(results)
        if not cancelled
        and trigger != "test"
        and not success
        and reason in {"连接超时", "请求超时"}
    }
    assert {key for key, item in saved.items() if item["status"] == RETRY_TIMEOUT} == expected
    assert len(saved) == (len(results) if expected else 0)
    failed = {str(i) for i, (success, _) in enumerate(results) if not success}
    assert only_timeout_failures(saved) == (bool(failed) and failed == expected)

    finished = datetime(2026, 1, 1, 23, 15, tzinfo=timezone.utc)
    deadline = None if seconds_left is None else finished + timedelta(seconds=seconds_left)
    planned = next_retry_at(finished, deadline)
    if seconds_left is None or seconds_left > 3600:
        assert planned == finished + timedelta(hours=1)
    else:
        assert planned is None
