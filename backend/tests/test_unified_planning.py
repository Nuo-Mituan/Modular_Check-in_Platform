"""Daily plan changes through the actual settings, module and group entry points."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from freezegun import freeze_time
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.crypto import EncryptionContext, parameter_cipher
from app.models import (
    Base, Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule, ModuleRetry,
    ModuleSchedule, PushBatch, PushConfig, PushPool, User,
)
from app.routers import groups, modules, push as routes
from app.schemas import (
    GroupModuleAdd, ModuleGroupUpdate, ModuleUpdateRequest, PushUnifiedSettingsUpdate, ToggleRequest,
)
from app.services import (
    module_deletion, module_groups, module_retries, push, push_delivery, push_lock, push_outbox,
    push_pool, push_state, scheduler, schedules,
)
from app.services.lock_registry import KeyLockRegistry
from app.timeutils import utcnow

DAY = date(2026, 5, 7)
CYCLE = DAY.isoformat()
MAIN = f"system:unified-main:{CYCLE}"


def at(hhmm):
    return datetime.fromisoformat(f"{CYCLE}T{hhmm}:00+08:00")


@pytest_asyncio.fixture(loop_scope="function")
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Asia/Shanghai")
    monkeypatch.setattr(settings, "account_interval_min_seconds", 120)
    monkeypatch.setattr(settings, "account_interval_max_seconds", 180)
    monkeypatch.setattr(settings, "modules_dir", tmp_path)
    monkeypatch.setattr(settings, "push_retry_attempts", 1)
    monkeypatch.setattr(push_lock, "_locks", KeyLockRegistry[str]())
    monkeypatch.setattr(schedules, "_schedule_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(schedules, "_group_plan_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(module_groups, "_group_locks", KeyLockRegistry[int]())
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'plans.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    for component in (module_groups, push_state, push_pool, push_delivery, scheduler, schedules,
                      module_retries, push, push_outbox, modules):
        monkeypatch.setattr(component, "SessionLocal", factory)
    service = scheduler.SchedulerService()
    for component in (scheduler, modules, groups):
        monkeypatch.setattr(component, "scheduler_service", service)
    send = AsyncMock(return_value={"sent": True})
    monkeypatch.setattr(push_delivery, "send_message", send)
    monkeypatch.setattr(push_delivery, "_load_push_config", AsyncMock(return_value={"channel": "fake", "config": {}}))
    monkeypatch.setattr(push_delivery, "drain_outbox", AsyncMock())
    monkeypatch.setattr(push_delivery, "ring_log", SimpleNamespace(append_push=lambda *_args, **_kwargs: 1))
    with freeze_time(at("09:00"), real_asyncio=True) as clock:
        jobs = AsyncIOScheduler(timezone=settings.timezone_info)
        jobs.start(paused=True)
        service._scheduler = jobs
        async with factory.begin() as db:
            db.add(User(id=3, username="admin", password_hash="unused"))
            db.add(PushConfig(id=1, channel="none", unified_timeout_enabled=True, unified_timeout_time="19:00"))
        try:
            yield SimpleNamespace(db=factory, jobs=jobs, service=service, send=send, clock=clock)
        finally:
            service.shutdown()
            await engine.dispose()


async def install(env, mid=1, *, start="10:00", timeout=300, accounts=1, grouped=False):
    key = f"m{mid}"
    def files():
        root = settings.modules_dir / key
        root.mkdir()
        (root / "config.json").write_text('{"name":"test","params":[]}')
        (root / "main.py").write_text('async def run(params): return {"success":True}')
    await asyncio.to_thread(files)
    encrypted = None
    if accounts > 1:
        encrypted = parameter_cipher.encrypt_accounts(
            [{"id": str(i), "params": {}} for i in range(accounts)],
            EncryptionContext(user_id=3, module_key=key, account_index=-1),
        )
    async with env.db.begin() as db:
        db.add(Module(id=mid, key=key, name=key, enabled=True, push_unified=True,
                      multi_account=accounts > 1, accounts_encrypted=encrypted,
                      start_time=start, end_time=start, execution_timeout_seconds=timeout))
        if grouped:
            if mid == 1:
                db.add(ModuleGroup(id=1, name="team", type="execution", push_unified=True,
                                   start_time=start, end_time=start))
            db.add(ModuleGroupMember(module_id=mid, group_id=1, position=mid))
    if grouped:
        await env.service.refresh_group(1)
    else:
        await env.service.refresh_module(mid)


async def state(env):
    async with env.db() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == CYCLE))
        rows = list(await db.scalars(select(PushPool).order_by(PushPool.module_id)))
        return batch, rows


async def result(mid, *, trigger="schedule"):
    await push_pool.record_unified_result(mid, status="success", message="ok", details="ok", trigger=trigger)


async def assert_plan(env, trigger):
    batch, _ = await state(env)
    assert batch.trigger_at == trigger
    assert batch.timeout_at == (at("19:00") if trigger < at("19:00") else None)
    assert env.jobs.get_job(MAIN).trigger.run_date == trigger
    assert env.jobs.get_job(scheduler.UNIFIED_SWEEP_JOB_ID).trigger.run_date == min(
        trigger, utcnow() + timedelta(minutes=5),
    )


async def test_counts_survive_early_success_and_detail_cleanup(env):
    await install(env)
    await install(env, 2, start="11:00")
    await push_pool.refresh_unified_plan()
    batch, rows = await state(env)
    assert batch.pending_count == batch.expected_count == len(rows) == 2
    await result(1, trigger="manual")
    batch, rows = await state(env)
    assert (batch.success_count, batch.pending_count) == (1, 1)
    assert [row.status for row in rows] == ["success", "pending"]
    env.send.assert_not_awaited()
    await result(2)
    await push_pool.refresh_unified_plan()
    batch, rows = await state(env)
    assert (batch.status, batch.expected_count, batch.success_count, batch.pending_count) == ("sent", 2, 2, 0)
    assert not rows and batch.details_cleared and "成功：2" in batch.summary
    env.send.assert_awaited_once()


async def test_group_membership_and_deletion_counts_are_transactional(env):
    await install(env, grouped=True)
    await install(env, 2, start="15:00")
    await push_pool.refresh_unified_plan()
    async with env.db() as db:
        await module_groups.add_module(db, 1, 2)
    batch, rows = await state(env)
    assert batch.pending_count == batch.expected_count == len(rows) == 1 and rows[0].group_id == 1
    async with env.db() as db:
        await module_groups.remove_module(db, 1, 1)
    batch, rows = await state(env)
    assert [(row.module_id, row.group_id) for row in rows] == [(1, None), (2, 1)]
    assert batch.pending_count == batch.expected_count == 2
    await push_pool.record_group_unified_result(1, status="success", message="ok", details="ok")
    batch, _ = await state(env)
    assert (batch.success_count, batch.pending_count) == (1, 1)
    async with env.db() as db:
        await module_deletion._remove_rows(db, await db.get(Module, 1))
        current = await db.scalar(select(PushBatch))
        assert (current.success_count, current.expected_count, current.pending_count) == (1, 1, 0)
        await db.rollback()
    batch, rows = await state(env)
    assert batch.expected_count == len(rows) == 2


@pytest.mark.parametrize("grouped", [False, True])
async def test_multi_account_budget_and_retry_cutoff(env, grouped):
    await install(env, accounts=2, timeout=10, grouped=grouped)
    if grouped:
        await install(env, 2, accounts=3, timeout=20, grouped=True)
    await push_pool.refresh_unified_plan()
    deadline = at("10:00") + timedelta(seconds=200 + (420 if grouped else 0))
    await assert_plan(env, deadline)
    env.clock.move_to(at("10:00") + timedelta(seconds=10))
    assert (await push_delivery.flush_due_batches()).total_processed == 0
    assert (await state(env))[1][0].status == "pending"
    env.send.assert_not_awaited()
    if not grouped:
        async with env.db.begin() as db:
            db.add(ModuleRetry(module_id=1, cycle_id=CYCLE, notify=True, accounts=[], retry_at=at("11:00")))
        await result(1)
        env.clock.move_to(at("11:30"))
        assert (await push_delivery.flush_due_batches()).total_processed == 0
        env.send.assert_not_awaited()
        env.clock.move_to(at("19:00"))
        assert (await push_delivery.flush_due_batches()).sent == 1
        env.send.assert_awaited_once()


@pytest.mark.parametrize("grouped", [False, True])
async def test_zero_timeout_respects_known_wait_and_configured_cutoff(env, grouped):
    await install(env, start="18:59", accounts=2, timeout=0, grouped=grouped)
    await push_pool.refresh_unified_plan()
    await assert_plan(env, at("19:02"))
    async with env.db.begin() as db:
        await db.execute(update(PushConfig).values(unified_timeout_time="22:30", unified_timeout_enabled=False))
    await push_pool.refresh_unified_plan()
    batch, _ = await state(env)
    assert batch.trigger_at == at("22:30") and batch.timeout_at is None


@pytest.mark.parametrize("failure", ["plan", "register", "sweep", "none", "empty"])
async def test_settings_committed_even_if_planner_fails(env, monkeypatch, failure):
    if failure != "empty":
        await install(env)
    if failure == "plan":
        monkeypatch.setattr(scheduler, "configure_daily_batch", AsyncMock(side_effect=RuntimeError("plan")))
    if failure == "register":
        add = env.jobs.add_job
        def register(*args, **kwargs):
            if kwargs.get("id") == MAIN:
                raise RuntimeError("register")
            return add(*args, **kwargs)
        monkeypatch.setattr(env.jobs, "add_job", register)
    if failure == "sweep":
        monkeypatch.setattr(env.service, "_next_unified_sweep_at", AsyncMock(side_effect=RuntimeError("sweep")))
    async with env.db() as db:
        response = await routes.update_unified_settings(
            PushUnifiedSettingsUpdate(timeout_enabled=True, timeout_time="21:15"), db,
        )
    assert response.plan_refresh_pending is (failure not in {"none", "empty"})
    async with env.db() as db:
        assert (await db.get(PushConfig, 1)).unified_timeout_time == "21:15"
    await env.service._plan_unified_batch()
    assert env.jobs.get_job(scheduler.UNIFIED_SWEEP_JOB_ID) is not None


async def test_module_save_pause_resume_and_stale_callback(env):
    await install(env)
    await push_pool.refresh_unified_plan()
    await assert_plan(env, at("10:05"))
    obsolete = env.jobs.get_job(MAIN)
    async with env.db() as db:
        await modules.update_module(1, ModuleUpdateRequest(start_time="16:00", end_time="16:00"), db)
    await assert_plan(env, at("16:05"))
    env.clock.move_to(at("10:05"))
    await obsolete.func(*obsolete.args, **obsolete.kwargs)
    env.send.assert_not_awaited()
    assert (await state(env))[1][0].status == "pending"
    async with env.db() as db:
        await modules.toggle_module(1, ToggleRequest(enabled=False), db)
    assert env.jobs.get_job(MAIN) is None and await state(env) == (None, [])
    async with env.db() as db:
        await modules.toggle_module(1, ToggleRequest(enabled=True), db)
    await assert_plan(env, at("16:05"))
    async with env.db() as db:
        await modules.update_module(1, ModuleUpdateRequest(push_unified=False), db)
    assert env.jobs.get_job(MAIN) is None and await state(env) == (None, [])


@pytest.mark.parametrize("grouped", [False, True])
async def test_regeneration_replaces_both_plans(env, monkeypatch, grouped):
    await install(env, grouped=grouped)
    await push_pool.refresh_unified_plan()
    await assert_plan(env, at("10:05"))
    model = ModuleGroup if grouped else Module
    async with env.db.begin() as db:
        await db.execute(update(model).values(end_time="18:00"))
    monkeypatch.setattr(module_groups if grouped else schedules, "random_scheduled_at", lambda *_a, **_kw: at("15:00"))
    async with env.db() as db:
        if grouped:
            await groups.regenerate_group_schedule(1, db)
        else:
            await modules.regenerate_schedule(1, db)
    await assert_plan(env, at("15:05"))
    async with env.db.begin() as db:
        await db.execute(update(model).values(enabled=False) if not grouped else update(model).values(push_unified=False))
    await push_pool.refresh_unified_plan()
    assert env.jobs.get_job(MAIN) is None
    env.send.assert_not_awaited()


async def test_group_time_and_membership_change_replan(env):
    await install(env, grouped=True)
    await install(env, 2, start="15:00")
    await push_pool.refresh_unified_plan()
    await assert_plan(env, at("15:05"))
    async with env.db() as db:
        await groups.add_group_module(1, GroupModuleAdd(module_id=2), db)
    await assert_plan(env, at("10:10"))
    async with env.db() as db:
        await groups.update_group(1, ModuleGroupUpdate(start_time="16:00", end_time="16:00"), db)
    await assert_plan(env, at("16:10"))
    async with env.db() as db:
        await groups.remove_group_module(1, 2, db)
    await assert_plan(env, at("16:05"))
    batch, rows = await state(env)
    assert batch.expected_count == batch.pending_count == len(rows) == 2


async def test_replan_cannot_replace_inflight_snapshot(env):
    await install(env)
    await push_pool.refresh_unified_plan()
    env.clock.move_to(at("10:05"))
    entered, release = asyncio.Event(), asyncio.Event()
    async def send(*args, **kwargs):
        entered.set()
        await release.wait()
        return {"sent": True}
    env.send.side_effect = send
    task = asyncio.create_task(push_delivery.flush_batch(CYCLE))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        before, _ = await state(env)
        async with env.db.begin() as db:
            await db.execute(update(Module).values(enabled=False))
        await asyncio.wait_for(push_pool.refresh_unified_plan(), 5)
        batch, rows = await state(env)
        assert batch is not None and batch.delivery_claim_token == before.delivery_claim_token
        assert batch.trigger_at == before.trigger_at and len(rows) == 1
    finally:
        release.set()
        assert await task
    batch, rows = await state(env)
    assert batch.status == "sent" and batch.expected_count == 1 and not rows


@pytest.mark.parametrize("grouped", [False, True])
async def test_restart_registers_missing_plans_before_unified_jobs(env, grouped):
    await install(env, grouped=grouped)
    model = ModuleGroupSchedule if grouped else ModuleSchedule
    async with env.db.begin() as db:
        await db.execute(update(model).values(status="cancelled"))
        db.add(PushBatch(cycle_id=CYCLE, trigger_at=at("09:00"), status="pending"))
    env.service.shutdown()
    env.service.start(paused=True)
    env.jobs = env.service.scheduler
    async with env.db() as db:
        loaded = list(await db.scalars(select(Module)))
    await env.service.reconcile_groups()
    await env.service.reconcile(loaded)
    await push_pool.refresh_unified_plan()
    await assert_plan(env, at("10:05"))
    await env.service._sweep_unified_batches()
    env.send.assert_not_awaited()


async def test_failed_refresh_retries_on_next_sweep_before_stale_work(env, monkeypatch):
    await install(env)
    await push_pool.refresh_unified_plan()
    old = env.jobs.get_job(MAIN)
    async with env.db.begin() as db:
        await db.execute(update(ModuleSchedule).values(scheduled_at=at("16:00")))
    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "configure_daily_batch", AsyncMock(side_effect=RuntimeError("offline")))
        await env.service._plan_unified_batch()
        env.clock.move_to(at("10:05"))
        await old.func(*old.args, **old.kwargs)
        env.send.assert_not_awaited()
    await env.service._sweep_unified_batches()
    await assert_plan(env, at("16:05"))
    env.send.assert_not_awaited()


async def test_empty_schedule_cannot_be_sent_by_old_callback(env):
    await install(env)
    await push_pool.refresh_unified_plan()
    old = env.jobs.get_job(MAIN)
    async with env.db.begin() as db:
        await db.execute(update(ModuleSchedule).values(status="cancelled"))
    await push_pool.refresh_unified_plan()
    assert env.jobs.get_job(MAIN) is None and (await state(env))[0].trigger_at is None
    env.clock.move_to(at("10:05"))
    await old.func(*old.args, **old.kwargs)
    env.send.assert_not_awaited()
    assert (await state(env))[1][0].status == "pending"


@pytest.mark.parametrize("grouped", [False, True])
async def test_old_callback_cannot_send_between_regeneration_and_registration(env, monkeypatch, grouped):
    await install(env, grouped=grouped)
    await push_pool.refresh_unified_plan()
    old = env.jobs.get_job(MAIN)
    model = ModuleGroup if grouped else Module
    async with env.db.begin() as db:
        await db.execute(update(model).values(end_time="18:00"))
    monkeypatch.setattr(module_groups if grouped else schedules, "random_scheduled_at", lambda *_a, **_kw: at("15:00"))
    method = "refresh_group" if grouped else "refresh_module"
    refresh = getattr(env.service, method)
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed(mid):
        entered.set()
        await release.wait()
        return await refresh(mid)
    monkeypatch.setattr(env.service, method, delayed)
    async with env.db() as db, asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        regenerate = groups.regenerate_group_schedule if grouped else modules.regenerate_schedule
        tasks.create_task(regenerate(1, db))
        try:
            await entered.wait()
            env.clock.move_to(at("10:05"))
            await old.func(*old.args, **old.kwargs)
        finally:
            release.set()
    env.send.assert_not_awaited()
    await assert_plan(env, at("15:05"))


async def test_early_delivery_rechecks_membership_after_reading_channel(env, monkeypatch):
    await install(env)
    await push_pool.refresh_unified_plan()
    # The previous last result is ready, but another module joins before the claim.
    async def add_expected_module():
        await install(env, 2, start="15:00")
        async with env.db.begin() as db:
            await push_state.sync_changed_expectations(db)
        return {"channel": "fake", "config": {}}

    monkeypatch.setattr(push_delivery, "_load_push_config", add_expected_module)
    await result(1)
    env.send.assert_not_awaited()
    await push_pool.refresh_unified_plan()
    await assert_plan(env, at("15:05"))
    batch, rows = await state(env)
    assert batch.status == "pending" and [row.status for row in rows] == ["success", "pending"]


@pytest.mark.parametrize("grouped", [False, True])
async def test_removing_last_detail_preserves_failed_fallback_snapshot(env, grouped):
    await install(env, grouped=grouped)
    await push_pool.refresh_unified_plan()
    env.clock.move_to(at("19:01"))
    env.send.return_value = {"sent": False, "error": "provider unavailable"}
    assert await push_delivery.flush_batch(CYCLE, mode="timeout")
    failed, rows = await state(env)
    assert failed.status == "failed" and not failed.details_cleared and len(rows) == 1
    async with env.db() as db:
        if grouped:
            await module_groups.delete_group(db, 1)
        else:
            await module_deletion._remove_rows(db, await db.get(Module, 1))
            await db.commit()
    batch, rows = await state(env)
    assert not rows and batch.details_cleared
    assert batch.summary == failed.summary and batch.status == "failed"
    assert batch.timeout_count == batch.expected_count == 1


async def test_stale_planner_cannot_restore_invalidated_time(env, monkeypatch):
    from sqlalchemy.exc import OperationalError

    await install(env)
    await push_pool.refresh_unified_plan()
    async with env.db.begin() as db:
        await db.execute(update(ModuleSchedule).values(scheduled_at=at("11:00")))
    original = push_pool.scheduled_deadlines
    committed = False

    async def edit():
        nonlocal committed
        async with env.db.begin() as db:
            await (await db.connection()).exec_driver_sql("PRAGMA busy_timeout=0")
            await db.execute(update(ModuleSchedule).values(scheduled_at=at("16:00")))
            await push_state.invalidate_report_time(db, CYCLE)
        committed = True

    async def interleave(*args):
        times = await original(*args)
        try:
            await edit()
        except OperationalError as exc:
            # A planner holding the SQLite writer slot wins. Retry the edit after it commits.
            assert "database is locked" in str(exc)
        return times

    with monkeypatch.context() as patch:
        patch.setattr(push_pool, "scheduled_deadlines", interleave)
        await push_pool.refresh_unified_plan()
    if not committed:
        await edit()
    batch, _ = await state(env)
    assert batch.trigger_at is None and batch.timeout_at is None
    await push_pool.refresh_unified_plan()
    await assert_plan(env, at("16:05"))


async def test_scan_invalidates_old_callback_before_reconciliation(env, monkeypatch):
    await install(env)
    await push_pool.refresh_unified_plan()
    old = env.jobs.get_job(MAIN)
    await asyncio.to_thread((settings.modules_dir / "m1" / "config.json").write_text, "{")
    reconcile = env.service.reconcile

    async def interleave(all_modules):
        env.clock.move_to(at("10:05"))
        await old.func(*old.args, **old.kwargs)
        return await reconcile(all_modules)

    monkeypatch.setattr(env.service, "reconcile", interleave)
    async with env.db() as db:
        assert (await modules.scan_modules(db)).invalid
    env.send.assert_not_awaited()
    assert env.jobs.get_job(MAIN) is None and await state(env) == (None, [])


@pytest.mark.parametrize("unavailable", ["paused", "invalid"])
async def test_late_result_cannot_reinsert_a_removed_expectation(env, unavailable):
    await install(env)
    await install(env, 2, start="16:00")
    await push_pool.refresh_unified_plan()
    async with env.db.begin() as db:
        module = await db.get(Module, 1)
        if unavailable == "paused":
            module.enabled = False
        else:
            module.load_error = "missing entry"
        await push_state.sync_changed_expectations(db)
    await push_pool.refresh_unified_plan()
    await result(1)
    batch, rows = await state(env)
    assert [(row.module_id, row.status) for row in rows] == [(2, "pending")]
    assert batch.expected_count == batch.pending_count == 1
    await assert_plan(env, at("16:05"))
    env.send.assert_not_awaited()


async def test_group_owned_module_plan_is_revoked_and_rejected(env):
    from fastapi import HTTPException
    from app.scheduling import ScheduleError

    await install(env)
    async with env.db.begin() as db:
        db.add(ModuleGroup(id=1, name="managed", type="execution", start_time="11:00", end_time="11:00"))
    async with env.db() as db:
        await groups.add_group_module(1, GroupModuleAdd(module_id=1), db)
        with pytest.raises(HTTPException) as error:
            await modules.regenerate_schedule(1, db)
        assert error.value.status_code == 409 and "执行分组" in error.value.detail
    with pytest.raises(ScheduleError, match="执行分组"):
        await schedules.regenerate_current_schedule(1)
    assert (await schedules.apply_fallback(1))[1] is False
    assert await schedules.ensure_current_schedule(1) is None
    async with env.db() as db:
        assert await db.scalar(select(ModuleSchedule.status)) == "cancelled"
        assert env.jobs.get_job("module:1:exec") is None
        await groups.remove_group_module(1, 1, db)
        await modules.regenerate_schedule(1, db)
    assert env.jobs.get_job("module:1:exec").trigger.run_date == at("10:00")


@pytest.mark.parametrize("join_first", [True, False])
async def test_join_and_regeneration_exclude_each_other(env, monkeypatch, join_first):
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncSession

    await install(env)
    async with env.db.begin() as db:
        db.add(ModuleGroup(id=1, name="managed", type="execution"))
    entered, release = asyncio.Event(), asyncio.Event()
    original = AsyncSession.commit

    async def stop(db):
        if not entered.is_set():
            entered.set()
            await release.wait()
        await original(db)

    async def change(join):
        async with env.db() as db:
            if join:
                await groups.add_group_module(1, GroupModuleAdd(module_id=1), db)
            else:
                await modules.regenerate_schedule(1, db)

    monkeypatch.setattr(AsyncSession, "commit", stop)
    first = asyncio.create_task(change(join_first))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(HTTPException) as busy:
            await asyncio.wait_for(change(not join_first), 1)
        assert busy.value.status_code == 409
    finally:
        release.set()
        await asyncio.wait_for(first, 3)
    if not join_first:
        await change(True)
    assert env.jobs.get_job("module:1:exec") is None
    async with env.db() as db:
        assert await db.scalar(select(ModuleSchedule.status)) == "cancelled"


@pytest.mark.parametrize("count", [1, 24, 96])
async def test_group_plan_snapshot_query_count_and_order(env, count, record_property):
    from sqlalchemy import event

    async with env.db.begin() as db:
        for gid in range(1, count + 1):
            db.add(ModuleGroup(id=gid, name=f"g{gid}", type="execution", push_unified=True))
            db.add(ModuleGroupSchedule(group_id=gid, period_start=DAY, status="pending", scheduled_at=at("11:00")))
            db.add(Module(id=gid, name=f"m{gid}", key=f"m{gid}", enabled=True,
                          execution_timeout_seconds=gid, push_unified=True))
            db.add(ModuleGroupMember(module_id=gid, group_id=gid, position=1))
    statements = []
    def count_query(_conn, _cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)
    engine = env.db.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", count_query)
    try:
        batch = await push_pool.configure_daily_batch(CYCLE)
    finally:
        event.remove(engine, "before_cursor_execute", count_query)
    record_property("select_count", len(statements))
    assert len(statements) <= 15
    assert batch.pending_count == batch.expected_count == count
    assert batch.trigger_at == at("11:00") + timedelta(seconds=count)
    async with env.db.begin() as db:
        db.add(Module(id=1000, name="first", key="first", enabled=True, execution_timeout_seconds=200))
        db.add(ModuleGroupMember(module_id=1000, group_id=count, position=0))
    async with env.db() as db:
        ordered = dict((g.id, [m.id for m in members]) for g, members in await push_state._load_expected_groups(db, DAY))
        assert ordered[count] == [1000, count]
    assert (await push_pool.configure_daily_batch(CYCLE)).trigger_at == at("11:00") + timedelta(seconds=count + 200)


async def test_midnight_waits_for_planning_then_sends_one_complete_report(env):
    env.clock.move_to(at("00:00"))
    await install(env, start="00:00")
    async with env.db.begin() as db:
        db.add(Module(id=2, key="member", name="member", enabled=True, push_unified=True))
        db.add(ModuleGroup(id=1, name="later", type="execution", push_unified=True,
                           start_time="08:00", end_time="08:00"))
        db.add(ModuleGroupMember(group_id=1, module_id=2, position=0))
    env.clock.move_to(at("00:00") + timedelta(seconds=10))
    await result(1)
    env.send.assert_not_awaited()
    batch, rows = await state(env)
    assert (batch.expected_count, batch.pending_count) == (2, 1)
    assert [r.group_id for r in rows] == [None, 1]
    await env.service.plan_unified_batch()
    env.clock.move_to(at("00:05"))
    await push_delivery.flush_due_batches()
    env.send.assert_not_awaited()
    await env.service._plan_group(1)
    await assert_plan(env, at("08:05"))
    env.clock.move_to(at("08:00"))
    await push_pool.record_group_unified_result(1, status="success", message="ok", details="done")
    batch, rows = await state(env)
    assert (batch.status, batch.expected_count, batch.success_count) == ("sent", 2, 2)
    assert not rows
    env.send.assert_awaited_once()


@pytest.mark.parametrize("selection", ["early", "scheduled", "skipped"])
async def test_delivery_rechecks_missing_group_even_with_an_old_ready_pool(env, selection):
    await install(env)
    await push_pool.configure_daily_batch(CYCLE)
    async with env.db.begin() as db:
        await db.execute(update(PushBatch).values(trigger_at=utcnow()))
        await db.execute(update(PushPool).values(status="skipped" if selection == "skipped" else "success"))
        db.add(Module(id=2, key="member", name="m", enabled=True))
        db.add(ModuleGroup(id=2, name="g", type="execution", push_unified=True, start_time="12:00", end_time="12:00"))
        db.add(ModuleGroupMember(group_id=2, module_id=2, position=0))
    claim = await push_delivery._prepare_flush(CYCLE, "main", {}, selection=selection)
    assert claim is None
    batch, _ = await state(env)
    assert batch.delivery_started_at is None and batch.status == "pending"


@pytest.mark.parametrize("reason", ["non_occurrence", "empty", "cancelled", "expired"])
async def test_ineligible_groups_do_not_block_reporting(env, reason):
    await install(env)
    async with env.db.begin() as db:
        db.add(Module(id=2, key="member", name="m", enabled=True))
        db.add(ModuleGroup(id=2, name="g", type="execution", push_unified=True,
                           start_time="08:00" if reason == "expired" else "12:00", end_time="08:00" if reason == "expired" else "12:00",
                           repeat_cycle="weekly" if reason == "non_occurrence" else "daily", repeat_sub_value="1" if reason == "non_occurrence" else ""))
        if reason != "empty":
            db.add(ModuleGroupMember(group_id=2, module_id=2, position=0))
        if reason == "cancelled":
            db.add(ModuleGroupSchedule(group_id=2, period_start=DAY, status="cancelled", scheduled_at=at("12:00")))
    await result(1)
    env.send.assert_awaited_once()
