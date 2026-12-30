"""Frozen business dates, persisted plans and real APScheduler callback arguments."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from freezegun import freeze_time
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models import (
    Base, ExecutionLog, Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule,
    ModuleSchedule, PushBatch, PushPool, PushRecord,
)
from app.scheduling import ScheduleError
from app.services import (
    capture, execution, module_groups as groups, module_retries, push, push_delivery,
    push_lock, push_pool, push_state, scheduler, schedules,
)
from app.services.hub import ExecutionHub
from app.services.lock_registry import KeyLockRegistry
from app.timeutils import utcnow


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Asia/Shanghai")
    monkeypatch.setattr(push_lock, "_locks", KeyLockRegistry[str]())
    monkeypatch.setattr(schedules, "_schedule_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(schedules, "_group_plan_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(groups, "_group_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(execution, "_module_locks", KeyLockRegistry[int]())
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'occurrences.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    for component in (groups, scheduler, schedules, execution, module_retries, push_state,
                      push_pool, push_delivery, push):
        monkeypatch.setattr(component, "SessionLocal", factory)
    service = scheduler.SchedulerService()
    jobs = AsyncIOScheduler(timezone=settings.timezone_info)
    jobs.start(paused=True)
    service._scheduler = jobs
    monkeypatch.setattr(scheduler, "scheduler_service", service)
    monkeypatch.setattr(capture, "ring_log", Mock(append_execution=Mock(return_value=1)))
    monkeypatch.setattr(execution, "hub", ExecutionHub())
    perform = AsyncMock(return_value=execution.ExecutionOutcome("success", "ok"))
    monkeypatch.setattr(execution, "_perform", perform)
    monkeypatch.setattr(execution, "_send_execution_notification", AsyncMock())
    real_early = push_pool._flush_early_if_complete
    early = AsyncMock()
    monkeypatch.setattr(push_pool, "_flush_early_if_complete", early)
    monkeypatch.setattr(service, "refresh_unified_sweep", AsyncMock())
    try:
        yield SimpleNamespace(
            db=factory, service=service, jobs=jobs, perform=perform, early=early, real_early=real_early,
        )
    finally:
        service.shutdown()
        await engine.dispose()


async def install(env, group: bool, clock: str, *, cycle="daily", sub="", unified=False):
    fields = dict(start_time=clock, end_time=clock, repeat_cycle=cycle, repeat_sub_value=sub)
    async with env.db.begin() as db:
        db.add(Module(id=1, key="m", name="module", enabled=True, execution_timeout_seconds=600, **fields))
        if group:
            db.add(ModuleGroup(id=1, type="execution", name="group", push_unified=unified, **fields))
            db.add(ModuleGroupMember(group_id=1, module_id=1, position=0))
    return await refresh(env, group)


async def refresh(env, group: bool):
    if group:
        await env.service.refresh_group(1)
        return env.jobs.get_job("group:1:exec")
    await env.service.refresh_module(1)
    return env.jobs.get_job("module:1:exec")


async def invoke(job):
    assert job is not None
    await job.func(*job.args, **job.kwargs)


async def rows(env, group: bool):
    model = ModuleGroupSchedule if group else ModuleSchedule
    async with env.db() as db:
        return list(await db.scalars(select(model).order_by(model.period_start)))


@pytest.mark.parametrize("group,clock", [(False, "00:00"), (True, "00:00"), (True, "00:03"), (True, "00:05")])
async def test_fixed_plan_exists_before_midnight_and_rolls_forward_once(env, group, clock):
    with freeze_time("2026-04-02 22:00:00+08:00", real_asyncio=True) as frozen:
        job = await install(env, group, clock)
        original = await rows(env, group)
        assert len(original) == 1 and original[0].period_start == date(2026, 4, 3)
        due = datetime.fromisoformat(f"2026-04-03T{clock}:00+08:00")
        assert job.trigger.run_date == original[0].scheduled_at == due
        await invoke(job)
        env.perform.assert_not_awaited()
        assert (await rows(env, group))[0].status == "pending"
        frozen.move_to(due)
        await asyncio.gather(invoke(job), invoke(job))
        await invoke(job)
        env.perform.assert_awaited_once()
        assert env.perform.await_args.args[1] == "schedule"
        async with env.db() as db:
            assert list(await db.scalars(select(ExecutionLog.trigger))) == ["schedule"]
        plans = await rows(env, group)
        assert [(p.period_start, p.status) for p in plans] == [
            (date(2026, 4, 3), "executed"), (date(2026, 4, 4), "pending"),
        ]
        assert plans[0].scheduled_at == due and plans[1].scheduled_at == due + timedelta(days=1)
        next_job = await refresh(env, group)
        frozen.move_to(due + timedelta(days=1))
        await invoke(next_job)
        assert env.perform.await_count == 2


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("late", [0, 1, 300, 301, 3600])
async def test_restart_at_fixed_time_obeys_inclusive_grace(env, group, late):
    due = datetime.fromisoformat("2026-04-03T10:00:00+08:00")
    with freeze_time(due + timedelta(seconds=late), real_asyncio=True):
        job = await install(env, group, "10:00")
        if late <= 300:
            assert (await rows(env, group))[0].scheduled_at == due
            await invoke(job)
            await invoke(job)
            env.perform.assert_awaited_once()
        else:
            assert job is None
            assert not await rows(env, group)
            env.perform.assert_not_awaited()


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("cycle,sub,expected", [
    ("weekly", "1", "2026-04-06"), ("monthly_15", "", "2026-04-15"),
    ("monthly", "2", "2026-05-02"), ("yearly", "2-29", "2028-02-29"),
])
async def test_early_planning_skips_non_occurrence_days(env, group, cycle, sub, expected):
    with freeze_time("2026-04-03 00:00:01+08:00", real_asyncio=True):
        job = await install(env, group, "00:00", cycle=cycle, sub=sub)
        assert job is not None
        assert job.trigger.run_date.astimezone(settings.timezone_info).date().isoformat() == expected
        await invoke(job)
        env.perform.assert_not_awaited()
        assert [(p.period_start.isoformat(), p.status) for p in await rows(env, group)] == [(expected, "pending")]


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("new_clock", ["10:00", "16:00"])
async def test_stale_job_and_stale_completion_cannot_touch_new_generation(env, group, new_clock):
    with freeze_time("2026-04-03 09:00:00+08:00", real_asyncio=True) as frozen:
        old_job = await install(env, group, "10:00")
        old = (await rows(env, group))[0]
        if new_clock != "10:00":
            async with env.db() as db:
                if group:
                    await groups.update_group(db, 1, start_time=new_clock, end_time=new_clock)
                else:
                    module = await db.get(Module, 1)
                    module.start_time = module.end_time = new_clock
                    await schedules.commit_module_settings(db, module, schedule_changed=True)
        if group:
            await groups.regenerate_group_schedule(1)
        else:
            await schedules.regenerate_current_schedule(1)
        latest_job = await refresh(env, group)
        latest = (await rows(env, group))[0]
        assert old.generated_at != latest.generated_at
        frozen.move_to("2026-04-03 10:05:00+08:00")
        await invoke(old_job)
        env.perform.assert_not_awaited()
        assert (await rows(env, group))[0].status == "pending"
        started, release = asyncio.Event(), asyncio.Event()

        async def wait(*_):
            started.set()
            await release.wait()
            return execution.ExecutionOutcome("success", "ok")

        env.perform.side_effect = wait
        if new_clock == "16:00":
            frozen.move_to("2026-04-03 16:00:00+08:00")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(invoke(latest_job))
            await started.wait()
            try:
                await invoke(latest_job)
                await schedules.mark_schedule_finished(schedules.ScheduleIdentity.of(old))
                assert (await rows(env, group))[0].status == "running"
                with pytest.raises(ScheduleError):
                    if group:
                        await groups.regenerate_group_schedule(1)
                    else:
                        await schedules.regenerate_current_schedule(1)
            finally:
                release.set()
        assert (await rows(env, group))[0].status == "executed"
        env.perform.assert_awaited_once()


@pytest.mark.parametrize("group", [False, True])
async def test_late_callback_and_previous_day_never_run(env, group):
    with freeze_time("2026-04-03 22:00:00+08:00", real_asyncio=True) as frozen:
        job = await install(env, group, "23:59")
        for timestamp in ("2026-04-04 00:00:15+08:00", "2026-04-04 10:00:00+08:00"):
            frozen.move_to(timestamp)
            await invoke(job)
            env.perform.assert_not_awaited()


async def test_group_requires_real_snapshot_and_manual_run_is_independent(env):
    with freeze_time("2026-04-03 06:00:00+08:00", real_asyncio=True) as frozen:
        future = await install(env, True, "16:00")
        await invoke(future)
        await groups.execute_execution_group(1, scheduled=True)
        env.perform.assert_not_awaited()
        await groups.execute_execution_group(1, scheduled=False)
        assert env.perform.await_args.args[1] == "manual"
        assert (await rows(env, True))[0].status == "pending"
        frozen.move_to("2026-04-03 16:00:00+08:00")
        await invoke(future)
        await groups.execute_execution_group(1, scheduled=True)
        assert env.perform.await_count == 2
        async with env.db() as db:
            assert list(await db.scalars(select(ExecutionLog.trigger).order_by(ExecutionLog.id))) == ["manual", "schedule"]


@pytest.mark.parametrize("group", [False, True])
async def test_cancelled_and_restarted_plans_cannot_replay(env, group):
    with freeze_time("2026-04-03 09:00:00+08:00", real_asyncio=True) as frozen:
        job = await install(env, group, "10:00")
        frozen.move_to("2026-04-03 10:00:00+08:00")
        env.perform.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await invoke(job)
        assert (await rows(env, group))[0].status == "missed"
        model = ModuleGroupSchedule if group else ModuleSchedule
        async with env.db.begin() as db:
            await db.execute(update(model).values(status="running", executed_at=None))
        assert await schedules.mark_stale_running_schedules() == 1
        assert await schedules.mark_stale_running_schedules() == 0
        assert (await rows(env, group))[0].status == "missed"
        await invoke(job)
        env.perform.assert_awaited_once()


async def batch_and_rows(env, cycle: str):
    async with env.db() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        pool = list(await db.scalars(select(PushPool).where(PushPool.cycle_id == cycle)))
        return batch, pool


@pytest.mark.parametrize("mixed", [False, True])
async def test_group_slot_and_deadline_survive_six_minutes_and_refresh(env, mixed):
    with freeze_time("2026-04-03 08:59:00+08:00", real_asyncio=True) as frozen:
        job = await install(env, True, "09:00", unified=True)
        if mixed:
            async with env.db.begin() as db:
                db.add(Module(id=2, key="solo", name="solo", enabled=True, push_unified=True))
        cycle = "2026-04-03"
        batch = await push_pool.ensure_batch(cycle)
        assert batch is not None and batch.expected_count == 1 + int(mixed)
        original_id = next(row.id for row in (await batch_and_rows(env, cycle))[1] if row.group_id)
        frozen.tick(60)
        due = utcnow()
        started, release = asyncio.Event(), asyncio.Event()

        async def long_run(*_):
            started.set()
            await release.wait()
            return execution.ExecutionOutcome("success", "done")

        env.perform.side_effect = long_run
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(invoke(job))
            await started.wait()
            try:
                frozen.tick(360)
                assert (await rows(env, True))[0].status == "running"
                refreshed = await push_pool.ensure_batch(cycle)
                assert refreshed is not None and refreshed.expected_count == 1 + int(mixed)
                assert await push_state.get_scheduled_deadlines(cycle) == [due + timedelta(seconds=600)]
                assert await push_delivery._prepare_flush(cycle, "main", {}) is None
                _, pool = await batch_and_rows(env, cycle)
                assert len(pool) == 1 + int(mixed) and all(row.status == "pending" for row in pool)
            finally:
                release.set()
        batch, pool = await batch_and_rows(env, cycle)
        assert batch.success_count == 1
        assert [(r.id, r.status) for r in pool if r.group_id] == [(original_id, "success")]
        assert (await rows(env, True))[0].status == "executed"
        await push_pool.ensure_batch(cycle)
        assert len((await batch_and_rows(env, cycle))[1]) == 1 + int(mixed)


@pytest.mark.parametrize("initial", ["pending", "failed", "sent", "timeout", "expired", "absent"])
async def test_group_finishing_after_midnight_only_touches_the_original_batch(env, monkeypatch, initial):
    supplement = AsyncMock(return_value=True)
    monkeypatch.setattr(push_pool, "_send_group_supplement", supplement)
    old, new = "2026-04-03", "2026-04-04"
    with freeze_time("2026-04-03 23:58:00+08:00", real_asyncio=True) as frozen:
        job = await install(env, True, "23:59", unified=True)
        if initial != "absent":
            await push_pool.ensure_batch(old)
            async with env.db.begin() as db:
                await db.execute(update(PushBatch).values(status=initial))
                if initial in {"sent", "timeout", "expired"}:
                    from sqlalchemy import delete
                    await db.execute(delete(PushPool))
        frozen.tick(60)
        started, release = asyncio.Event(), asyncio.Event()

        async def cross_day(*_):
            started.set()
            await release.wait()
            return execution.ExecutionOutcome("success", "ok")

        env.perform.side_effect = cross_day
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(invoke(job))
            await started.wait()
            try:
                frozen.tick(75)
                assert await push_state.cleanup_cross_day_pending() == []
                assert await push_state.get_due_and_expire_batches() == []
                previous, _ = await batch_and_rows(env, old)
                if initial != "absent":
                    assert previous.status == initial
            finally:
                release.set()
        batch, pool = await batch_and_rows(env, old)
        assert await batch_and_rows(env, new) == (None, [])
        assert batch.status == ("pending" if initial == "absent" else initial)
        if initial in {"sent", "timeout", "expired"}:
            assert not pool
            if initial == "expired":
                supplement.assert_not_awaited()
            else:
                supplement.assert_awaited_once()
                assert supplement.await_args is not None
                assert supplement.await_args.args[:4] == (1, "group", old, "success")
        else:
            supplement.assert_not_awaited()
            assert [(r.cycle_id, r.group_id, r.status) for r in pool] == [(old, 1, "success")]
            env.early.assert_awaited_once_with(old)
        assert (await rows(env, True))[0].status == "executed"


@pytest.mark.parametrize("initial", ["pending", "failed"])
async def test_cleanup_rechecks_status_inside_the_original_cycle_lock(env, monkeypatch, initial):
    from app.services.push_lock import get_cycle_lock

    cycle = "2026-04-03"
    with freeze_time("2026-04-04 00:00:15+08:00", real_asyncio=True):
        async with env.db.begin() as db:
            db.add(PushBatch(cycle_id=cycle, status=initial, expected_count=1))
        seen = asyncio.Event()

        def observe(key):
            if key == cycle:
                seen.set()
            return get_cycle_lock(key)

        monkeypatch.setattr(push_state, "_lock", observe)
        sweep = (push_state.cleanup_cross_day_pending if initial == "pending"
                 else push_state.get_due_and_expire_batches)
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            async with get_cycle_lock(cycle):
                task = tasks.create_task(sweep())
                await seen.wait()
                async with env.db.begin() as db:
                    await db.execute(update(PushBatch).values(status="sent"))
        assert task.result() == []
        assert (await batch_and_rows(env, cycle))[0].status == "sent"


async def test_due_job_dispatched_while_edit_holds_lock_waits_for_release(env):
    with freeze_time("2026-04-03 09:00:00+08:00", real_asyncio=True):
        await install(env, True, "16:00")
        async with groups.group_operation_guard(1):
            async with env.db() as db:
                await groups.update_group(db, 1, start_time="09:00", end_time="09:00")
            job = await refresh(env, True)
            assert job.trigger.run_date == utcnow()
            task = asyncio.create_task(invoke(job))
            await asyncio.sleep(0)
            assert not task.done()
            env.perform.assert_not_awaited()
        await asyncio.wait_for(task, 3)
        env.perform.assert_awaited_once()
        assert (await rows(env, True))[0].status == "executed"


async def test_midpoint_watchdog_does_not_replay_a_crashed_plan(env):
    with freeze_time("2026-04-03 09:00:00+08:00", real_asyncio=True) as frozen:
        await install(env, False, "10:00")
        async with env.db.begin() as db:
            await db.execute(update(Module).values(start_time="09:00", end_time="13:00"))
            await db.execute(update(ModuleSchedule).values(status="running"))
        assert await schedules.mark_stale_running_schedules() == 1
        frozen.move_to("2026-04-03 10:05:00+08:00")
        await refresh(env, False)
        assert env.jobs.get_job("module:1:fallback") is None
        frozen.move_to("2026-04-03 11:00:00+08:00")
        await env.service._run_fallback(1)
        assert (await rows(env, False))[0].status == "missed"
        assert env.jobs.get_job("module:1:exec") is None


@pytest.mark.parametrize("group", [False, True])
async def test_already_dispatched_job_respects_current_recurrence(env, group):
    with freeze_time("2026-04-03 10:00:00+08:00", real_asyncio=True):
        job = await install(env, group, "10:00")
        model = ModuleGroup if group else Module
        async with env.db.begin() as db:
            await db.execute(update(model).values(repeat_cycle="weekly", repeat_sub_value="1"))
        await invoke(job)
        env.perform.assert_not_awaited()
        assert (await rows(env, group))[0].status == "pending"


async def test_dispatched_module_is_not_executed_after_joining_serial_group(env):
    with freeze_time("2026-04-03 10:00:00+08:00", real_asyncio=True):
        job = await install(env, False, "10:00")
        async with env.db.begin() as db:
            db.add(ModuleGroup(id=2, name="serial", type="execution"))
            db.add(ModuleGroupMember(group_id=2, module_id=1, position=0))
        await invoke(job)
        env.perform.assert_not_awaited()
        assert (await rows(env, False))[0].status == "pending"


async def test_group_claim_and_midnight_cleanup_share_a_business_day_lock(env, monkeypatch):
    cycle = "2026-04-03"
    with freeze_time("2026-04-03 23:59:59+08:00", real_asyncio=True) as frozen:
        job = await install(env, True, "23:59", unified=True)
        await push_pool.ensure_batch(cycle)
        lock = push_lock.get_cycle_lock(cycle)
        seen = asyncio.Event()
        acquire = lock.acquire

        async def observe():
            seen.set()
            return await acquire()

        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            async with lock:
                monkeypatch.setattr(lock, "acquire", observe)
                tasks.create_task(invoke(job))
                await seen.wait()
                frozen.tick(2)
        env.perform.assert_not_awaited()
        assert (await push_state.cleanup_cross_day_pending())[0]["kind"] == "expired"


async def test_early_result_uses_real_delivery_and_only_the_old_date(env, monkeypatch):
    from app.services import push_pool as pool

    cycle = "2026-04-03"
    send = AsyncMock(return_value={"sent": True, "channel": "mock"})
    monkeypatch.setattr(pool, "_flush_early_if_complete", env.real_early)
    monkeypatch.setattr(push_delivery, "send_message", send)
    monkeypatch.setattr(push_delivery, "_load_push_config", AsyncMock(return_value={"channel": "mock", "config": {}}))
    monkeypatch.setattr(push_delivery, "drain_outbox", AsyncMock())
    monkeypatch.setattr(push_delivery, "ring_log", Mock())
    with freeze_time("2026-04-03 23:59:00+08:00", real_asyncio=True) as frozen:
        job = await install(env, True, "23:59", unified=True)
        await push_pool.ensure_batch(cycle)

        async def cross_midnight(*_):
            frozen.tick(75)
            await push_state.cleanup_cross_day_pending()
            return execution.ExecutionOutcome("success", "ok")

        env.perform.side_effect = cross_midnight
        await invoke(job)
        await invoke(job)
        send.assert_awaited_once()
        assert send.await_args is not None and cycle in send.await_args.args[2]
        assert "group执行成功" in send.await_args.args[3]
        async with env.db() as db:
            assert (await db.scalars(select(PushBatch.status))).one() == "sent"
            assert (await db.scalars(select(PushRecord.cycle_id))).one() == cycle
            assert await db.scalar(select(PushPool.id)) is None
            summary = await groups.group_summary(db, await groups.get_group(db, 1))
            assert not summary["executed_today"]


async def test_group_arriving_during_timeout_delivery_uses_group_supplement(env, monkeypatch):
    cycle = "2026-04-03"
    config = {"channel": "mock", "config": {}, "title_template": "{module_name}", "body_template": "{details}"}
    monkeypatch.setattr(push_delivery, "load_push_config", AsyncMock(return_value=config))
    monkeypatch.setattr(push_delivery, "ring_log", Mock())
    monkeypatch.setattr(push_delivery, "_load_push_config", AsyncMock(return_value=config))
    monkeypatch.setattr(push_delivery, "drain_outbox", AsyncMock())
    monkeypatch.setattr(settings, "push_after_flush_mode", "single")
    supplement = AsyncMock(return_value={"sent": True, "channel": "mock"})
    module_supplement = AsyncMock()
    monkeypatch.setattr(push_delivery, "_supplement_after_flush", module_supplement)
    with freeze_time("2026-04-03 23:59:00+08:00", real_asyncio=True) as frozen:
        job = await install(env, True, "23:59", unified=True)
        await push_pool.ensure_batch(cycle)
        async with env.db.begin() as db:
            await db.execute(update(PushBatch).values(timeout_at=utcnow()))
        started, release, sending, sent = (asyncio.Event() for _ in range(4))

        async def work(*_):
            started.set()
            await release.wait()
            return execution.ExecutionOutcome("success", "ok")

        async def send(*_args, **_kwargs):
            if str(_kwargs.get("idempotency_key")).startswith("supplement:"):
                return await supplement(*_args, **_kwargs)
            sending.set()
            await sent.wait()
            return {"sent": True, "channel": "mock"}

        env.perform.side_effect = work
        monkeypatch.setattr(push_delivery, "send_message", send)
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            run = tasks.create_task(invoke(job))
            await started.wait()
            tasks.create_task(push_delivery.flush_batch(cycle, mode="timeout"))
            await sending.wait()
            try:
                release.set()
                await run
                frozen.tick(75)
                assert await push_state.cleanup_cross_day_pending() == []
            finally:
                sent.set()
        supplement.assert_awaited_once()
        assert supplement.await_args is not None and "本次组级结果" in supplement.await_args.args[3]
        module_supplement.assert_not_awaited()
        async with env.db() as db:
            assert (await db.scalars(select(PushBatch.status))).one() == "timeout"
            assert list(await db.execute(select(PushRecord.kind, PushRecord.cycle_id).order_by(PushRecord.id))) == [
                ("unified", cycle), ("group_independent", cycle),
            ]
            assert await db.scalar(select(PushPool.id)) is None


@pytest.mark.parametrize("cycle,sub,next_day", [
    ("daily", "", "2026-04-04"), ("weekly", "1", "2026-04-06"),
    ("monthly_15", "", "2026-04-15"), ("monthly", "2", "2026-05-02"),
    ("yearly", "2-29", "2028-02-29"),
])
async def test_early_group_window_before_planner_runs_once(env, cycle, sub, next_day):
    with freeze_time("2026-04-03 22:00:00+08:00", real_asyncio=True) as clock:
        async with env.db.begin() as db:
            db.add(Module(id=1, key="m", name="m", enabled=True))
            db.add(ModuleGroup(id=1, name="early", type="execution", repeat_cycle=cycle,
                               repeat_sub_value=sub, start_time="00:01", end_time="00:04"))
            db.add(ModuleGroupMember(group_id=1, module_id=1, position=0))
        job = await refresh(env, True)
        assert job is not None
        due = job.trigger.run_date.astimezone(settings.timezone_info)
        assert due.date().isoformat() == next_day
        assert 60 <= due.hour * 3600 + due.minute * 60 + due.second <= 240
        clock.move_to(due.replace(hour=0, minute=0, second=0))
        await env.service._retry_groups()
        assert env.jobs.get_job("group:1:exec").trigger.run_date == due
        clock.move_to(due)
        await asyncio.gather(invoke(job), invoke(job))
        env.perform.assert_awaited_once()
        assert (await rows(env, True))[0].status == "executed"


@pytest.mark.parametrize("second,expected", [(59, None), (56, None), (55, 60), (40, 45), (1, 30)])
async def test_fallback_cannot_leave_window(env, monkeypatch, second, expected):
    monkeypatch.setattr(settings, "schedule_min_lead_seconds", 5)
    start = datetime.fromisoformat("2026-04-03T08:00:00+08:00")
    with freeze_time(start + timedelta(seconds=second), real_asyncio=True):
        async with env.db.begin() as db:
            db.add(Module(id=1, key="m", name="m", enabled=True, start_time="08:00", end_time="08:01"))
        await env.service._run_fallback(1)
        job = env.jobs.get_job("module:1:exec")
        if expected is None:
            assert job is None and not await rows(env, False)
        else:
            assert job.trigger.run_date == start + timedelta(seconds=expected)
            assert len(await rows(env, False)) == 1
            assert (await schedules.apply_fallback(1))[1] is False
