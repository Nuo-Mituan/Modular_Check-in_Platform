"""Module group CRUD, summaries and serial execution-group runner."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..database import SessionLocal
from ..models import (
    GROUP_TYPE_EXECUTION,
    GROUP_TYPE_NORMAL,
    ExecutionLog,
    Module,
    ModuleGroup,
    ModuleGroupMember,
    ModuleGroupSchedule,
)
from ..config import settings
from ..scheduling import (
    ScheduleError,
    parse_hhmm,
    period_start_for,
    random_scheduled_at,
    schedule_window,
    validate_schedule,
)
from ..timeutils import utcnow

logger = logging.getLogger(__name__)
GROUP_TYPES = {GROUP_TYPE_NORMAL, GROUP_TYPE_EXECUTION}
_group_locks: dict[int, asyncio.Lock] = {}
_executing_groups: set[int] = set()


class GroupExecutionBusyError(RuntimeError):
    """Raised when a manual or scheduled group run is already in progress."""


def _group_lock(group_id: int) -> asyncio.Lock:
    lock = _group_locks.get(group_id)
    if lock is None:
        lock = asyncio.Lock()
        _group_locks[group_id] = lock
    return lock


def is_group_executing(group_id: int) -> bool:
    return group_id in _executing_groups


@asynccontextmanager
async def group_operation_guard(group_id: int):
    """Reject writes while an execution group run holds the group lock."""
    lock = _group_lock(group_id)
    if lock.locked():
        raise GroupExecutionBusyError("执行分组正在运行，请等待本次执行结束")
    await lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _validate_name(name: str) -> str:
    value = (name or "").strip()
    if not value:
        raise ValueError("分组名称不能为空")
    if len(value) > 120:
        raise ValueError("分组名称不能超过 120 个字符")
    return value


def _validate_execute_time(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    try:
        hour, minute = parse_hhmm(str(value).strip())
    except ScheduleError as exc:
        raise ValueError(str(exc)) from exc
    return f"{hour:02d}:{minute:02d}"


async def _load_group(
    db: AsyncSession, group_id: int
) -> ModuleGroup | None:
    return await db.scalar(
        select(ModuleGroup)
        .where(ModuleGroup.id == group_id)
        .options(selectinload(ModuleGroup.members))
        .execution_options(populate_existing=True)
    )


async def _member_modules(db: AsyncSession, group: ModuleGroup) -> list[tuple[ModuleGroupMember, Module]]:
    if not group.members:
        return []
    ids = [member.module_id for member in group.members]
    modules = {
        row.id: row
        for row in (
            (await db.execute(select(Module).where(Module.id.in_(ids)))).scalars().all()
        )
    }
    return [
        (member, modules[member.module_id])
        for member in sorted(group.members, key=lambda item: (item.position, item.id))
        if member.module_id in modules
    ]


def _icon_payload(module: Module | None) -> dict[str, Any] | None:
    if module is None:
        return None
    return {
        "id": module.id,
        "key": module.key,
        "name": module.name,
        "icon": module.icon,
        "icon_source": module.icon_source,
        "icon_data": module.icon_data,
    }


def _executed_today(group: ModuleGroup) -> bool:
    if group.type != GROUP_TYPE_EXECUTION:
        return False
    now = datetime.now(settings.timezone_info)
    for value in (group.last_run_at, group.last_scheduled_run_at):
        if value is None:
            continue
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        if value.astimezone(settings.timezone_info).date() == now.date():
            return True
    return False


async def group_summary(db: AsyncSession, group: ModuleGroup) -> dict[str, Any]:
    members = await _member_modules(db, group)
    modules = [module for _, module in members]
    icon_module = None
    if group.icon_module_id is not None:
        icon_module = next(
            (module for module in modules if module.id == group.icon_module_id),
            None,
        )
        if icon_module is None:
            icon_module = await db.get(Module, group.icon_module_id)
    if group.type == GROUP_TYPE_EXECUTION:
        success_count = int(group.last_success_count or 0)
        failed_count = int(group.last_failed_count or 0)
    else:
        success_count = sum(1 for module in modules if module.last_status == "success")
        failed_count = sum(1 for module in modules if module.last_status == "failed")
    next_schedule = await db.scalar(
        select(ModuleGroupSchedule)
        .where(
            ModuleGroupSchedule.group_id == group.id,
            ModuleGroupSchedule.status == "pending",
        )
        .order_by(ModuleGroupSchedule.scheduled_at.asc())
    )
    return {
        "id": group.id,
        "name": group.name,
        "description": group.description or "",
        "type": group.type,
        "icon_module_id": group.icon_module_id,
        "icon_module": _icon_payload(icon_module),
        "execute_time": group.execute_time,
        "start_time": group.start_time,
        "end_time": group.end_time,
        "repeat_cycle": group.repeat_cycle,
        "repeat_sub_value": group.repeat_sub_value,
        "push_unified": bool(group.push_unified),
        "push_independent": bool(group.push_independent),
        "module_count": len(members),
        "module_ids": [module.id for _, module in members],
        "next_scheduled_at": next_schedule.scheduled_at if next_schedule else None,
        "success_count": success_count,
        "failed_count": failed_count,
        "last_run_at": group.last_run_at,
        "last_scheduled_run_at": group.last_scheduled_run_at,
        "executed_today": _executed_today(group),
        "created_at": group.created_at,
        "updated_at": group.updated_at,
    }


async def list_groups(db: AsyncSession) -> list[dict[str, Any]]:
    groups = list(
        (
            await db.execute(
                select(ModuleGroup)
                .options(selectinload(ModuleGroup.members))
                .order_by(ModuleGroup.type.desc(), ModuleGroup.created_at.asc())
            )
        ).scalars().all()
    )
    return [await group_summary(db, group) for group in groups]


async def get_group(db: AsyncSession, group_id: int) -> ModuleGroup:
    group = await _load_group(db, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="分组不存在")
    return group


async def group_member_modules(db: AsyncSession, group_id: int) -> list[Module]:
    group = await get_group(db, group_id)
    return [module for _, module in await _member_modules(db, group)]


def _resolve_schedule(
    start_time: str | None,
    end_time: str | None,
    repeat_cycle: str | None,
    repeat_sub_value: str | None,
    execute_time: str | None,
) -> tuple[str, str, str, str]:
    if start_time is None and end_time is None and execute_time:
        start_time = execute_time
        end_time = execute_time
    try:
        return validate_schedule(
            start_time or "08:00",
            end_time or "09:00",
            repeat_cycle or "daily",
            repeat_sub_value or "",
        )
    except ScheduleError as exc:
        raise ValueError(str(exc)) from exc


def _reset_execution_stats(group: ModuleGroup) -> None:
    if group.type != GROUP_TYPE_EXECUTION:
        return
    group.last_run_at = None
    group.last_scheduled_run_at = None
    group.last_success_count = 0
    group.last_failed_count = 0


async def reset_execution_stats_for_module(
    db: AsyncSession, module_id: int
) -> None:
    """Reset execution stats for groups losing a member via hard delete."""
    affected = list(
        (
            await db.execute(
                select(ModuleGroup)
                .join(
                    ModuleGroupMember,
                    ModuleGroupMember.group_id == ModuleGroup.id,
                )
                .where(
                    ModuleGroup.type == GROUP_TYPE_EXECUTION,
                    ModuleGroupMember.module_id == module_id,
                )
            )
        ).scalars()
    )
    for group in affected:
        _reset_execution_stats(group)


async def create_group(
    db: AsyncSession,
    *,
    name: str,
    description: str = "",
    type: str,
    execute_time: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    repeat_cycle: str | None = None,
    repeat_sub_value: str | None = None,
    push_unified: bool = False,
    push_independent: bool = False,
) -> ModuleGroup:
    value = _validate_name(name)
    if type not in GROUP_TYPES:
        raise ValueError("分组类型不合法")
    start, end, cycle, sub_value = _resolve_schedule(
        start_time, end_time, repeat_cycle, repeat_sub_value, execute_time
    )
    execute_time = start if start == end else None
    if await db.scalar(select(ModuleGroup).where(ModuleGroup.name == value)):
        raise ValueError("分组名称已存在")
    group = ModuleGroup(
        name=value,
        description=(description or "").strip(),
        type=type,
        execute_time=execute_time,
        start_time=start,
        end_time=end,
        repeat_cycle=cycle,
        repeat_sub_value=sub_value,
        push_unified=push_unified,
        push_independent=push_independent,
    )
    db.add(group)
    await db.commit()
    await db.refresh(group)
    return await _load_group(db, group.id) or group


async def update_group(
    db: AsyncSession,
    group_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    icon_module_id: int | None = None,
    clear_icon: bool = False,
    execute_time: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    repeat_cycle: str | None = None,
    repeat_sub_value: str | None = None,
    push_unified: bool | None = None,
    push_independent: bool | None = None,
) -> ModuleGroup:
    group = await get_group(db, group_id)
    if name is not None:
        value = _validate_name(name)
        duplicate = await db.scalar(
            select(ModuleGroup).where(
                ModuleGroup.name == value, ModuleGroup.id != group_id
            )
        )
        if duplicate:
            raise ValueError("分组名称已存在")
        group.name = value
    if description is not None:
        group.description = description.strip()
    if clear_icon:
        group.icon_module_id = None
    elif icon_module_id is not None:
        member_ids = {member.module_id for member in group.members}
        if icon_module_id not in member_ids:
            raise ValueError("分组图标必须选择组内模块")
        group.icon_module_id = icon_module_id
    if (
        start_time is not None
        or end_time is not None
        or repeat_cycle is not None
        or repeat_sub_value is not None
        or execute_time is not None
    ):
        if execute_time is not None and start_time is None and end_time is None:
            start_time = execute_time
            end_time = execute_time
        start, end, cycle, sub_value = _resolve_schedule(
            start_time if start_time is not None else group.start_time,
            end_time if end_time is not None else group.end_time,
            repeat_cycle if repeat_cycle is not None else group.repeat_cycle,
            repeat_sub_value
            if repeat_sub_value is not None
            else group.repeat_sub_value,
            execute_time,
        )
        schedule_changed = (start, end, cycle, sub_value) != (
            group.start_time,
            group.end_time,
            group.repeat_cycle,
            group.repeat_sub_value,
        )
        group.start_time = start
        group.end_time = end
        group.repeat_cycle = cycle
        group.repeat_sub_value = sub_value
        group.execute_time = start if start == end else None
        if schedule_changed:
            await db.execute(
                delete(ModuleGroupSchedule).where(
                    ModuleGroupSchedule.group_id == group_id,
                    ModuleGroupSchedule.status == "pending",
                )
            )
    if push_unified is not None:
        group.push_unified = push_unified
    if push_independent is not None:
        group.push_independent = push_independent
    await db.commit()
    return await _load_group(db, group_id) or group


async def delete_group(db: AsyncSession, group_id: int) -> None:
    """Delete a group, rejecting deletion while its execution is active."""
    lock = _group_lock(group_id)
    if lock.locked():
        raise GroupExecutionBusyError("执行分组正在运行，请等待本次执行结束后再删除")
    await lock.acquire()
    try:
        await _delete_group_locked(db, group_id)
    finally:
        lock.release()


async def _delete_group_locked(db: AsyncSession, group_id: int) -> None:
    from ..models import PushBatch, PushPool
    from .push_state import _refresh_batch_counts

    group = await get_group(db, group_id)
    pool_rows = list(
        (
            await db.execute(
                select(PushPool).where(PushPool.group_id == group_id)
            )
        ).scalars()
    )
    cycle_counts: dict[str, int] = {}
    for row in pool_rows:
        cycle_counts[row.cycle_id] = cycle_counts.get(row.cycle_id, 0) + 1
        await db.delete(row)
    for cycle_id, removed_count in cycle_counts.items():
        batch = await db.scalar(
            select(PushBatch).where(PushBatch.cycle_id == cycle_id)
        )
        if batch is not None:
            batch.expected_count = max(
                0, batch.expected_count - removed_count
            )
            await db.flush()
            await _refresh_batch_counts(db, batch)
    await db.execute(
        delete(ModuleGroupSchedule).where(ModuleGroupSchedule.group_id == group_id)
    )
    await db.delete(group)
    await db.commit()
    if cycle_counts:
        from .push_pool import _flush_early_if_complete

        for cycle_id in cycle_counts:
            try:
                await _flush_early_if_complete(cycle_id)
            except Exception:
                logger.exception("分组删除后刷新统一批次失败：%s", cycle_id)


async def add_module(
    db: AsyncSession, group_id: int, module_id: int
) -> ModuleGroup:
    group = await get_group(db, group_id)
    module = await db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="模块不存在")
    existing = next(
        (member for member in group.members if member.module_id == module_id),
        None,
    )
    if existing is not None:
        return group
    if group.type == GROUP_TYPE_EXECUTION:
        other = await db.scalar(
            select(ModuleGroupMember)
            .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
            .where(
                ModuleGroup.type == GROUP_TYPE_EXECUTION,
                ModuleGroupMember.module_id == module_id,
                ModuleGroupMember.group_id != group_id,
            )
        )
        if other is not None:
            raise ValueError("该模块已在其他执行分组中")
    position = max((member.position for member in group.members), default=-1) + 1
    db.add(
        ModuleGroupMember(
            group_id=group_id, module_id=module_id, position=position
        )
    )
    _reset_execution_stats(group)
    await db.commit()
    return await _load_group(db, group_id) or group


async def remove_module(
    db: AsyncSession, group_id: int, module_id: int
) -> ModuleGroup:
    group = await get_group(db, group_id)
    member = next(
        (item for item in group.members if item.module_id == module_id), None
    )
    if member is None:
        return group
    _reset_execution_stats(group)
    if group.icon_module_id == module_id:
        group.icon_module_id = None
    await db.delete(member)
    await db.flush()
    remaining = [
        item
        for item in group.members
        if item.module_id != module_id
    ]
    for index, item in enumerate(
        sorted(remaining, key=lambda value: (value.position, value.id))
    ):
        item.position = index
    await db.commit()
    return await _load_group(db, group_id) or group


async def reorder_modules(
    db: AsyncSession, group_id: int, module_ids: list[int]
) -> ModuleGroup:
    group = await get_group(db, group_id)
    current = {member.module_id: member for member in group.members}
    if len(module_ids) != len(current) or set(module_ids) != set(current):
        raise ValueError("模块顺序列表与分组成员不一致")
    for index, module_id in enumerate(module_ids):
        current[module_id].position = index
    await db.commit()
    return await _load_group(db, group_id) or group


async def execution_group_for_module(db: AsyncSession, module_id: int) -> int | None:
    return await db.scalar(
        select(ModuleGroupMember.group_id)
        .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
        .where(
            ModuleGroup.type == GROUP_TYPE_EXECUTION,
            ModuleGroupMember.module_id == module_id,
        )
    )


async def execution_group_module_ids(db: AsyncSession) -> set[int]:
    return set(
        (
            await db.execute(
                select(ModuleGroupMember.module_id)
                .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
                .where(ModuleGroup.type == GROUP_TYPE_EXECUTION)
            )
        ).scalars()
    )


async def _mark_unified_failed(module: Module | None, message: str) -> None:
    if module is None or not bool(module.push_unified):
        return
    from .push_pool import record_unified_result

    try:
        await record_unified_result(
            module.id,
            status="failed",
            message=message,
            details=message,
            trigger="schedule",
        )
    except Exception:
        logger.exception("执行分组写入统一推送失败（模块 %s）", module.id)


async def _send_group_push(
    group_id: int,
    *,
    group_name: str,
    status: str,
    message: str,
    details: str,
    push_unified: bool,
    push_independent: bool,
) -> None:
    from .push import send_independent_group
    from .push_pool import record_group_unified_result

    try:
        if push_unified:
            await record_group_unified_result(
                group_id,
                status=status,
                message=message,
                details=details,
                trigger="schedule",
            )
        elif push_independent:
            await send_independent_group(
                group_id,
                group_name=group_name,
                message=message,
                details=details,
                trigger="schedule",
                status=status,
            )
    except Exception:
        logger.exception("执行分组推送失败：%s", group_name)


async def _regenerate_group_schedule_locked(
    group_id: int, *, now: datetime | None = None
) -> ModuleGroupSchedule:
    """Replace the current execution period's persisted random time."""
    current_local = now or datetime.now(settings.timezone_info)
    async with SessionLocal() as db:
        group = await get_group(db, group_id)
        if group.type != GROUP_TYPE_EXECUTION:
            raise ScheduleError("只有执行分组可以重新生成执行时间")
        try:
            start, end, cycle, sub_value = validate_schedule(
                group.start_time,
                group.end_time,
                group.repeat_cycle,
                group.repeat_sub_value,
            )
        except ScheduleError as exc:
            raise ScheduleError(f"执行时间配置无效：{exc}") from exc
        period = period_start_for(cycle, current_local.date(), sub_value)
        if current_local.date() != period:
            raise ScheduleError("当前不是本周期执行日，无法重新生成")
        _start_dt, end_dt = schedule_window(
            period, start, end, settings.timezone_info
        )
        if current_local >= end_dt:
            raise ScheduleError("本期时间窗口已结束，无法重新生成")
        row = await db.scalar(
            select(ModuleGroupSchedule).where(
                ModuleGroupSchedule.group_id == group_id,
                ModuleGroupSchedule.period_start == period,
            )
        )
        if row is not None and row.status == "executed":
            raise ScheduleError("本期任务已执行，不能重新生成")
        scheduled_at = random_scheduled_at(
            period,
            start,
            end,
            settings.timezone_info,
            now=current_local,
            min_lead_seconds=settings.schedule_min_lead_seconds,
        )
        if scheduled_at is None:
            raise ScheduleError("无法在剩余时间窗内生成新的执行时间")
        if row is None:
            row = ModuleGroupSchedule(
                group_id=group_id,
                period_start=period,
                scheduled_at=scheduled_at,
                status="pending",
                generated_at=utcnow(),
            )
            db.add(row)
        else:
            row.scheduled_at = scheduled_at
            row.status = "pending"
            row.generated_at = utcnow()
            row.executed_at = None
        await db.commit()
        await db.refresh(row)
        return row


