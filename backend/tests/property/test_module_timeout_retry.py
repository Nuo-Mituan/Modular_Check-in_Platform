"""Verify that the retry window has an elapsed-hour delay and a strict cutoff."""

from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, strategies as st

from app.services.module_retries import can_start_retry, next_retry_at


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
