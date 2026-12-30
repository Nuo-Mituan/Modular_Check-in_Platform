"""Execution ownership from SQLite commit through worker and group completion."""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base, ExecutionLog, Module, ModuleGroup, ModuleGroupMember, ModuleRetry, User
from app.routers import groups as routes
from app.schemas import GroupModuleAdd
from app.services import execution as ex, module_groups as groups, module_retries
from app.services.hub import ExecutionHub
from app.services.scheduler import scheduler_service
from app.timeutils import utcnow


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'handoff.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory.begin() as db:
        db.add(User(username="owner", password_hash="unused"))
        for i in (1, 2):
            db.add(Module(id=i, key=f"m{i}", name=f"M{i}", enabled=True))
            db.add(ModuleGroup(id=i, name=f"g{i}", type="execution"))
            db.add(ModuleGroupMember(group_id=1, module_id=i, position=i))
    for service in (ex, groups, module_retries):
        monkeypatch.setattr(service, "SessionLocal", factory)
    monkeypatch.setattr(ex, "hub", ExecutionHub())
    monkeypatch.setattr(ex, "_background_tasks", set())
    monkeypatch.setattr(ex, "_perform", AsyncMock(return_value=ex.ExecutionOutcome("success", "ok")))
    monkeypatch.setattr(ex, "_send_execution_notification", AsyncMock())
    monkeypatch.setattr(ex, "OutputCapture", Mock(return_value=Mock(ring_failed=False)))
    monkeypatch.setattr(scheduler_service, "refresh_group", AsyncMock())
    monkeypatch.setattr(routes, "reconcile_group_after_update", AsyncMock())
    try:
        yield factory
    finally:
        await ex.shutdown_background_tasks()
        await engine.dispose()


@pytest.mark.parametrize("exit_kind", ["timeout", "cancel", "normal", "cancel_after_timeout"])
async def test_worker_lifetime_and_serial_accounts(sessions, monkeypatch, exit_kind):
    started, release, exited = threading.Event(), threading.Event(), threading.Event()
    calls = []
    errors = asyncio.Event()

    def run(params):
        calls.append(params["id"])
        if params["id"] == 1:
            started.set()
            try:
                assert release.wait(5)
                if exit_kind == "cancel":
                    raise RuntimeError("late error")
            finally:
                exited.set()
        return {"success": True}

    runner = SimpleNamespace(run=run)
    unload = Mock()
    monkeypatch.setattr(ex, "load_runner_async", AsyncMock(return_value=runner))
    monkeypatch.setattr(ex, "unload_runner", unload)
    monkeypatch.setattr(ex.settings, "account_interval_min_seconds", 0)
    monkeypatch.setattr(ex.settings, "account_interval_max_seconds", 0)
    capture = Mock()
    capture.writeline.side_effect = lambda line: errors.set() if "账号执行超时" in line else None

    async def run_all():
        async with ex.module_operation_guard(1, busy_message="busy"):
            return await ex._run_accounts(
                "m1", None, [{"id": str(i), "params": {"id": i}} for i in (1, 2)], capture,
                0.08 if "timeout" in exit_kind else 0, {}, None,
            )

    task = asyncio.create_task(run_all())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        if "timeout" in exit_kind:
            await asyncio.wait_for(errors.wait(), 1)
        if "cancel" in exit_kind:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
        assert ex.is_module_running(1) and calls == [1] and not exited.is_set()
        unload.assert_not_called()
        assert await ex.run_scheduled(1) is None
        with pytest.raises(ex.ExecutionBusyError):
            await ex.launch_manual_execution(1)
    finally:
        release.set()
        results, cancelled = await asyncio.wait_for(task, 2)
    assert exited.is_set() and not ex.is_module_running(1)
    assert cancelled == ("cancel" in exit_kind)
    assert calls == ([1] if cancelled else [1, 2])
    assert unload.call_count == len(calls)
    assert results[0].success == (exit_kind == "normal")
    if cancelled:
        assert results[0].message == "执行被取消"
    elif exit_kind == "timeout":
        assert results[0].message.startswith("账号执行超时") and results[1].success


@pytest.mark.parametrize("trigger", ["manual", "test", "schedule", "retry"])
@pytest.mark.parametrize("point", ["before", "after", "lost_ack", "exit", "hub"])
async def test_unowned_start_settles_original_attempt(sessions, monkeypatch, trigger, point):
    due = utcnow() - timedelta(minutes=1)
    accounts = [{"account_id": "m1", "retryable": True}]
    if trigger == "retry":
        async with sessions.begin() as db:
            db.add(ModuleRetry(module_id=1, retry_at=due, cycle_id=due.date().isoformat(),
                               retry_group_id="original", notify=True, accounts=accounts))
    register = Mock()
    monkeypatch.setattr(ex, "_register_retry", register)
    commit, leave = AsyncSession.commit, AsyncSession.__aexit__
    injected = False

    async def interrupt(db):
        nonlocal injected
        if injected or point in ("hub", "exit"):
            return await commit(db)
        injected = True
        if point != "before":
            await commit(db)
        if point == "lost_ack":
            raise OSError("commit acknowledgement lost")
        raise asyncio.CancelledError

    async def stop_on_exit(db, *args):
        nonlocal injected
        started = any(isinstance(row, ExecutionLog) for row in db.identity_map.values())
        await leave(db, *args)
        if not injected and point == "exit" and started:
            injected = True
            raise asyncio.CancelledError

    monkeypatch.setattr(AsyncSession, "commit", interrupt)
    monkeypatch.setattr(AsyncSession, "__aexit__", stop_on_exit)
    if point == "hub":
        monkeypatch.setattr(ex.hub, "begin", Mock(side_effect=asyncio.CancelledError))
    with pytest.raises(OSError if point == "lost_ack" else asyncio.CancelledError):
        if trigger in ("manual", "test"):
            await ex._launch_execution(1, trigger)
        else:
            await ex.run_scheduled(1, timeout_retry=trigger == "retry")
    assert not ex.is_module_running(1) and not ex.active_task_count()
    ex._perform.assert_not_awaited()
    async with sessions() as db:
        logs = list(await db.scalars(select(ExecutionLog)))
        module = await db.get(Module, 1)
        assert module.last_status != "running"
        if point == "before":
            assert not logs
        else:
            (log,) = logs
            assert log.status == module.last_status == "failed" and log.finished_at is not None
            assert log.trigger == trigger
        if trigger == "retry":
            claim = await db.get(ModuleRetry, 1)
            assert claim.accounts == accounts and claim.retry_group_id == "original"
            assert claim.retry_at == (due if not logs else logs[0].finished_at + timedelta(hours=1))
            assert register.call_count == int(bool(logs))