async def regenerate_group_schedule(
    group_id: int, *, now: datetime | None = None
) -> ModuleGroupSchedule:
    """Serialize schedule regeneration with an active group run."""
    lock = _group_lock(group_id)
    if lock.locked():
        raise ScheduleError("执行分组正在运行，请稍后再生成")
    await lock.acquire()
    try:
        return await _regenerate_group_schedule_locked(group_id, now=now)
    finally:
        lock.release()


async def regenerate_and_refresh_group_schedule(
    group_id: int, *, now: datetime | None = None
) -> ModuleGroupSchedule:
    """Regenerate and register the next job while holding the group lock."""
    lock = _group_lock(group_id)
    if lock.locked():
        raise ScheduleError("执行分组正在运行，请稍后再生成")
    await lock.acquire()
    try:
        schedule = await _regenerate_group_schedule_locked(group_id, now=now)
        from .scheduler import scheduler_service

        await scheduler_service.refresh_group(group_id)
        return schedule
    finally:
        lock.release()


async def _mark_failed_tail(members, start: int, message: str) -> None:
    for _, tail in members[start:]:
        await _mark_unified_failed(tail, message)


async def _run_group_members(members) -> int:
    """Execute members in order and return the number of successful modules."""
    from .execution import run_scheduled

    success = 0
    for index, (_, module) in enumerate(members):
        if not module.enabled or module.load_error:
            await _mark_unified_failed(module, "执行分组模块不可用，已停止")
            await _mark_failed_tail(members, index + 1, "执行分组前序模块失败，未执行")
            break
        log_id = await run_scheduled(module.id, suppress_push=True)
        if log_id is None:
            await _mark_unified_failed(module, "执行分组模块无法启动，已停止")
            await _mark_failed_tail(members, index + 1, "执行分组前序模块失败，未执行")
            break
        async with SessionLocal() as db:
            log = await db.get(ExecutionLog, log_id)
            status = log.status if log is not None else "failed"
        if status == "success":
            success += 1
            continue
        await _mark_failed_tail(members, index + 1, "执行分组前序模块失败，未执行")
        break
    return success


