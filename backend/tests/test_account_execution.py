"""Characterize account-level classification and cleanup across all exits."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.services import execution
from app.services.redaction import sensitive_values
from app.timeutils import utcnow


@pytest.fixture
def invoke(monkeypatch):
    unload = Mock()
    monkeypatch.setattr(execution, "unload_runner", unload)

    async def call(run, timeout=10, deadline=None):
        runner = SimpleNamespace(run=run)
        monkeypatch.setattr(execution, "load_runner_async", AsyncMock(return_value=runner))
        with sensitive_values(["private-value"]):
            result, cancelled = await execution._run_one_account(
                module_key="demo", module_directory="physical", index=2, total=3,
                account={"params": {}, "id": "two", "display": "private-value"},
                capture=Mock(), timeout=timeout, deadline=deadline,
            )
        unload.assert_called_once_with(runner)
        assert (result.index, result.account_id) == (2, "two")
        assert "private-value" not in (result.display + result.message + result.error)
        assert result.duration_ms >= 0
        return result, cancelled

    return call


@pytest.mark.parametrize("reply,success,message,retryable", [
    ({"success": True, "message": "ok private-value"}, True, "ok ***", False),
    ({"success": False, "error": "请求超时"}, False, "执行失败", True),
    ({"success": False, "message": "连接超时"}, False, "连接超时", True),
    ({"success": False, "message": "业务错误"}, False, "业务错误", False),
    (None, False, "run(params) 必须返回 dict", False),
    (httpx.ReadTimeout("late"), False, "请求超时（ReadTimeout）", True),
    (httpx.ConnectTimeout("late"), False, "连接超时（ConnectTimeout）", True),
    (TimeoutError("连接超时 private-value"), False, "连接超时 ***", True),
    (TimeoutError(), False, "账号执行超时（超过 10 秒）", False),
    (RuntimeError("请求超时"), False, "RuntimeError: 请求超时", True),
    (ValueError("private-value"), False, "ValueError: ***", False),
    (asyncio.CancelledError(), False, "执行被取消", False),
])
async def test_account_outcome(invoke, reply, success, message, retryable):
    async def run(params):
        if isinstance(reply, BaseException):
            raise reply
        return reply

    result, cancelled = await invoke(run)
    assert cancelled is isinstance(reply, asyncio.CancelledError)
    assert result.success is success and result.retryable is retryable
    assert result.message.startswith(message) and not result.deadline_reached
    if isinstance(reply, dict) and "error" in reply:
        assert result.error == reply["error"]
    if isinstance(reply, BaseException):
        assert result.error == result.message


@pytest.mark.parametrize("limit", ["account", "deadline", "cancel"])
async def test_account_expiry_and_cancellation(invoke, limit):
    entered = asyncio.Event()

    async def wait(params):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if limit == "cancel":
                raise
            # A runner swallowing its timeout cannot turn an expiry into success.
            return {"success": True}

    deadline = utcnow() + timedelta(seconds=0.04 if limit == "deadline" else 10)
    task = asyncio.create_task(invoke(wait, timeout=0.02 if limit == "account" else 0, deadline=deadline))
    await asyncio.wait_for(entered.wait(), 1)
    if limit == "cancel":
        task.cancel()
    result, cancelled = await asyncio.wait_for(task, 1)
    assert not result.success and not result.retryable
    assert cancelled is (limit == "cancel")
    assert result.deadline_reached is (limit == "deadline")
    expected = {"account": "账号执行超时", "deadline": "已到统一推送兜底时间", "cancel": "执行被取消"}
    assert result.message.startswith(expected[limit])
