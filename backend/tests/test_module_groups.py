"""Module group CRUD and strict execution-group ordering."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.database import SessionLocal, init_db
from app.models import ExecutionLog, Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule
from app.services import execution, module_groups as groups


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

    async def fake_run(module_id: int, **kwargs) -> int:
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
            return log.id

    monkeypatch.setattr(execution, "run_scheduled", fake_run)
    result = await groups.execute_execution_group(group_id)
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
            db, name=f"E-{uuid.uuid4().hex[:6]}", type="execution", execute_time="09:15"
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

    async def fake_run(module_id: int, **kwargs) -> int:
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
            return log.id

    captured: dict[str, object] = {}

    async def fake_send(group_id: int, **kwargs):
        captured.update(kwargs, group_id=group_id)
        return {"sent": True}

    monkeypatch.setattr(execution, "run_scheduled", fake_run)
    monkeypatch.setattr(push_service, "send_independent_group", fake_send)
    result = await groups.execute_execution_group(group_id)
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
            start_time="23:00",
            end_time="23:59",
        )
        group_id = group.id
    scheduler_service.start()
    try:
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
    finally:
        scheduler_service.unschedule_group(group_id)
        scheduler_service.shutdown()


@pytest.mark.asyncio
async def test_removed_group_member_placeholder_does_not_break_batch() -> None:
    from app.models import PushBatch, PushPool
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
        groups._group_locks.pop(group_id, None)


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
        from app.routers.modules import _execution_group_info

        assert (await _execution_group_info(db)).get(module_id) == (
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
        groups._group_locks.pop(group_id, None)
