"""Login success resets only the known user's failure bucket."""

from __future__ import annotations

import pytest

from app.routers import auth
from app.services.auth_guard import LoginAttemptLimiter


@pytest.mark.asyncio
async def test_successful_login_reset_keeps_other_user_and_ip_buckets(monkeypatch):
    users = LoginAttemptLimiter(max_attempts=2, window_seconds=300)
    ips = LoginAttemptLimiter(max_attempts=2, window_seconds=300)
    monkeypatch.setattr(auth, "login_user_limiter", users)
    monkeypatch.setattr(auth, "login_ip_limiter", ips)

    for key in (101, 202):
        await users.record_failure(key)
        await users.record_failure(key)
    await ips.record_failure(303)
    await ips.record_failure(303)

    await auth._login_reset(101)

    assert await users.retry_after(101) == 0
    assert await users.retry_after(202) > 0
    assert await ips.retry_after(303) > 0
