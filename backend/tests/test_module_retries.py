"""Exercise timeout retries through the actual execution, database and scheduler paths."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app import module_loader
from app.config import settings
from app.crypto import EncryptionContext, parameter_cipher
from app.database import SessionLocal, init_db
from app.migrations import _add_retry_group_columns
from app.models import (
    ExecutionLog,
    Module,
    ModuleRetry,
    ModuleSchedule,
    PushBatch,
    PushPool,
    PushRecord,
    RingLog,
)
from app.routers.logs import get_log, list_logs
from app.routers.modules import delete_module, toggle_module
from app.schemas import ToggleRequest
from app.services import execution, module_retries, push_delivery, push_pool
from app.services.bootstrap import seed_admin
from app.services.hub import ExecutionHub
from app.services.ownership import owner_user_id
from app.services.ring_log import ring_log
from app.services.scheduler import SchedulerService
from app.timeutils import utcnow


@pytest.fixture
async def runner(monkeypatch):
    await init_db()
    await seed_admin()
    key = f"retry-{uuid.uuid4().hex}"
    async with SessionLocal() as db:
        context = EncryptionContext(await owner_user_id(db), key)
        module = Module(
            key=key,
            directory_name="demo_checkin",
            name="超时重试测试",
            enabled=True,
            params_encrypted=parameter_cipher.encrypt(
                {"account": "example", "password": "retry-test-secret", "server": "cn"}, context
            ),
        )
        db.add(module)
        await db.commit()
        module_id = module.id

    fake = SimpleNamespace(
        module_id=module_id,
        context=context,
        run=AsyncMock(),
        now=datetime(2026, 4, 3, 12, 15, tzinfo=timezone.utc),
        notify=AsyncMock(),
        send_notification=execution._send_execution_notification,
    )
    monkeypatch.setattr(execution, "utcnow", lambda: fake.now)
    monkeypatch.setattr(module_loader, "load_runner", lambda *_: fake)
    monkeypatch.setattr(execution, "unload_runner", lambda _: None)
    monkeypatch.setattr(execution, "_send_execution_notification", fake.notify)
    monkeypatch.setattr(settings, "account_interval_min_seconds", 0)
    monkeypatch.setattr(settings, "account_interval_max_seconds", 0)
    monkeypatch.setattr(settings, "timezone", "Asia/Shanghai")
    try:
        yield fake
    finally:
        await ring_log.flush_async()
        async with SessionLocal() as db:
            await db.execute(delete(RingLog).where(RingLog.scope_key == key))
            for model in (ModuleRetry, ModuleSchedule, ExecutionLog):
                await db.execute(delete(model).where(model.module_id == module_id))
            await db.execute(delete(Module).where(Module.id == module_id))
            await db.commit()


async def pending(module_id: int) -> ModuleRetry | None:
    async with SessionLocal() as db:
        return await db.get(ModuleRetry, module_id)


async def require_pending(module_id: int) -> ModuleRetry:
    retry = await pending(module_id)
    assert retry is not None
    return retry


async def history(module_id: int) -> list[ExecutionLog]:
    async with SessionLocal() as db:
        rows = await db.scalars(
            select(ExecutionLog)
            .where(ExecutionLog.module_id == module_id)
            .order_by(ExecutionLog.id)
        )
        return list(rows)


async def clear_push_cycle(cycle_id: str) -> None:
    async with SessionLocal() as db:
        for model in (PushRecord, PushPool, PushBatch):
            await db.execute(delete(model).where(model.cycle_id == cycle_id))
        await db.commit()


@pytest.mark.parametrize("success", [True, False])
async def test_retries_from_finish_time_until_success_or_other_failure(runner, success):
    module_id = runner.module_id
    runner.now = runner.now.replace(hour=15)  # 23:15 local; independent retries can cross midnight.

    async def run(_params):
        runner.now += timedelta(seconds=18)
        if runner.run.await_count == 1:
            return {"success": False, "msg": "主要域名：连接超时 - retry-test-secret"}
        if runner.run.await_count == 2:
            raise httpx.ReadTimeout("read")
        return {"success": success, "message": "签到成功" if success else "登录过期"}

    runner.run.side_effect = run
    initial_id = await execution.run_scheduled(module_id)
    first = await require_pending(module_id)
    assert first.retry_at == runner.now + timedelta(hours=1)
    assert "retry-test-secret" not in str(first.accounts)
    assert not execution.is_module_running(module_id)
    runner.now = first.retry_at - timedelta(microseconds=1)
    assert await execution.run_scheduled(module_id, timeout_retry=True) is None
    assert (await require_pending(module_id)).retry_at == first.retry_at

    runner.now = first.retry_at
    claimed = await asyncio.gather(
        execution.run_scheduled(module_id, timeout_retry=True),
        execution.run_scheduled(module_id, timeout_retry=True),
    )
    assert claimed.count(None) == 1
    second = await require_pending(module_id)
    assert second.retry_at == runner.now + timedelta(hours=1)
    assert second.cycle_id == first.cycle_id == "2026-04-03"
    assert first.retry_group_id and first.retry_group_id == second.retry_group_id
    failures = await history(module_id)
    assert [log.id for log in failures] == [initial_id, next(i for i in claimed if i is not None)]
    for log in failures:
        assert log.status == "failed" and log.retry_group_id == first.retry_group_id
        assert await ring_log.read_execution_async(log.id)
    runner.now = second.retry_at
    final_id = await execution.run_scheduled(module_id, timeout_retry=True)
    assert await pending(module_id) is None
    assert runner.run.await_count == 3
    logs = await history(module_id)
    assert [log.trigger for log in logs] == (
        ["retry"] if success else ["schedule", "retry", "retry"]
    )
    assert logs[-1].status == ("success" if success else "failed")
    assert logs[-1].id == final_id
    assert all(log.finished_at is not None for log in logs)
    for log in failures:
        assert bool(await ring_log.read_execution_async(log.id)) == (not success)
    async with SessionLocal() as db:
        failed = await list_logs(module_id, "failed", None, 1, 20, db)
        assert failed.total == (0 if success else 3)
        detail = await get_log(final_id, db)
        assert ("签到成功" if success else "登录过期") in detail.output


async def test_retry_success_clears_history_before_notification(runner):
    module_id = runner.module_id
    runner.run.side_effect = [
        httpx.ConnectTimeout("connect"),
        {"success": False, "message": "请求超时"},
        {"success": True, "message": "已签到"},
    ]
    first_id = await execution.run_scheduled(module_id)
    runner.now = (await require_pending(module_id)).retry_at
    second_id = await execution.run_scheduled(module_id, timeout_retry=True)
    runner.now = (await require_pending(module_id)).retry_at

    async def check_history(*_args, **_kwargs):
        # The UI refreshes on completion, while delivery can still be in progress.
        async with SessionLocal() as db:
            page = await list_logs(module_id, None, None, 1, 20, db)
            assert page.total == 1
            assert page.items[0].trigger == "retry" and page.items[0].status == "success"
            for old_id in (first_id, second_id):
                with pytest.raises(HTTPException) as missing:
                    await get_log(old_id, db)
                assert missing.value.status_code == 404
                assert not await ring_log.read_execution_async(old_id)
        assert (await require_pending(module_id)).retry_at is None

    runner.notify.side_effect = check_history
    await execution.run_scheduled(module_id, timeout_retry=True)
    runner.notify.assert_awaited_once()
    assert await pending(module_id) is None


async def test_cleanup_is_scoped_to_one_retry_group_even_on_the_same_day(runner):
    module_id = runner.module_id
    runner.run.side_effect = [
        {"success": False, "message": "连接超时"},  # superseded by a manual run
        {"success": False, "message": "请求超时"},
        {"success": False, "message": "连接超时"},  # unrelated developer test
        {"success": True, "message": "重试成功"},
    ]
    older_id = await execution.run_scheduled(module_id)
    manual_id = await execution.launch_manual_execution(module_id)
    await asyncio.gather(*execution._background_tasks)
    test_id = await execution._launch_execution(module_id, "test")
    await asyncio.gather(*execution._background_tasks)
    runner.now = (await require_pending(module_id)).retry_at
    success_id = await execution.run_scheduled(module_id, timeout_retry=True)
    assert [log.id for log in await history(module_id)] == [older_id, test_id, success_id]
    assert not await ring_log.read_execution_async(manual_id)
    for kept_id in (older_id, test_id, success_id):
        assert await ring_log.read_execution_async(kept_id)


async def test_cleanup_error_preserves_success_and_rolls_back_body_deletion(runner, monkeypatch):
    runner.run.side_effect = [httpx.ReadTimeout("read"), {"success": True, "message": "已签到"}]
    failed_id = await execution.run_scheduled(runner.module_id)
    runner.now = (await require_pending(runner.module_id)).retry_at
    delete_bodies = ring_log.delete_execution_bodies

    async def fail_after_delete(db, ids):
        await delete_bodies(db, ids)
        raise RuntimeError("模拟清理失败")

    monkeypatch.setattr(ring_log, "delete_execution_bodies", fail_after_delete)
    await execution.run_scheduled(runner.module_id, timeout_retry=True)
    assert [log.status for log in await history(runner.module_id)] == ["failed", "success"]
    assert await ring_log.read_execution_async(failed_id)
    assert await pending(runner.module_id) is None


async def test_migration_preserves_unlinked_history_and_pending_retry():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as db:
            for table in ("execution_logs", "module_retries"):
                await db.exec_driver_sql(f"CREATE TABLE {table} (module_id INTEGER)")
                await db.exec_driver_sql(f"INSERT INTO {table} VALUES (42)")
            await db.run_sync(_add_retry_group_columns)
            await db.run_sync(_add_retry_group_columns)
            for table in ("execution_logs", "module_retries"):
                result = await db.exec_driver_sql(f"SELECT module_id, retry_group_id FROM {table}")
                assert result.one() == (42, None)
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "result",
    [
        {"success": True, "message": "主站连接超时，备用站成功"},
        {"success": False, "message": "登录过期", "details": "早前曾请求超时"},
        {"success": False, "message": "推送超时"},
        httpx.ConnectError("connection refused"),
        TimeoutError(),
    ],
)
async def test_unrelated_results_do_not_schedule_retries(runner, result):
    runner.run.side_effect = [result]
    await execution.run_scheduled(runner.module_id)
    assert await pending(runner.module_id) is None


@pytest.mark.parametrize(
    "timeout_error",
    [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout],
)
async def test_httpx_timeout_errors_schedule_retries(runner, timeout_error):
    runner.run.side_effect = timeout_error("request timed out")
    await execution.run_scheduled(runner.module_id)
    retry = await pending(runner.module_id)
    assert retry is not None
    assert retry.accounts[0]["retryable"] is True


async def test_manual_run_replaces_pending_retry_but_test_run_does_not(runner):
    module_id = runner.module_id
    runner.run.side_effect = [
        httpx.ConnectTimeout("connect"),
        {"success": False, "message": "请求超时"},
        {"success": True, "message": "已签到"},
    ]
    await execution.launch_manual_execution(module_id)
    await asyncio.gather(*execution._background_tasks)
    first = await require_pending(module_id)
    assert first is not None
    runner.now += timedelta(minutes=5)
    await execution._launch_execution(module_id, "test")
    await asyncio.gather(*execution._background_tasks)
    assert (await require_pending(module_id)).retry_at == first.retry_at
    await execution.launch_manual_execution(module_id)
    await asyncio.gather(*execution._background_tasks)
    runner.now = first.retry_at
    assert await execution.run_scheduled(module_id, timeout_retry=True) is None
    assert await pending(module_id) is None
    assert runner.run.await_count == 3
    assert [log.trigger for log in await history(module_id)] == ["manual", "test", "manual"]


async def configure_accounts(runner, names, *, unified=False):
    accounts = [{"id": name, "label": "", "params": {"cookie": f"cookie-{name}"}} for name in names]
    async with SessionLocal() as db:
        module = await db.get(Module, runner.module_id)
        module.directory_name = "moyu_energy"
        module.multi_account = True
        module.push_unified = unified
        module.accounts_encrypted = parameter_cipher.encrypt_accounts(accounts, runner.context)
        await db.commit()
    return accounts


async def test_retry_only_timed_out_accounts_and_keep_aggregate(runner):
    module_id = runner.module_id
    accounts = await configure_accounts(runner, ["success", "timeout", "invalid"])
    runner.run.side_effect = [
        {"success": True, "message": "已签到"},
        {"success": False, "message": "网络异常", "error": "请求超时"},
        {"success": False, "message": "登录过期"},
        {"success": True, "message": "签到成功"},
    ]
    await execution.run_scheduled(module_id)
    runner.now = (await require_pending(module_id)).retry_at
    # Account order and parameters may change during the one-hour wait.
    accounts[1]["params"]["cookie"] = "updated-cookie"
    async with SessionLocal() as db:
        module = await db.get(Module, module_id)
        module.accounts_encrypted = parameter_cipher.encrypt_accounts(
            [accounts[1], accounts[0], accounts[2]], runner.context
        )
        await db.commit()
    await execution.run_scheduled(module_id, timeout_retry=True)
    assert runner.run.await_count == 4
    assert runner.run.await_args.args[0]["cookie"] == "updated-cookie"
    outcome = runner.notify.await_args.args[1]
    assert outcome.message == "3 个账号中 2 个成功、1 个失败"
    assert [a.message for a in outcome.account_results] == ["签到成功", "已签到", "登录过期"]
    assert await pending(module_id) is None
    assert [log.status for log in await history(module_id)] == ["failed", "failed"]


async def test_multi_account_success_keeps_final_results_without_earlier_timeouts(runner):
    await configure_accounts(runner, ["ok", "again", "later"])
    runner.run.side_effect = [
        {"success": True, "message": "首次签到成功"},
        {"success": False, "message": "连接超时"},
        {"success": False, "message": "网络错误", "error": "请求超时"},
        {"success": True, "message": "第二个账号成功"},
        {"success": False, "message": "请求超时"},
        {"success": True, "message": "最后一个账号成功"},
    ]
    await execution.run_scheduled(runner.module_id)
    for _ in range(2):
        runner.now = (await require_pending(runner.module_id)).retry_at
        await execution.run_scheduled(runner.module_id, timeout_retry=True)
    assert runner.run.await_count == 6
    (log,) = await history(runner.module_id)
    assert log.trigger == "retry" and log.status == "success"
    assert log.message == "全部 3 个账号签到成功"
    rows = await ring_log.read_scope_async("module", runner.context.module_key)
    output = "".join(row["text"] for row in rows)
    assert "连接超时" not in output and "请求超时" not in output
    assert all(msg in output for msg in ["首次签到成功", "第二个账号成功", "最后一个账号成功"])


async def test_deadline_during_multi_account_retry_stops_remaining_accounts(runner, monkeypatch):
    await configure_accounts(runner, ["first", "second"], unified=True)
    config = {"timeout_enabled": True, "timeout_time": "21:16"}
    monkeypatch.setattr(module_retries, "load_unified_settings", AsyncMock(return_value=config))
    runner.run.return_value = {"success": False, "message": "请求超时"}
    await execution.run_scheduled(runner.module_id)
    runner.now = (await require_pending(runner.module_id)).retry_at

    async def reach_cutoff(_params):
        runner.now += timedelta(minutes=1)
        raise TimeoutError

    runner.run.side_effect = reach_cutoff
    await execution.run_scheduled(runner.module_id, timeout_retry=True)
    assert runner.run.await_count == 3
    assert runner.notify.await_args.kwargs["cycle_id"] == "2026-04-03"
    outcome = runner.notify.await_args.args[1]
    assert "兜底时间" in outcome.account_results[0].message
    assert outcome.account_results[1].message == "请求超时"
    assert await pending(runner.module_id) is None


@pytest.mark.parametrize("enabled", [True, False])
async def test_unified_retry_strictly_before_local_cutoff(runner, monkeypatch, enabled):
    async with SessionLocal() as db:
        module = await db.get(Module, runner.module_id)
        module.push_unified = True
        await db.commit()
    config = {"timeout_enabled": enabled, "timeout_time": "22:15"}
    monkeypatch.setattr(module_retries, "load_unified_settings", AsyncMock(return_value=config))
    runner.run.return_value = {"success": False, "message": "请求超时（ReadTimeout）"}
    await execution.run_scheduled(runner.module_id)  # 20:15 → 21:15
    runner.now = (await require_pending(runner.module_id)).retry_at
    await execution.run_scheduled(runner.module_id, timeout_retry=True)  # 21:15 → 22:15 excluded
    assert runner.run.await_count == 2
    assert await pending(runner.module_id) is None
    assert [log.status for log in await history(runner.module_id)] == ["failed", "failed"]


@pytest.mark.parametrize("late", [False, True])
async def test_unified_retry_rechecks_cutoff_on_claim(runner, monkeypatch, late):
    async with SessionLocal() as db:
        module = await db.get(Module, runner.module_id)
        module.push_unified = True
        await db.commit()
    config = {"timeout_enabled": True, "timeout_time": "23:30"}
    monkeypatch.setattr(module_retries, "load_unified_settings", AsyncMock(return_value=config))
    runner.run.return_value = {"success": False, "message": "连接超时"}
    await execution.run_scheduled(runner.module_id)
    runner.now = (await require_pending(runner.module_id)).retry_at
    if late:
        runner.now += timedelta(days=1)
    else:
        config["timeout_time"] = "21:15"
    assert await execution.run_scheduled(runner.module_id, timeout_retry=True) is None
    assert runner.run.await_count == 1
    assert await pending(runner.module_id) is None


async def test_deferred_unified_main_waits_for_queued_retry(runner, monkeypatch):
    cycle = "2099-12-23"
    await clear_push_cycle(cycle)
    try:
        now = utcnow()
        async with SessionLocal() as db:
            module = await db.get(Module, runner.module_id)
            module.push_unified = True
            db.add(PushBatch(
                cycle_id=cycle, idempotency_key=f"unified:{cycle}", status="pending",
                expected_count=1, trigger_at=now - timedelta(minutes=1),
            ))
            db.add(PushPool(
                cycle_id=cycle, module_id=runner.module_id, module_key=module.key,
                module_name=module.name, status="failed", trigger="schedule",
                message="请求超时",
            ))
            db.add(ModuleRetry(
                module_id=runner.module_id, cycle_id=cycle,
                retry_group_id=uuid.uuid4().hex, notify=True, accounts=[],
                retry_at=now + timedelta(hours=1),
            ))
            await db.commit()
        monkeypatch.setattr(
            module_retries, "load_unified_settings",
            AsyncMock(return_value={"timeout_enabled": False, "timeout_time": "23:30"}),
        )
        async with SessionLocal() as db:
            assert await push_delivery.flush_batch(cycle, wait_for_retries=True) is False
            batch = await db.scalar(
                select(PushBatch).where(PushBatch.cycle_id == cycle)
            )
            assert batch is not None and batch.status == "pending"
    finally:
        await clear_push_cycle(cycle)


@pytest.mark.parametrize("already_sent", [False, True])
async def test_retry_updates_pending_report_without_resending(runner, monkeypatch, already_sent):
    cycle = "2026-04-03"
    await clear_push_cycle(cycle)
    async with SessionLocal() as db:
        module = await db.get(Module, runner.module_id)
        module.push_unified = True
        await db.commit()
    runner.notify.side_effect = runner.send_notification
    runner.run.side_effect = [
        {"success": False, "message": "请求超时"},
        {"success": True, "message": "签到成功"},
    ]
    monkeypatch.setattr(push_pool, "cycle_id_for", lambda: cycle)
    config = {
        "channel": "bark",
        "config": {},
        "title_template": "签到",
        "body_template": "{result}",
    }
    monkeypatch.setattr(push_delivery, "load_push_config", AsyncMock(return_value=config))
    send = AsyncMock(return_value={"sent": True})
    monkeypatch.setattr(push_delivery, "send_message", send)
    try:
        await execution.run_scheduled(runner.module_id)
        if already_sent:
            assert await push_pool.flush_batch(cycle)
        runner.now = (await require_pending(runner.module_id)).retry_at
        await execution.run_scheduled(runner.module_id, timeout_retry=True)
        assert await pending(runner.module_id) is None
        if not already_sent:
            assert await push_pool.flush_batch(cycle)
        send.assert_awaited_once()
        expected = "失败（请求超时）" if already_sent else "成功（签到成功）"
        assert send.await_args is not None
        assert f"超时重试测试：{expected}" in send.await_args.args[3]
        async with SessionLocal() as db:
            assert await db.scalar(select(PushPool).where(PushPool.cycle_id == cycle)) is None
            assert (await db.get(Module, runner.module_id)).last_status == "success"
    finally:
        async with SessionLocal() as db:
            for model in (PushPool, PushRecord, PushBatch):
                await db.execute(delete(model).where(model.cycle_id == cycle))
            await db.commit()


@pytest.mark.parametrize("remove", [True, False])
async def test_disable_or_delete_cancels_retry(runner, remove):
    runner.run.return_value = {"success": False, "message": "连接超时"}
    await execution.run_scheduled(runner.module_id)
    assert await pending(runner.module_id) is not None
    async with SessionLocal() as db:
        if remove:
            await delete_module(str(runner.module_id), delete_files=False, db=db)
        else:
            await toggle_module(runner.module_id, ToggleRequest(enabled=False), db)
    assert await pending(runner.module_id) is None


async def test_scheduler_recovers_a_single_retry_and_survives_refresh(runner, monkeypatch):
    module_id = runner.module_id
    runner.run.side_effect = [TimeoutError("请求超时"), {"success": True, "message": "成功"}]
    runner.now = utcnow()
    await execution.run_scheduled(module_id)
    due = (await require_pending(module_id)).retry_at
    service = SchedulerService()
    job_id = f"module:{module_id}:retry"
    service.start()
    try:
        await service.recover_retries()
        await service.refresh_module(module_id)
        assert service.scheduler is not None
        assert service.scheduler.get_job(job_id).next_run_time == due
    finally:
        service.shutdown()

    # Simulate a restart after the due time. Let APScheduler actually invoke its callback.
    monkeypatch.setattr(execution, "utcnow", utcnow)
    async with SessionLocal() as db:
        row = await db.get(ModuleRetry, module_id)
        row.retry_at = utcnow() - timedelta(seconds=10)
        await db.commit()
    restarted = SchedulerService()
    restarted.start()
    completed = asyncio.get_running_loop().create_future()

    def on_completion(event):
        if event.job_id == job_id and not completed.done():
            completed.set_result(event)

    try:
        assert restarted.scheduler is not None
        restarted.scheduler.add_listener(on_completion, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
        await restarted.recover_retries()
        event = await asyncio.wait_for(completed, timeout=5)
        assert event.exception is None
        assert event.retval is not None
        assert runner.run.await_count == 2
        assert await pending(module_id) is None
        assert [log.id for log in await history(module_id)] == [event.retval]
        assert restarted.scheduler.get_job(job_id) is None
    finally:
        restarted.shutdown()


@pytest.mark.parametrize("failure", ["before", "after", "cancel"])
async def test_retry_commit_failure_never_publishes_or_loses_the_claim(runner, monkeypatch, failure):
    mid = runner.module_id
    runner.run.side_effect = [TimeoutError("请求超时"), {"success": True}, {"success": True}]
    first = await execution.run_scheduled(mid)
    queued = await require_pending(mid)
    runner.now = queued.retry_at
    hub = ExecutionHub()
    monkeypatch.setattr(execution, "hub", hub)
    finish = Mock(wraps=hub.finish)
    monkeypatch.setattr(hub, "finish", finish)
    commit = AsyncSession.commit
    injected = False

    async def fail_final_commit(db):
        nonlocal injected
        if not injected and any(
            isinstance(row, ExecutionLog) and row.trigger == "retry" and row.status == "success"
            for row in db.identity_map.values()
        ):
            injected = True
            if failure == "after":
                await commit(db)  # Connection lost after SQLite accepted COMMIT.
            if failure == "cancel":
                raise asyncio.CancelledError
            raise OSError("missing COMMIT acknowledgement")
        await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", fail_final_commit)
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else execution.ExecutionError):
        await execution.run_scheduled(mid, timeout_retry=True)
    assert injected
    assert not execution.is_module_running(mid)
    assert hub.metrics()["active_executions"] == 0
    finish.assert_not_called()
    runner.notify.assert_not_awaited()
    retained = await require_pending(mid)
    assert retained.retry_group_id == queued.retry_group_id
    assert retained.accounts == queued.accounts
    logs = await history(mid)
    if failure == "after":
        assert retained.retry_at is None
        assert len(logs) == 1 and logs[0].status == "success"
        runner.now += timedelta(hours=3)
        assert await execution.run_scheduled(mid, timeout_retry=True) is None
        assert runner.run.await_count == 2
    else:
        assert retained.retry_at == runner.now + timedelta(hours=1)
        assert logs[0].id == first and [row.status for row in logs] == ["failed", "failed"]
        assert await ring_log.read_execution_async(first)
        runner.now = retained.retry_at
        assert await execution.run_scheduled(mid, timeout_retry=True) is not None
        runner.notify.assert_awaited_once()
        assert await pending(mid) is None


async def test_registration_error_keeps_committed_retry_and_only_one_job(runner, monkeypatch):
    from app.services import scheduler

    service = SchedulerService()
    service.start()
    monkeypatch.setattr(scheduler, "scheduler_service", service)
    runner.now = utcnow()
    runner.run.side_effect = [TimeoutError("连接超时"), {"success": True}]
    retry = service.schedule_retry
    register = Mock(side_effect=RuntimeError("scheduler temporarily unavailable"))
    monkeypatch.setattr(service, "schedule_retry", register)
    try:
        mid = runner.module_id
        log_id = await execution.run_scheduled(mid)
        assert log_id is not None
        assert execution.hub.subscribe(log_id).status == "failed"
        assert (await history(mid))[0].status == "failed"
        queued = await require_pending(mid)
        assert queued.retry_at == runner.now + timedelta(hours=1)
        assert register.called
        runner.notify.assert_not_awaited()
        monkeypatch.setattr(service, "schedule_retry", retry)
        await service.recover_retries()
        await service.recover_retries()
        assert service.scheduler is not None
        jobs = [j for j in service.scheduler.get_jobs() if j.id == f"module:{mid}:retry"]
        assert len(jobs) == 1 and jobs[0].next_run_time == queued.retry_at
        runner.now = queued.retry_at
        results = await asyncio.gather(*(jobs[0].func(*jobs[0].args) for _ in range(2)))
        assert results.count(None) == 1 and runner.run.await_count == 2
        assert await pending(mid) is None
        runner.notify.assert_awaited_once()
    finally:
        service.shutdown()


async def test_retry_write_failure_cannot_be_treated_as_a_final_result(runner, monkeypatch):
    runner.run.side_effect = [TimeoutError("请求超时"), TimeoutError("请求超时")]
    await execution.run_scheduled(runner.module_id)
    queued = await require_pending(runner.module_id)
    runner.now = queued.retry_at
    monkeypatch.setattr(execution, "store_next_retry", AsyncMock(side_effect=OSError("retry write")))
    with pytest.raises(execution.ExecutionError):
        await execution.run_scheduled(runner.module_id, timeout_retry=True)
    runner.notify.assert_not_awaited()
    assert (await require_pending(runner.module_id)).retry_at == runner.now + timedelta(hours=1)


async def test_unconfirmed_attempt_disconnects_live_stream_without_done():
    from app.routers.logs import _drain_live, _ReplayState

    hub = ExecutionHub()
    hub.begin(1)
    subscription = hub.subscribe(1)
    assert subscription.queue is not None
    hub.abort(1)
    async with asyncio.timeout(1):
        frames = [item async for item in _drain_live(1, Mock(), subscription.queue, _ReplayState(0))]
    assert frames == [] and hub.active_streams() == 0


async def test_manual_group_and_its_retry_remain_silent(runner, monkeypatch):
    from app.models import ModuleGroup, ModuleGroupMember, ModuleGroupSchedule
    from app.services import module_groups, scheduler

    mid = runner.module_id
    async with SessionLocal.begin() as db:
        group = ModuleGroup(name=f"manual-{mid}", type="execution", push_unified=True)
        db.add(group)
        await db.flush()
        gid = group.id
        db.add(ModuleGroupMember(group_id=gid, module_id=mid, position=0))
        plan = ModuleGroupSchedule(group_id=gid, period_start=runner.now.date(), scheduled_at=runner.now)
        db.add(plan)
    notify = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(module_groups, "_send_group_push", notify)
    monkeypatch.setattr(push_pool, "record_unified_result", record)
    monkeypatch.setattr(scheduler.scheduler_service, "refresh_group", AsyncMock())
    runner.run.side_effect = [TimeoutError("请求超时"), {"success": False, "message": "账号过期"}]
    try:
        result = await module_groups.execute_execution_group(gid, scheduled=False)
        assert result == {"success": 0, "failed": 1}
        assert [log.trigger for log in await history(mid)] == ["manual"]
        queued = await require_pending(mid)
        assert queued.notify is False
        runner.now = queued.retry_at
        assert await execution.run_scheduled(mid, timeout_retry=True) is not None
        assert [log.trigger for log in await history(mid)] == ["manual", "retry"]
        notify.assert_not_awaited()
        record.assert_not_awaited()
        runner.notify.assert_not_awaited()
        async with SessionLocal() as db:
            assert (await db.get(ModuleGroupSchedule, plan.id)).status == "pending"
            assert (await db.get(ModuleGroup, gid)).last_scheduled_run_at is None
    finally:
        async with SessionLocal.begin() as db:
            await db.execute(delete(ModuleGroupSchedule).where(ModuleGroupSchedule.group_id == gid))
            await db.execute(delete(ModuleGroupMember).where(ModuleGroupMember.group_id == gid))
            await db.execute(delete(ModuleGroup).where(ModuleGroup.id == gid))


@pytest.mark.parametrize("case", ["unfinished", "committed", "changed", "expired"])
async def test_restart_only_restores_unconfirmed_matching_retry(runner, monkeypatch, case):
    from app.services import maintenance

    mid = runner.module_id
    runner.run.side_effect = TimeoutError("连接超时")
    await execution.run_scheduled(mid)
    queued = await require_pending(mid)
    runner.now = queued.retry_at
    async with SessionLocal.begin() as db:
        module = await db.get(Module, mid)
        module.push_unified = case == "expired"
        attempt = await module_retries.claim_retry(db, module, runner.now)
        assert attempt is not None
        log = await execution._create_log(module, "retry")
        log.retry_group_id = "other" if case == "changed" else attempt.group_id
        if case == "committed":
            log.status = module.last_status = "success"
            log.finished_at = runner.now
        db.add(log)
    if case == "expired":
        runner.now += timedelta(hours=3)
    monkeypatch.setattr(maintenance, "utcnow", lambda: runner.now)
    for _ in range(2):
        await maintenance.mark_stale_running_logs()
        await module_retries.discard_interrupted_retries()
    if case == "unfinished":
        restored = await require_pending(mid)
        assert restored.retry_at == runner.now + timedelta(hours=1)
        assert restored.accounts == queued.accounts and restored.retry_group_id == queued.retry_group_id
    else:
        assert await pending(mid) is None
    assert (await history(mid))[-1].status == ("success" if case == "committed" else "failed")
    runner.notify.assert_not_awaited()


async def test_after_midnight_member_uses_original_group_cutoff(runner, monkeypatch):
    from app.models import ModuleGroup, ModuleGroupMember
    from app.services import module_groups

    runner.now = datetime(2026, 4, 3, 16, 0, 10, tzinfo=timezone.utc)
    runner.run.side_effect = TimeoutError("请求超时")
    config = {"timeout_enabled": False, "timeout_time": "23:30"}
    monkeypatch.setattr(module_retries, "load_unified_settings", AsyncMock(return_value=config))
    async with SessionLocal.begin() as db:
        group = ModuleGroup(name=f"midnight-{runner.module_id}", type="execution", push_unified=True)
        db.add(group)
        await db.flush()
        member = ModuleGroupMember(group_id=group.id, module_id=runner.module_id)
        db.add(member)
        module = await db.get(Module, runner.module_id)
    try:
        assert await module_groups._run_group_members([(member, module)], cycle_id="2026-04-03") == 0
        assert runner.run.await_count == 1
        assert await pending(module.id) is None
        runner.notify.assert_not_awaited()
    finally:
        async with SessionLocal.begin() as db:
            await db.execute(delete(ModuleGroupMember).where(ModuleGroupMember.group_id == group.id))
            await db.execute(delete(ModuleGroup).where(ModuleGroup.id == group.id))
