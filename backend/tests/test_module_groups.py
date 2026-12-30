"""Module group CRUD and strict execution-group ordering."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.database import SessionLocal, init_db
from app.models import ExecutionLog, Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule
from app.services import execution, module_groups as groups
from app.services.schedules import ScheduleIdentity


def _module(name: str, *, unified: bool = False) -> Module:
    key = f"group-{uuid.uuid4().hex[:10]}"
    return Module(
        key=key,
        name=name,
        description="",
        author="",
        version="1.0.0",
        enabled=True,
        push_unified=unified,
        push_independent=False,
        push_enabled=unified,
        execution_timeout_seconds=300,
    )


async def _add(*modules: Module) -> list[int]:
    async with SessionLocal() as db:
        for module in modules:
            db.add(module)
        await db.commit()
        for module in modules:
            await db.refresh(module)
        return [module.id for module in modules]


async def _add_pending_schedule(group_id: int, *, due: bool = False) -> ScheduleIdentity:
    from datetime import date, datetime, timedelta, timezone

    from app.services.push_plan import cycle_id_for

    day = date.fromisoformat(cycle_id_for())
    async with SessionLocal() as db:
        row = ModuleGroupSchedule(
            group_id=group_id,
            period_start=day,
            scheduled_at=datetime.now(timezone.utc) + timedelta(minutes=0 if due else 30),
            status="pending",
        )
        db.add(row)
        await db.commit()
        return ScheduleIdentity.of(row)


@pytest.fixture(autouse=True)
async def _cleanup_groups_after_test():
    yield
    from sqlalchemy import delete

    from app.models import Module, PushBatch, PushPool

    async with SessionLocal() as db:
        await db.execute(delete(PushPool))
        await db.execute(delete(PushBatch))
        await db.execute(delete(ModuleGroupSchedule))
        await db.execute(delete(ModuleGroupMember))
        await db.execute(delete(ModuleGroup))
        group_modules = select(Module.id).where(Module.key.like("group-%"))
        await db.execute(delete(ExecutionLog).where(ExecutionLog.module_id.in_(group_modules)))
        await db.execute(delete(Module).where(Module.key.like("group-%")))
        await db.commit()


@pytest.mark.asyncio
async def test_normal_group_crud_icon_counts_and_remove_only_member() -> None:
    await init_db()
    first, second = _module("Group A"), _module("Group B")
    first_id, second_id = await _add(first, second)
    async with SessionLocal() as db:
        group = await groups.create_group(db, name="常用分组", type="normal")
    group_id = group.id
    async with SessionLocal() as db:
        await groups.add_module(db, group_id, first_id)
        await groups.add_module(db, group_id, second_id)
        await groups.update_group(
            db, group_id, name="重命名分组", icon_module_id=first_id
        )
    async with SessionLocal() as db:
        a = await db.get(Module, first_id)
        b = await db.get(Module, second_id)
        assert a is not None and b is not None
        a.last_status = "success"
        b.last_status = "failed"
        await db.commit()
    async with SessionLocal() as db:
        group = await groups.get_group(db, group_id)
        summary = await groups.group_summary(db, group)
        assert summary["module_count"] == 2
        assert summary["success_count"] == 1
        assert summary["failed_count"] == 1
        assert summary["icon_module"]["id"] == first_id
        await groups.reorder_modules(db, group_id, [second_id, first_id])
        group = await groups.get_group(db, group_id)
        ordered = [m.module_id for m in group.members]
        assert ordered == [second_id, first_id]
        await groups.remove_module(db, group_id, first_id)
    async with SessionLocal() as db:
        assert await db.get(Module, first_id) is not None
        group = await groups.get_group(db, group_id)
        assert [m.module_id for m in group.members] == [second_id]
        assert group.icon_module_id is None
        await groups.delete_group(db, group_id)


@pytest.mark.asyncio
async def test_execution_group_stops_after_first_failure(monkeypatch) -> None:
    await init_db()
    a, b, c = _module("Exec A"), _module("Exec B"), _module("Exec C")
    a_id, b_id, c_id = await _add(a, b, c)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name="顺序执行组", type="execution", execute_time="08:30"
        )
        group_id = group.id
        for module_id in (a_id, b_id, c_id):
            await groups.add_module(db, group_id, module_id)
    order: list[int] = []

    async def fake_run(module_id: int, **kwargs) -> execution.CommittedExecution:
        order.append(module_id)
        status = "failed" if module_id == b_id else "success"
        async with SessionLocal() as db:
            log = ExecutionLog(
                module_id=module_id,
                module_key=f"fake-{module_id}",
                module_name="fake",
                trigger="schedule",
                status=status,
                message="ok" if status == "success" else "boom",
            )
            db.add(log)
            await db.commit()
            await db.refresh(log)
            return execution.CommittedExecution(log.id, log.status)

    monkeypatch.setattr(execution, "run_scheduled_result", fake_run)
    plan = await _add_pending_schedule(group_id, due=True)
    result = await groups.execute_execution_group(group_id, plan=plan)
    assert order == [a_id, b_id]
    assert result == {"success": 1, "failed": 2}
    async with SessionLocal() as db:
        group = await groups.get_group(db, group_id)
        assert group.last_success_count == 1
        assert group.last_failed_count == 2
        assert group.last_run_at is not None


@pytest.mark.asyncio
async def test_module_can_only_belong_to_one_execution_group() -> None:
    await init_db()
    module = _module("Shared")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        first = await groups.create_group(db, name=f"E1-{uuid.uuid4().hex[:6]}", type="execution")
        second = await groups.create_group(db, name=f"E2-{uuid.uuid4().hex[:6]}", type="execution")
        await groups.add_module(db, first.id, module_id)
        with pytest.raises(ValueError, match="其他执行分组"):
            await groups.add_module(db, second.id, module_id)


@pytest.mark.asyncio
async def test_execution_group_scheduler_skips_module_own_jobs() -> None:
    from app.services.scheduler import scheduler_service

    await init_db()
    module = _module("Scheduled Skip")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"E-{uuid.uuid4().hex[:6]}",
            type="execution",
            start_time="00:00",
            end_time="23:59",
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    scheduler_service.start()
    try:
        assert await scheduler_service.refresh_group(group_id) is True
        scheduler = scheduler_service.scheduler
        assert scheduler is not None
        assert scheduler.get_job(f"group:{group_id}:exec") is not None
        await scheduler_service.refresh_module(module_id)
        assert scheduler.get_job(f"module:{module_id}:exec") is None
        assert scheduler.get_job(f"module:{module_id}:plan") is None
    finally:
        scheduler_service.unschedule_group(group_id)
        scheduler_service.unschedule_module(module_id)
        scheduler_service.shutdown()


@pytest.mark.asyncio
async def test_group_independent_push_uses_group_result_and_full_rate(monkeypatch) -> None:
    from app.services import push as push_service

    await init_db()
    a, b, c = _module("Push A"), _module("Push B"), _module("Push C")
    a_id, b_id, c_id = await _add(a, b, c)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name="日报执行组",
            type="execution",
            start_time="08:00",
            end_time="08:00",
            push_independent=True,
        )
        group_id = group.id
        for module_id in (a_id, b_id, c_id):
            await groups.add_module(db, group_id, module_id)

    async def fake_run(module_id: int, **kwargs) -> execution.CommittedExecution:
        status = "failed" if module_id == b_id else "success"
        async with SessionLocal() as db:
            log = ExecutionLog(
                module_id=module_id,
                module_key=f"push-fake-{module_id}",
                module_name="fake",
                trigger="schedule",
                status=status,
                message="ok" if status == "success" else "boom",
            )
            db.add(log)
            await db.commit()
            await db.refresh(log)
            return execution.CommittedExecution(log.id, log.status)

    captured: dict[str, object] = {}

    async def fake_send(group_id: int, **kwargs):
        captured.update(kwargs, group_id=group_id)
        return {"sent": True}

    monkeypatch.setattr(execution, "run_scheduled_result", fake_run)
    monkeypatch.setattr(push_service, "send_independent_group", fake_send)
    plan = await _add_pending_schedule(group_id, due=True)
    result = await groups.execute_execution_group(group_id, plan=plan)
    assert result == {"success": 1, "failed": 2}
    assert captured["message"] == "日报执行组执行失败，成功率33%"
    assert "失败 2/3" in str(captured["details"])


@pytest.mark.asyncio
async def test_group_unified_batch_uses_one_group_row(monkeypatch) -> None:
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for
    from app.services import push_pool as pool_service

    await init_db()
    a, b = _module("Unified A"), _module("Unified B")
    a_id, b_id = await _add(a, b)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"统一组-{uuid.uuid4().hex[:6]}",
            type="execution",
            start_time="08:00",
            end_time="09:00",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, a_id)
        await groups.add_module(db, group_id, b_id)
    await _add_pending_schedule(group_id)
    async with SessionLocal() as db:
        batch = await ensure_batch(cycle_id_for())
        assert batch is not None
        row = await db.scalar(
            select(ModuleGroupMember).where(ModuleGroupMember.group_id == group_id)
        )
        assert row is not None
    from app.models import PushPool

    async with SessionLocal() as db:
        pool = await db.scalar(
            select(PushPool).where(
                PushPool.cycle_id == cycle_id_for(),
                PushPool.group_id == group_id,
            )
        )
        assert pool is not None
        assert pool.module_name.startswith("统一组-")
        assert pool.module_key == f"group:{group_id}"
    async def no_flush(_cycle_id: str) -> None:
        return None

    monkeypatch.setattr(pool_service, "_flush_early_if_complete", no_flush)
    from app.services.push_pool import record_group_unified_result

    await record_group_unified_result(
        group_id,
        status="success",
        message="统一组执行成功",
        details="ok",
    )
    async with SessionLocal() as db:
        pool = await db.scalar(
            select(PushPool).where(
                PushPool.cycle_id == cycle_id_for(),
                PushPool.group_id == group_id,
            )
        )
        assert pool is not None and pool.status == "success"


@pytest.mark.asyncio
async def test_group_schedule_is_persisted_and_manual_run_does_not_skip() -> None:
    from app.services.scheduler import scheduler_service

    await init_db()
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"Persist-{uuid.uuid4().hex[:6]}",
            type="execution",
            start_time="00:00",
            end_time="23:59",
        )
        group_id = group.id
    scheduler_service.start()
    try:
        assert scheduler_service.scheduler is not None
        assert await scheduler_service.refresh_group(group_id) is True
        job = scheduler_service.scheduler.get_job(f"group:{group_id}:exec")
        assert job is not None
        first_run = job.trigger.run_date
        assert await scheduler_service.refresh_group(group_id) is True
        job = scheduler_service.scheduler.get_job(f"group:{group_id}:exec")
        assert job is not None and job.trigger.run_date == first_run
        await groups.execute_execution_group(group_id, notify=False, scheduled=False)
        async with SessionLocal() as db:
            group = await groups.get_group(db, group_id)
            assert group.last_scheduled_run_at is None
            schedule = await db.scalar(
                select(ModuleGroupSchedule).where(
                    ModuleGroupSchedule.group_id == group_id
                )
            )
            assert schedule is not None and schedule.status == "pending"
        assert scheduler_service.scheduler.get_job(
            f"group:{group_id}:exec"
        ) is not None
    finally:
        scheduler_service.unschedule_group(group_id)
        scheduler_service.shutdown()


@pytest.mark.asyncio
async def test_removed_group_member_placeholder_does_not_break_batch() -> None:
    from app.models import PushPool
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    a, b = _module("Collision A", unified=True), _module("Collision B")
    a_id, b_id = await _add(a, b)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Collision-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, a_id)
        await groups.add_module(db, group_id, b_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    await ensure_batch(cycle)
    async with SessionLocal() as db:
        row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert row is not None and row.module_id == a_id
    async with SessionLocal() as db:
        await groups.remove_module(db, group_id, a_id)
    await ensure_batch(cycle)
    async with SessionLocal() as db:
        group_row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        module_row = await db.scalar(
            select(PushPool).where(
                PushPool.cycle_id == cycle,
                PushPool.module_id == a_id,
                PushPool.group_id.is_(None),
            )
        )
        assert group_row is not None and group_row.module_id == b_id
        assert module_row is not None


@pytest.mark.asyncio
async def test_delete_group_cleans_unified_pool_rows() -> None:
    from app.models import PushBatch, PushPool
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Delete Group Pool")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"DeletePool-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    await ensure_batch(cycle)
    async with SessionLocal() as db:
        before = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert before is not None
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None
        before_expected = batch.expected_count
    async with SessionLocal() as db:
        await groups.delete_group(db, group_id)
    async with SessionLocal() as db:
        assert await db.scalar(select(PushPool).where(PushPool.group_id == group_id)) is None
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None
        assert batch.expected_count == before_expected - 1


@pytest.mark.asyncio
async def test_group_execution_lock_rejects_concurrent_manual_run() -> None:
    await init_db()
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Lock-{uuid.uuid4().hex[:6]}", type="execution"
        )
        group_id = group.id
    lock = groups._group_lock(group_id)
    await lock.acquire()
    try:
        with pytest.raises(groups.GroupExecutionBusyError):
            await groups.execute_execution_group(group_id, notify=False, scheduled=False)
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_group_description_module_ids_and_regenerate_schedule() -> None:
    await init_db()
    module = _module("Describe")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"Describe-{uuid.uuid4().hex[:6]}",
            description="初始简介",
            type="execution",
            start_time="00:00",
            end_time="23:59",
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
        summary = await groups.group_summary(db, group)
        assert summary["description"] == "初始简介"
        assert summary["module_ids"] == [module_id]
        from app.services.module_query_service import execution_group_info

        assert (await execution_group_info(db)).get(module_id) == (
            group_id,
            group.name,
        )
        await groups.update_group(db, group_id, description="自定义简介")
        summary = await groups.group_summary(db, group)
        assert summary["description"] == "自定义简介"
        schedule = await groups.regenerate_group_schedule(group_id)
        assert schedule.status == "pending"
        assert schedule.scheduled_at is not None
        summary = await groups.group_summary(db, group)
        assert summary["next_scheduled_at"] is not None


@pytest.mark.asyncio
async def test_update_group_same_schedule_preserves_pending_time() -> None:
    await init_db()
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"Same-{uuid.uuid4().hex[:6]}",
            type="execution",
            start_time="00:00",
            end_time="23:59",
        )
        group_id = group.id
    schedule = await groups.regenerate_group_schedule(group_id)
    original = schedule.scheduled_at
    async with SessionLocal() as db:
        await groups.update_group(
            db,
            group_id,
            description="仅修改简介",
            start_time="00:00",
            end_time="23:59",
            repeat_cycle="daily",
            repeat_sub_value="",
        )
    async with SessionLocal() as db:
        row = await db.scalar(
            select(ModuleGroupSchedule).where(
                ModuleGroupSchedule.group_id == group_id,
                ModuleGroupSchedule.status == "pending",
            )
        )
        assert row is not None and row.scheduled_at == original


@pytest.mark.asyncio
async def test_delete_and_regenerate_reject_while_group_lock_held() -> None:
    await init_db()
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"Busy-{uuid.uuid4().hex[:6]}",
            type="execution",
            start_time="00:00",
            end_time="23:59",
        )
        group_id = group.id
    lock = groups._group_lock(group_id)
    await lock.acquire()
    try:
        with pytest.raises(groups.GroupExecutionBusyError):
            async with SessionLocal() as db:
                await groups.delete_group(db, group_id)
        with pytest.raises(groups.ScheduleError):
            await groups.regenerate_group_schedule(group_id)
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_scheduled_run_marks_only_captured_schedule(monkeypatch) -> None:
    from datetime import date, datetime, timezone

    await init_db()
    module = _module("Capture Schedule")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Capture-{uuid.uuid4().hex[:6]}", type="execution"
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
        original = ModuleGroupSchedule(
            group_id=group_id,
            period_start=date(2099, 1, 1),
            scheduled_at=datetime(2099, 1, 1, 8, tzinfo=timezone.utc),
            status="pending",
        )
        db.add(original)
        await db.commit()

    async def fake_run(module_id: int, **kwargs) -> execution.CommittedExecution:
        async with SessionLocal() as db:
            db.add(
                ModuleGroupSchedule(
                    group_id=group_id,
                    period_start=date(2099, 1, 2),
                    scheduled_at=datetime(2099, 1, 2, 8, tzinfo=timezone.utc),
                    status="pending",
                )
            )
            log = ExecutionLog(
                module_id=module_id,
                module_key=f"capture-{module_id}",
                module_name="fake",
                trigger="schedule",
                status="success",
            )
            db.add(log)
            await db.commit()
            await db.refresh(log)
            return execution.CommittedExecution(log.id, log.status)

    monkeypatch.setattr(execution, "run_scheduled_result", fake_run)
    from freezegun import freeze_time

    with freeze_time(original.scheduled_at, real_asyncio=True):
        await groups.execute_execution_group(group_id, scheduled=True, plan=ScheduleIdentity.of(original))
    async with SessionLocal() as db:
        rows = list(
            (
                await db.execute(
                    select(ModuleGroupSchedule)
                    .where(ModuleGroupSchedule.group_id == group_id)
                    .order_by(ModuleGroupSchedule.period_start)
                )
            ).scalars()
        )
        assert [row.status for row in rows] == ["executed", "pending"]


@pytest.mark.asyncio
async def test_refresh_group_skips_while_execution_is_active() -> None:
    from app.services.scheduler import scheduler_service

    await init_db()
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Executing-{uuid.uuid4().hex[:6]}", type="execution"
        )
        group_id = group.id
    scheduler_service.start()
    try:
        groups._executing_groups.add(group_id)
        assert await scheduler_service.refresh_group(group_id) is False
        assert scheduler_service.scheduler is not None
        assert scheduler_service.scheduler.get_job(f"group:{group_id}:exec") is None
    finally:
        groups._executing_groups.discard(group_id)
        scheduler_service.shutdown()


@pytest.mark.asyncio
async def test_group_deadline_sums_sequential_module_timeouts() -> None:
    from datetime import date, datetime, time, timedelta, timezone

    from app.config import settings
    from app.scheduling import parse_hhmm
    from app.services.push_state import _group_deadlines

    await init_db()
    first, second = _module("Deadline A"), _module("Deadline B")
    first.execution_timeout_seconds = 300
    second.execution_timeout_seconds = 600
    first_id, second_id = await _add(first, second)
    day = date(2099, 1, 1)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"Deadline-{uuid.uuid4().hex[:6]}",
            type="execution",
            start_time="08:00",
            end_time="08:00",
            repeat_cycle="daily",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, first_id)
        await groups.add_module(db, group_id, second_id)
        base = datetime(2099, 1, 1, 8, tzinfo=settings.timezone_info)
        db.add(
            ModuleGroupSchedule(
                group_id=group_id,
                period_start=day,
                scheduled_at=base,
                status="pending",
            )
        )
        await db.commit()
        _, deadlines = await _group_deadlines(
            db, day.isoformat(), day, parse_hhmm, time, timedelta
        )
        assert base.astimezone(timezone.utc) + timedelta(seconds=900) in deadlines


@pytest.mark.asyncio
async def test_late_group_result_uses_supplement_path(monkeypatch) -> None:
    from app.models import PushBatch
    from app.services import push_pool
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Late Group")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Late-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    await push_pool.ensure_batch(cycle)
    async with SessionLocal() as db:
        batch = await db.scalar(
            select(PushBatch).where(PushBatch.cycle_id == cycle)
        )
        assert batch is not None
        batch.status = "sent"
        await db.commit()
    captured: list[tuple] = []

    async def fake_supplement(*args):
        captured.append(args)
        return True

    monkeypatch.setattr(push_pool, "_send_group_supplement", fake_supplement)
    await push_pool.record_group_unified_result(
        group_id,
        status="failed",
        message="迟到组结果",
        details="details",
    )
    assert captured and captured[0][3] == "failed"
    assert captured[0][4] == "迟到组结果"


@pytest.mark.asyncio
async def test_membership_change_resets_old_execution_stats() -> None:
    await init_db()
    a, b = _module("Stat A"), _module("Stat B")
    a_id, b_id = await _add(a, b)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Stats-{uuid.uuid4().hex[:6]}", type="execution"
        )
        group_id = group.id
        await groups.add_module(db, group_id, a_id)
        group = await groups.get_group(db, group_id)
        group.last_success_count = 1
        group.last_failed_count = 0
        group.last_run_at = group.created_at
        await db.commit()
    async with SessionLocal() as db:
        await groups.add_module(db, group_id, b_id)
        group = await groups.get_group(db, group_id)
        assert group.last_success_count == 0
        assert group.last_failed_count == 0
        assert group.last_run_at is None
    async with SessionLocal() as db:
        group = await groups.get_group(db, group_id)
        group.last_success_count = 1
        await db.commit()
    async with SessionLocal() as db:
        await groups.remove_module(db, group_id, b_id)
        group = await groups.get_group(db, group_id)
        assert group.last_success_count == 0


@pytest.mark.asyncio
async def test_disable_group_unified_push_cleans_current_pool(monkeypatch) -> None:
    from app.models import PushBatch, PushPool
    from app.services import push_pool
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Toggle Push")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Toggle-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    await push_pool.ensure_batch(cycle)
    async with SessionLocal() as db:
        row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert row is not None
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None
        before = batch.expected_count
    async with SessionLocal() as db:
        await groups.update_group(db, group_id, push_unified=False)
    async def no_plan() -> None:
        return None

    monkeypatch.setattr(push_pool, "refresh_unified_plan", no_plan)
    await push_pool.reconcile_group_after_update(group_id)
    async with SessionLocal() as db:
        assert await db.scalar(select(PushPool).where(PushPool.group_id == group_id)) is None
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        if batch is not None:
            assert batch.expected_count == before - 1


@pytest.mark.asyncio
async def test_group_past_window_without_pending_schedule_not_in_batch() -> None:
    from freezegun import freeze_time
    from app.models import PushPool
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("No Schedule")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"NoPlan-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    with freeze_time("2099-12-22 15:00:00+08:00", real_asyncio=True):
        await ensure_batch(cycle_id_for())
        async with SessionLocal() as db:
            assert await db.scalar(
                select(PushPool).where(PushPool.group_id == group_id)
            ) is None


@pytest.mark.asyncio
async def test_scheduled_group_unified_push_keeps_claim_until_recorded(monkeypatch) -> None:
    from app.models import PushPool
    from app.services import push_pool
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Unified Scheduled")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"UniSched-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    plan = await _add_pending_schedule(group_id, due=True)
    cycle = cycle_id_for()
    await push_pool.ensure_batch(cycle)

    async def fake_run(module_id: int, **kwargs) -> execution.CommittedExecution:
        async with SessionLocal() as db:
            log = ExecutionLog(
                module_id=module_id,
                module_key=f"unisched-{module_id}",
                module_name="fake",
                trigger="schedule",
                status="success",
            )
            db.add(log)
            await db.commit()
            await db.refresh(log)
            return execution.CommittedExecution(log.id, log.status)

    async def no_flush(_cycle_id: str) -> None:
        return None

    monkeypatch.setattr(execution, "run_scheduled_result", fake_run)
    monkeypatch.setattr(push_pool, "_flush_early_if_complete", no_flush)
    await groups.execute_execution_group(group_id, scheduled=True, notify=True, plan=plan)
    async with SessionLocal() as db:
        row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert row is not None and row.status == "success"
        schedule = await db.scalar(
            select(ModuleGroupSchedule).where(
                ModuleGroupSchedule.group_id == group_id
            )
        )
        assert schedule is not None and schedule.status == "executed"


@pytest.mark.asyncio
async def test_stale_pending_group_schedule_not_in_batch() -> None:
    from datetime import date, datetime, timedelta, timezone

    from app.models import PushPool
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Stale Schedule")
    (module_id,) = await _add(module)
    cycle = cycle_id_for()
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Stale-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
        db.add(
            ModuleGroupSchedule(
                group_id=group_id,
                period_start=date.fromisoformat(cycle),
                scheduled_at=datetime.now(timezone.utc) - timedelta(hours=2),
                status="pending",
            )
        )
        await db.commit()
    await ensure_batch(cycle)
    async with SessionLocal() as db:
        assert await db.scalar(
            select(PushPool).where(PushPool.group_id == group_id)
        ) is None


@pytest.mark.asyncio
async def test_all_disabled_group_still_has_unified_expected_row() -> None:
    from app.models import PushPool
    from app.services import push_pool
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Disabled Group")
    module.enabled = False
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"AllDisabled-{uuid.uuid4().hex[:6]}", type="execution",
            push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    await push_pool.ensure_batch(cycle)
    async with SessionLocal() as db:
        row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert row is not None
    await push_pool.record_group_unified_result(
        group_id,
        status="failed",
        message="Disabled Group执行失败，成功率0%",
        details="failed",
    )
    async with SessionLocal() as db:
        row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert row is not None and row.status == "failed"


@pytest.mark.asyncio
async def test_empty_group_scheduled_run_is_skipped() -> None:
    from app.models import PushPool
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"Empty-{uuid.uuid4().hex[:6]}",
            type="execution",
            push_unified=True,
        )
        group_id = group.id
    plan = await _add_pending_schedule(group_id, due=True)
    async with SessionLocal() as db:
        original = await db.scalar(
            select(ModuleGroupSchedule).where(
                ModuleGroupSchedule.group_id == group_id,
                ModuleGroupSchedule.status == "pending",
            )
        )
        assert original is not None
        schedule_id = original.id

    result = await groups.execute_execution_group(
        group_id, scheduled=True, notify=True, plan=plan
    )
    assert result == {"success": 0, "failed": 0}

    async with SessionLocal() as db:
        group = await groups.get_group(db, group_id)
        assert group.last_run_at is None
        assert group.last_scheduled_run_at is None
        schedule = await db.get(ModuleGroupSchedule, schedule_id)
        assert schedule is not None and schedule.status == "missed"
        assert await db.scalar(
            select(ModuleGroupSchedule.id).where(
                ModuleGroupSchedule.group_id == group_id,
                ModuleGroupSchedule.status == "executed",
            )
        ) is None
        assert await db.scalar(
            select(PushPool).where(PushPool.group_id == group_id)
        ) is None
    assert await ensure_batch(cycle_id_for()) is None


@pytest.mark.asyncio
async def test_delete_unified_module_reconciles_expected_count() -> None:
    from app.models import PushBatch, PushPool
    from app.routers.modules import delete_module
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    kept, removed = _module("Kept Unified", unified=True), _module("Removed Unified", unified=True)
    kept_id, removed_id = await _add(kept, removed)
    cycle = cycle_id_for()
    batch = await ensure_batch(cycle)
    assert batch is not None and batch.expected_count == 2
    async with SessionLocal() as db:
        await delete_module(str(removed_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None and batch.expected_count == 1
        assert await db.scalar(
            select(PushPool.id).where(PushPool.cycle_id == cycle)
        ) is not None
        assert await db.scalar(
            select(PushPool.id).where(PushPool.module_id == removed_id)
        ) is None
        assert await db.get(Module, kept_id) is not None


@pytest.mark.asyncio
async def test_delete_group_placeholder_rehomes_group_pool_row() -> None:
    from app.models import PushBatch, PushPool
    from app.routers.modules import delete_module
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    first, second = _module("Placeholder First"), _module("Placeholder Second")
    first_id, second_id = await _add(first, second)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"Placeholder-{uuid.uuid4().hex[:6]}",
            type="execution", push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, first_id)
        await groups.add_module(db, group_id, second_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    batch = await ensure_batch(cycle)
    assert batch is not None
    before = batch.expected_count
    async with SessionLocal() as db:
        await delete_module(str(first_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None and batch.expected_count == before
        row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert row is not None and row.module_id == second_id
        assert await db.scalar(
            select(ModuleGroupMember.id).where(
                ModuleGroupMember.group_id == group_id,
                ModuleGroupMember.module_id == first_id,
            )
        ) is None


@pytest.mark.asyncio
async def test_delete_last_group_module_cancels_empty_pending_batch() -> None:
    from app.models import PushBatch, PushPool
    from app.routers.modules import delete_module
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Only Group Member")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"LastMember-{uuid.uuid4().hex[:6]}",
            type="execution", push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    batch = await ensure_batch(cycle)
    assert batch is not None and batch.expected_count == 1
    async with SessionLocal() as db:
        await delete_module(str(module_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        assert await db.scalar(
            select(PushBatch).where(PushBatch.cycle_id == cycle)
        ) is None
        assert await db.scalar(
            select(PushPool).where(PushPool.cycle_id == cycle)
        ) is None


@pytest.mark.asyncio
async def test_delete_unified_module_resyncs_failed_batch() -> None:
    from app.models import PushBatch, PushPool
    from app.routers.modules import delete_module
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    kept, removed = _module("Failed Kept", unified=True), _module("Failed Removed", unified=True)
    kept_id, removed_id = await _add(kept, removed)
    cycle = cycle_id_for()
    await ensure_batch(cycle)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None
        batch.status = "failed"
        await db.commit()
    async with SessionLocal() as db:
        await delete_module(str(removed_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None
        assert batch.status == "failed"
        assert batch.expected_count == 1
        assert await db.scalar(
            select(PushPool).where(PushPool.cycle_id == cycle)
        ) is not None
        assert await db.scalar(
            select(PushPool).where(PushPool.module_id == removed_id)
        ) is None


@pytest.mark.asyncio
async def test_delete_last_unified_module_terminalizes_failed_batch() -> None:
    from app.models import PushBatch, PushPool
    from app.routers.modules import delete_module
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    module = _module("Failed Only", unified=True)
    (module_id,) = await _add(module)
    cycle = cycle_id_for()
    await ensure_batch(cycle)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None
        batch.status = "failed"
        await db.commit()
    async with SessionLocal() as db:
        await delete_module(str(module_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None
        assert batch.status == "noop"
        assert batch.expected_count == 0
        assert await db.scalar(
            select(PushPool).where(PushPool.cycle_id == cycle)
        ) is None


@pytest.mark.asyncio
async def test_delete_executed_group_placeholder_preserves_result_row() -> None:
    from app.models import PushBatch, PushPool
    from app.routers.modules import delete_module
    from app.services import push_pool
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    first, second = _module("Executed First"), _module("Executed Second")
    other = _module("Executed Other", unified=True)
    first_id, second_id, other_id = await _add(first, second, other)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"ExecutedPreserve-{uuid.uuid4().hex[:6]}",
            type="execution", push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, first_id)
        await groups.add_module(db, group_id, second_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    batch = await ensure_batch(cycle)
    assert batch is not None and batch.expected_count == 2
    await push_pool.record_group_unified_result(
        group_id,
        status="success",
        message="Executed Group执行成功",
        details="ok",
    )
    async with SessionLocal() as db:
        schedule = await db.scalar(
            select(ModuleGroupSchedule).where(
                ModuleGroupSchedule.group_id == group_id,
                ModuleGroupSchedule.status == "pending",
            )
        )
        assert schedule is not None
        schedule.status = "executed"
        await db.commit()
    async with SessionLocal() as db:
        await delete_module(str(first_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None and batch.expected_count == 2
        row = await db.scalar(select(PushPool).where(PushPool.group_id == group_id))
        assert row is not None
        assert row.status == "success"
        assert row.module_id == second_id
        assert await db.scalar(
            select(PushPool.id).where(
                PushPool.cycle_id == cycle,
                PushPool.module_id == other_id,
            )
        ) is not None


@pytest.mark.asyncio
async def test_delete_last_executed_group_member_records_dropped_result() -> None:
    from app.models import PushBatch, PushOutbox, PushPool
    from app.routers.modules import delete_module
    from app.services import push_pool
    from app.services.push_pool import ensure_batch
    from app.services.push_plan import cycle_id_for

    await init_db()
    only = _module("Executed Last")
    other = _module("Executed Last Other", unified=True)
    only_id, other_id = await _add(only, other)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"ExecutedLast-{uuid.uuid4().hex[:6]}",
            type="execution", push_unified=True,
        )
        group_id = group.id
        await groups.add_module(db, group_id, only_id)
    await _add_pending_schedule(group_id)
    cycle = cycle_id_for()
    batch = await ensure_batch(cycle)
    assert batch is not None and batch.expected_count == 2
    await push_pool.record_group_unified_result(
        group_id,
        status="success",
        message="Executed Last执行成功",
        details="ok",
    )
    async with SessionLocal() as db:
        schedule = await db.scalar(
            select(ModuleGroupSchedule).where(
                ModuleGroupSchedule.group_id == group_id,
                ModuleGroupSchedule.status == "pending",
            )
        )
        assert schedule is not None
        schedule.status = "executed"
        await db.commit()
    async with SessionLocal() as db:
        await delete_module(str(only_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle))
        assert batch is not None and batch.expected_count == 1
        assert await db.scalar(
            select(PushPool).where(PushPool.group_id == group_id)
        ) is None
        outbox = await db.scalar(
            select(PushOutbox).where(PushOutbox.kind == "group_result_removed")
        )
        assert outbox is not None and cycle in outbox.message


@pytest.mark.asyncio
async def test_delete_module_rejected_while_group_is_running() -> None:
    from fastapi import HTTPException
    from app.routers.modules import delete_module

    await init_db()
    module = _module("Locked Group Delete")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"LockedDelete-{uuid.uuid4().hex[:6]}",
            type="execution",
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
    lock = groups._group_lock(group_id)
    await lock.acquire()
    try:
        async with SessionLocal() as db:
            with pytest.raises(HTTPException) as exc:
                await delete_module(
                    str(module_id), delete_files=False, db=db
                )
            assert exc.value.status_code == 409
    finally:
        lock.release()
    async with SessionLocal() as db:
        assert await db.get(Module, module_id) is not None


@pytest.mark.asyncio
async def test_delete_group_module_resets_execution_stats() -> None:
    from datetime import datetime, timezone
    from app.routers.modules import delete_module

    await init_db()
    module = _module("Stats Group Delete")
    (module_id,) = await _add(module)
    now = datetime.now(timezone.utc)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db, name=f"StatsDelete-{uuid.uuid4().hex[:6]}",
            type="execution",
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
        group = await groups.get_group(db, group_id)
        group.last_run_at = now
        group.last_scheduled_run_at = now
        group.last_success_count = 1
        group.last_failed_count = 0
        group.icon_module_id = module_id
        await db.commit()
    async with SessionLocal() as db:
        await delete_module(str(module_id), delete_files=False, db=db)
    async with SessionLocal() as db:
        group = await groups.get_group(db, group_id)
        assert group.last_run_at is None
        assert group.last_scheduled_run_at is None
        assert group.last_success_count == 0
        assert group.last_failed_count == 0
        assert group.icon_module_id is None


@pytest.mark.asyncio
async def test_group_next_schedule_waits_for_daily_005_plan(monkeypatch) -> None:
    from freezegun import freeze_time

    from app.config import settings
    from app.services.scheduler import scheduler_service

    await init_db()
    with freeze_time("2099-12-20 10:00:01+08:00", real_asyncio=True) as frozen:
        module = _module("Group Plan Refresh")
        (module_id,) = await _add(module)
        async with SessionLocal() as db:
            group = await groups.create_group(
                db,
                name=f"PlanRefresh-{uuid.uuid4().hex[:6]}",
                type="execution",
                start_time="00:05",
                end_time="23:59",
            )
            group_id = group.id
            await groups.add_module(db, group_id, module_id)

        async def fake_run(module_id: int, **kwargs) -> execution.CommittedExecution:
            async with SessionLocal() as db:
                log = ExecutionLog(
                    module_id=module_id,
                    module_key=f"plan-{module_id}",
                    module_name="fake",
                    trigger="schedule",
                    status="success",
                )
                db.add(log)
                await db.commit()
                await db.refresh(log)
                return execution.CommittedExecution(log.id, log.status)

        monkeypatch.setattr(execution, "run_scheduled_result", fake_run)
        scheduler_service.start()
        try:
            assert await scheduler_service.refresh_group(group_id) is True
            scheduler = scheduler_service.scheduler
            assert scheduler is not None
            exec_job = scheduler.get_job(f"group:{group_id}:exec")
            plan_job = scheduler.get_job(f"group:{group_id}:plan")
            assert exec_job is not None and plan_job is not None
            plan_local = plan_job.trigger.run_date.astimezone(settings.timezone_info)
            assert (plan_local.hour, plan_local.minute) == (0, 5)
            assert plan_local.date().isoformat() == "2099-12-21"

            scheduler.pause()
            frozen.move_to(exec_job.trigger.run_date)
            await groups.execute_execution_group(
                group_id, scheduled=True, notify=False, plan=exec_job.args[1]
            )
            async with SessionLocal() as db:
                rows = list(
                    (
                        await db.execute(
                            select(ModuleGroupSchedule).where(
                                ModuleGroupSchedule.group_id == group_id
                            )
                        )
                    ).scalars()
                )
                assert [row.status for row in rows] == ["executed"]
                assert rows[0].period_start.isoformat() == "2099-12-20"
            assert scheduler.get_job(f"group:{group_id}:exec") is None
            assert scheduler.get_job(f"group:{group_id}:plan") is not None

        finally:
            scheduler_service.shutdown()

    with freeze_time("2099-12-21 00:05:01+08:00"):
        scheduler_service.start()
        try:
            assert await scheduler_service.refresh_group(group_id) is True
            async with SessionLocal() as db:
                rows = list(
                    (
                        await db.execute(
                            select(ModuleGroupSchedule)
                            .where(ModuleGroupSchedule.group_id == group_id)
                            .order_by(ModuleGroupSchedule.period_start)
                        )
                    ).scalars()
                )
                assert [row.period_start.isoformat() for row in rows] == [
                    "2099-12-20",
                    "2099-12-21",
                ]
                assert rows[-1].status == "pending"
            scheduler_service.shutdown()
        finally:
            scheduler_service.shutdown()


@pytest.mark.asyncio
async def test_hourly_retry_repairs_group_missing_after_0005() -> None:
    from freezegun import freeze_time

    from app.config import settings
    from app.services.scheduler import scheduler_service

    await init_db()
    with freeze_time("2099-12-21 01:00:01+08:00"):
        module = _module("Group Hourly Repair")
        (module_id,) = await _add(module)
        async with SessionLocal() as db:
            group = await groups.create_group(
                db,
                name=f"HourlyRepair-{uuid.uuid4().hex[:6]}",
                type="execution",
                start_time="00:00",
                end_time="23:59",
            )
            group_id = group.id
            await groups.add_module(db, group_id, module_id)
        scheduler_service.start()
        try:
            await scheduler_service._hourly_retry()
            scheduler = scheduler_service.scheduler
            assert scheduler is not None
            plan_job = scheduler.get_job(f"group:{group_id}:plan")
            assert plan_job is not None
            plan_local = plan_job.trigger.run_date.astimezone(settings.timezone_info)
            assert (plan_local.hour, plan_local.minute) == (0, 5)
            assert plan_local.date().isoformat() == "2099-12-22"
            assert scheduler.get_job(f"group:{group_id}:exec") is not None
        finally:
            scheduler_service.shutdown()
    async with SessionLocal() as db:
        rows = list(
            (
                await db.execute(
                    select(ModuleGroupSchedule).where(
                        ModuleGroupSchedule.group_id == group_id
                    )
                )
            ).scalars()
        )
        assert len(rows) == 1
        assert rows[0].period_start.isoformat() == "2099-12-21"
        assert rows[0].status == "pending"


@pytest.mark.asyncio
async def test_hourly_retry_does_not_create_group_plan_before_0005() -> None:
    from freezegun import freeze_time

    from app.services.scheduler import scheduler_service

    await init_db()
    with freeze_time("2099-12-21 00:00:01+08:00"):
        module = _module("Group Before Plan")
        (module_id,) = await _add(module)
        async with SessionLocal() as db:
            group = await groups.create_group(
                db,
                name=f"BeforePlan-{uuid.uuid4().hex[:6]}",
                type="execution",
                start_time="00:05",
                end_time="23:59",
            )
            group_id = group.id
            await groups.add_module(db, group_id, module_id)
        scheduler_service.start()
        try:
            await scheduler_service._hourly_retry()
            scheduler = scheduler_service.scheduler
            assert scheduler is not None
            assert scheduler.get_job(f"group:{group_id}:plan") is None
            assert scheduler.get_job(f"group:{group_id}:exec") is None
        finally:
            scheduler_service.shutdown()
    async with SessionLocal() as db:
        assert await db.scalar(
            select(ModuleGroupSchedule.id).where(
                ModuleGroupSchedule.group_id == group_id
            )
        ) is None


@pytest.mark.asyncio
async def test_group_plan_callback_failure_schedules_retry(monkeypatch) -> None:
    from freezegun import freeze_time

    from app.config import settings
    from app.services.scheduler import scheduler_service

    await init_db()
    with freeze_time("2099-12-20 10:00:01+08:00"):
        async with SessionLocal() as db:
            group = await groups.create_group(
                db,
                name=f"PlanRetry-{uuid.uuid4().hex[:6]}",
                type="execution",
                start_time="00:00",
                end_time="23:59",
            )
            group_id = group.id
        scheduler_service.start()
        try:
            async def fail(_group_id: int) -> bool:
                raise RuntimeError("simulated plan failure")

            monkeypatch.setattr(scheduler_service, "refresh_group", fail)
            await scheduler_service._plan_group(group_id)
            assert scheduler_service.scheduler is not None
            job = scheduler_service.scheduler.get_job(
                f"group:{group_id}:plan"
            )
            assert job is not None
            assert job.func == scheduler_service._plan_group
            retry_local = job.trigger.run_date.astimezone(
                settings.timezone_info
            )
            assert retry_local.strftime("%H:%M") == "10:05"
        finally:
            scheduler_service.shutdown()


@pytest.mark.asyncio
async def test_group_summary_marks_executed_today() -> None:
    from datetime import datetime, timedelta, timezone

    await init_db()
    module = _module("Executed Today Summary")
    (module_id,) = await _add(module)
    async with SessionLocal() as db:
        group = await groups.create_group(
            db,
            name=f"ExecutedToday-{uuid.uuid4().hex[:6]}",
            type="execution",
        )
        group_id = group.id
        await groups.add_module(db, group_id, module_id)
        group = await groups.get_group(db, group_id)
        assert (await groups.group_summary(db, group))["executed_today"] is False
        group.last_run_at = datetime.now(timezone.utc)
        await db.commit()
        assert (await groups.group_summary(db, group))["executed_today"] is True
        group.last_run_at = datetime.now(timezone.utc) - timedelta(days=2)
        await db.commit()
        assert (await groups.group_summary(db, group))["executed_today"] is False