async def test_cancellation_during_commit_keeps_lock_until_verified(sessions, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    commit = AsyncSession.commit

    async def barrier(db):
        if not entered.is_set():
            entered.set()
            await release.wait()
        await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", barrier)
    launching = asyncio.create_task(ex.launch_manual_execution(1))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        launching.cancel()
        await asyncio.sleep(0)
        launching.cancel()
        await asyncio.sleep(0)
        assert ex.is_module_running(1)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await launching
    async with sessions() as db:
        assert await db.scalar(select(ExecutionLog.status)) == "failed"
    assert not ex.is_module_running(1)


@pytest.mark.parametrize("before_first_step", [True, False])
async def test_background_has_exactly_one_owner(sessions, monkeypatch, before_first_step):
    caller = None

    async def launch():
        nonlocal caller
        caller = asyncio.current_task()
        await ex.launch_manual_execution(1)
    original = asyncio.create_task
    performed = asyncio.Event()

    async def perform(*args):
        performed.set()
        return ex.ExecutionOutcome("success", "done")

    def intercept(coro, **kwargs):
        task = original(coro, **kwargs)
        if str(kwargs.get("name")).startswith("module-run:") or getattr(coro, "__name__", "") == "_execute":
            if before_first_step:
                task.cancel()
            assert caller is not None
            caller.cancel()
        return task

    monkeypatch.setattr(ex, "_perform", perform)
    monkeypatch.setattr(asyncio, "create_task", intercept)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(launch(), 2)
    async with asyncio.timeout(3):
        await asyncio.sleep(0)
        await asyncio.gather(*ex._background_tasks, return_exceptions=True)
        await asyncio.sleep(0)
    async with sessions() as db:
        assert await db.scalar(select(ExecutionLog.status)) == ("failed" if before_first_step else "success")
    assert performed.is_set() != before_first_step and not ex.is_module_running(1)


@pytest.mark.parametrize("status", ["success", "failed", "unconfirmed"])
async def test_group_does_not_requery_history_after_commit(sessions, monkeypatch, status):
    finalize = ex._finalize

    async def cleanup(**kwargs):
        if status == "unconfirmed":
            raise OSError("commit unavailable")
        due = await finalize(**kwargs)
        async with sessions.begin() as db:
            await db.execute(delete(ExecutionLog).where(ExecutionLog.id == kwargs["log_id"]))
        return due

    monkeypatch.setattr(ex, "_finalize", cleanup)
    ex._perform.return_value = ex.ExecutionOutcome(status, "ok")
    if status == "unconfirmed":
        with pytest.raises(ex.ExecutionError):
            await groups.execute_execution_group(1, scheduled=False)
    else:
        result = await groups.execute_execution_group(1, scheduled=False)
        assert result == ({"success": 2, "failed": 0} if status == "success" else {"success": 0, "failed": 2})
    assert ex._perform.await_count == (2 if status == "success" else 1)


async def test_group_domain_and_http_preserve_missing_conflict_busy(sessions):
    async with sessions() as db:
        for call, error, detail in [
            (groups.get_group(db, 99), groups.GroupNotFoundError, "分组不存在"),
            (groups.add_module(db, 1, 99), groups.MemberNotFoundError, "模块不存在"),
            (groups.add_module(db, 2, 1), groups.GroupOwnershipError, "该模块已在其他执行分组中"),
        ]:
            with pytest.raises(error, match=detail):
                await call
        for call, status, detail in [
            (routes.get_group(99, db), 404, "分组不存在"),
            (routes.delete_group(99, db), 404, "分组不存在"),
            (routes.remove_group_module(99, 1, db), 404, "分组不存在"),
            (routes.regenerate_group_schedule(99, db), 404, "分组不存在"),
            (routes.run_group(99, Response(), db), 404, "分组不存在"),
            (routes.add_group_module(1, GroupModuleAdd(module_id=99), db), 404, "模块不存在"),
            (routes.add_group_module(2, GroupModuleAdd(module_id=1), db), 400, "该模块已在其他执行分组中"),
        ]:
            with pytest.raises(HTTPException) as exc:
                await call
            assert (exc.value.status_code, exc.value.detail) == (status, detail)
        assert (await routes.add_group_module(1, GroupModuleAdd(module_id=1), db)).id == 1
        async with groups.group_operation_guard(1):
            with pytest.raises(HTTPException) as busy:
                await routes.delete_group(1, db)
            assert (busy.value.status_code, busy.value.detail) == (409, "执行分组正在运行，请等待本次执行结束")