async def _execute_group_locked(
    group_id: int, *, notify: bool, scheduled: bool
) -> dict[str, int]:
    """Run an execution group sequentially; stop at the first failure."""
    async with SessionLocal() as db:
        group = await _load_group(db, group_id)
        if group is None or group.type != GROUP_TYPE_EXECUTION:
            return {"success": 0, "failed": 0}
        group_name = group.name
        members = await _member_modules(db, group)
        schedule_id = (
            await db.scalar(
                select(ModuleGroupSchedule.id)
                .where(
                    ModuleGroupSchedule.group_id == group_id,
                    ModuleGroupSchedule.status == "pending",
                )
                .order_by(ModuleGroupSchedule.scheduled_at.desc())
            )
            if scheduled
            else None
        )
    if not members:
        logger.info("执行分组 %s 没有成员，跳过本次执行", group_name)
        if scheduled and schedule_id is not None:
            async with SessionLocal() as db:
                schedule = await db.get(ModuleGroupSchedule, schedule_id)
                if schedule is not None and schedule.status == "pending":
                    schedule.status = "missed"
                    await db.commit()
        return {"success": 0, "failed": 0}
    success = await _run_group_members(members)
    total = len(members)
    failed = total - success
    rate = round(success * 100 / total) if total else 0
    group_message = (
        f"{group_name}执行成功"
        if failed == 0 and success == total
        else f"{group_name}执行失败，成功率{rate}%"
    )
    group_status = "success" if failed == 0 and success == total else "failed"
    details = (
        f"{group_name}：成功 {success}/{total}，失败 {total - success}/{total}"
    )
    push_unified = False
    push_independent = False
    async with SessionLocal() as db:
        group = await _load_group(db, group_id)
        if group is not None:
            now = utcnow()
            group.last_run_at = now
            if scheduled:
                group.last_scheduled_run_at = now
            group.last_success_count = success
            group.last_failed_count = failed
            await db.commit()
            group_name = group.name
            push_unified = bool(group.push_unified)
            push_independent = bool(group.push_independent)
    if notify:
        await _send_group_push(
            group_id,
            group_name=group_name,
            status=group_status,
            message=group_message,
            details=details,
            push_unified=push_unified,
            push_independent=push_independent,
        )
    if scheduled and schedule_id is not None:
        async with SessionLocal() as db:
            schedule = await db.get(ModuleGroupSchedule, schedule_id)
            if schedule is not None and schedule.status == "pending":
                schedule.status = "executed"
                schedule.executed_at = utcnow()
                await db.commit()
    return {"success": success, "failed": failed}


async def execute_execution_group(
    group_id: int, *, notify: bool = True, scheduled: bool = True
) -> dict[str, int]:
    """Serialize group runs and delegate to the locked implementation."""
    lock = _group_lock(group_id)
    if lock.locked():
        raise GroupExecutionBusyError("执行分组正在运行，请等待本次执行结束")
    await lock.acquire()
    _executing_groups.add(group_id)
    try:
        return await _execute_group_locked(
            group_id, notify=notify, scheduled=scheduled
        )
    finally:
        _executing_groups.discard(group_id)
        lock.release()
        try:
            from .scheduler import scheduler_service

            await scheduler_service.refresh_group(group_id)
        except Exception:
            logger.exception("执行分组结束后刷新调度失败：%s", group_id)
