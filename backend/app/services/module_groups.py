"""Module group CRUD, summaries and serial execution-group runner."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..database import SessionLocal
from ..models import (
    EXECUTION_OWNER_CONSTRAINT,
    GROUP_TYPE_EXECUTION,
    GROUP_TYPE_NORMAL,
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULE,
    STATUS_SUCCESS,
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
from .lock_registry import KeyLockRegistry
from .module_query_service import GroupContents, group_contents, member_modules
from .schedules import (
    SCHEDULE_CANCELLED, SCHEDULE_EXECUTED, SCHEDULE_MISSED, SCHEDULE_PENDING, SCHEDULE_RUNNING,
    ScheduleIdentity, claim_group_for_execution, group_plan_lock, mark_schedule_finished,
    next_generation, module_plan_lock, suspend_for_group,
)

logger = logging.getLogger(__name__)
GROUP_TYPES = {GROUP_TYPE_NORMAL, GROUP_TYPE_EXECUTION}
_group_locks = KeyLockRegistry[int](max_unlocked=256)
_executing_groups: set[int] = set()


@dataclass
class GroupRun:
    group_id: int
    group_created_at: datetime
    run_id: str
    total: int
    status: Literal["running", "completed", "failed", "cancelled"] = "running"
    success: int = 0
    failed: int = 0
    result_confirmed: bool = False


_active_runs: dict[int, GroupRun] = {}
_finished_runs: OrderedDict[str, GroupRun] = OrderedDict()
_FINISHED_RUN_LIMIT = 256


def group_run(group: ModuleGroup, run_id: str | None = None) -> GroupRun | None:
    """Without a run ID, only expose work a page should resume polling."""
    run = _active_runs.get(group.id)
    if run_id is not None and (run is None or run.run_id != run_id):
        run = _finished_runs.get(run_id)
    if run and run.group_id == group.id and run.group_created_at == group.created_at:
        return run
    return None


class GroupNotFoundError(LookupError):
    """The requested group no longer exists."""


class MemberNotFoundError(LookupError):
    """The requested module no longer exists."""


class GroupValidationError(ValueError):
    """Invalid group settings or membership change."""


class GroupOwnershipError(GroupValidationError):
    """A module can belong to only one execution group."""


class GroupExecutionBusyError(RuntimeError):
    """Raised when a manual or scheduled group run is already in progress."""


def _group_lock(group_id: int) -> asyncio.Lock:
    return _group_locks.get(group_id)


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


@asynccontextmanager
async def _member_locks(module_ids: Iterable[int]) -> AsyncIterator[None]:
    """Take module locks in ID order after locking the group, releasing on partial failure."""
    from .execution import ExecutionBusyError, module_operation_guard

    async with AsyncExitStack() as stack:
        for module_id in sorted(set(module_ids)):
            try:
                await stack.enter_async_context(
                    module_operation_guard(
                        module_id,
                        busy_message="模块正在执行或变更，请稍后再调整分组",
                    )
                )
            except ExecutionBusyError as exc:
                raise GroupExecutionBusyError(str(exc)) from exc
        yield


def _validate_name(name: str) -> str:
    value = (name or "").strip()
    if not value:
        raise GroupValidationError("分组名称不能为空")
    if len(value) > 120:
        raise GroupValidationError("分组名称不能超过 120 个字符")
    return value


def _validate_execute_time(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    try:
        hour, minute = parse_hhmm(str(value).strip())
    except ScheduleError as exc:
        raise GroupValidationError(str(exc)) from exc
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


def summarize_group(group: ModuleGroup, contents: GroupContents) -> dict[str, Any]:
    modules = contents.modules
    if group.type == GROUP_TYPE_EXECUTION:
        success_count = int(group.last_success_count or 0)
        failed_count = int(group.last_failed_count or 0)
    else:
        success_count = sum(1 for module in modules if module.last_status == "success")
        failed_count = sum(1 for module in modules if module.last_status == "failed")
    return {
        "id": group.id,
        "name": group.name,
        "description": group.description or "",
        "type": group.type,
        "icon_module_id": group.icon_module_id,
        "icon_module": _icon_payload(contents.icon),
        "execute_time": group.execute_time,
        "start_time": group.start_time,
        "end_time": group.end_time,
        "repeat_cycle": group.repeat_cycle,
        "repeat_sub_value": group.repeat_sub_value,
        "push_unified": bool(group.push_unified),
        "push_independent": bool(group.push_independent),
        "module_count": len(modules),
        "module_ids": [module.id for module in modules],
        "next_scheduled_at": contents.next_scheduled_at,
        "success_count": success_count,
        "failed_count": failed_count,
        "last_run_at": group.last_run_at,
        "last_scheduled_run_at": group.last_scheduled_run_at,
        "executed_today": _executed_today(group),
        "created_at": group.created_at,
        "updated_at": group.updated_at,
    }


async def group_summary(db: AsyncSession, group: ModuleGroup) -> dict[str, Any]:
    contents = await group_contents(db, [group])
    return summarize_group(group, contents[group.id])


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
    contents = await group_contents(db, groups)
    return [summarize_group(group, contents[group.id]) for group in groups]


async def get_group(db: AsyncSession, group_id: int) -> ModuleGroup:
    group = await _load_group(db, group_id)
    if group is None:
        raise GroupNotFoundError("分组不存在")
    return group


async def group_with_progress(
    db: AsyncSession, group_id: int,
) -> tuple[ModuleGroup, GroupRun | None]:
    reading = _active_runs.get(group_id)
    group = await get_group(db, group_id)
    # The first SELECT may have seen the old statistics, then yielded during
    # the membership read. Without an active ID the client will not poll again.
    if reading is not None and reading.status == "completed":
        group = await get_group(db, group_id)
    return group, group_run(group)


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
        raise GroupValidationError(str(exc)) from exc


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


@asynccontextmanager
async def _group_name_write(db: AsyncSession) -> AsyncIterator[None]:
    """The unique index arbitrates races after the friendly precheck."""
    try:
        yield
    except IntegrityError as exc:
        await db.rollback()
        original = exc.orig
        cause = getattr(original, "__cause__", None)
        constraint = (getattr(original, "constraint_name", None)
                      or getattr(cause, "constraint_name", None)
                      or getattr(getattr(original, "diag", None), "constraint_name", None))
        if (str(original) == "UNIQUE constraint failed: module_groups.name"
                or constraint in {"ix_module_groups_name", "module_groups_name_key"}):
            raise GroupValidationError("分组名称已存在") from exc
        raise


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
        raise GroupValidationError("分组类型不合法")
    start, end, cycle, sub_value = _resolve_schedule(
        start_time, end_time, repeat_cycle, repeat_sub_value, execute_time
    )
    execute_time = start if start == end else None
    if await db.scalar(select(ModuleGroup).where(ModuleGroup.name == value)):
        raise GroupValidationError("分组名称已存在")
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
    async with _group_name_write(db):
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
            raise GroupValidationError("分组名称已存在")
        group.name = value
    if description is not None:
        group.description = description.strip()
    schedule_changed = False
    if clear_icon:
        group.icon_module_id = None
    elif icon_module_id is not None:
        member_ids = {member.module_id for member in group.members}
        if icon_module_id not in member_ids:
            raise GroupValidationError("分组图标必须选择组内模块")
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
    if push_unified is not None:
        group.push_unified = push_unified
    if push_independent is not None:
        group.push_independent = push_independent
    async with group_plan_lock(group_id), _group_name_write(db):
        if schedule_changed:
            await db.execute(
                update(ModuleGroupSchedule).where(
                    ModuleGroupSchedule.group_id == group_id,
                    ModuleGroupSchedule.status == SCHEDULE_PENDING,
                ).values(status=SCHEDULE_CANCELLED)
            )
        if group.type == GROUP_TYPE_EXECUTION and (push_unified is not None or schedule_changed):
            from .push_state import sync_changed_expectations

            await sync_changed_expectations(db)
        await db.commit()
    return await _load_group(db, group_id) or group


async def delete_group(db: AsyncSession, group_id: int) -> list[int]:
    """Return only the actual execution members whose own schedules should resume."""
    async with group_operation_guard(group_id):
        group = await get_group(db, group_id)
        module_ids = [member.module_id for member in group.members]
        resume = module_ids if group.type == GROUP_TYPE_EXECUTION else []
        async with _member_locks(module_ids), group_plan_lock(group_id):
            cycle_ids = await _delete_group_locked(db, group)
    if cycle_ids:
        from .push_pool import _flush_early_if_complete

        for cycle_id in cycle_ids:
            try:
                await _flush_early_if_complete(cycle_id)
            except Exception:
                logger.exception("分组删除后刷新统一批次失败：%s", cycle_id)
    return resume


async def _delete_group_locked(db: AsyncSession, group: ModuleGroup) -> list[str]:
    from ..models import PushBatch, PushPool
    from .push_state import _refresh_batch_counts, sync_changed_expectations

    group_id = group.id
    pool_rows = list(
        (
            await db.execute(
                select(PushPool).where(PushPool.group_id == group_id)
            )
        ).scalars()
    )
    cycles = {row.cycle_id for row in pool_rows}
    for row in pool_rows:
        await db.delete(row)
    for cycle_id in cycles:
        batch = await db.scalar(
            select(PushBatch).where(PushBatch.cycle_id == cycle_id)
        )
        if batch is not None:
            await _refresh_batch_counts(db, batch)
    await db.execute(
        delete(ModuleGroupSchedule).where(ModuleGroupSchedule.group_id == group_id)
    )
    await db.delete(group)
    if group.type == GROUP_TYPE_EXECUTION:
        await sync_changed_expectations(db)
    await db.commit()
    return list(cycles)


async def add_module(db: AsyncSession, group_id: int, module_id: int) -> ModuleGroup:
    async with group_operation_guard(group_id), _member_locks([module_id]), module_plan_lock(module_id):
        group = await get_group(db, group_id)
        module = await db.get(Module, module_id, populate_existing=True, with_for_update=True)
        if module is None:
            raise MemberNotFoundError("模块不存在")
        if any(member.module_id == module_id for member in group.members):
            return group
        if group.type == GROUP_TYPE_EXECUTION:
            owner = await execution_group_for_module(db, module_id)
            if owner is not None and owner != group_id:
                raise GroupOwnershipError("该模块已在其他执行分组中")
            await suspend_for_group(db, module_id)
        position = max((member.position for member in group.members), default=-1) + 1
        db.add(ModuleGroupMember(group_id=group_id, module_id=module_id, position=position))
        _reset_execution_stats(group)
        try:
            if group.type == GROUP_TYPE_EXECUTION:
                from .push_state import sync_changed_expectations

                await sync_changed_expectations(db)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if str(exc.orig) == EXECUTION_OWNER_CONSTRAINT:
                raise GroupOwnershipError("该模块已在其他执行分组中") from exc
            if getattr(exc.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                # Another writer may have added this exact pair after our read.
                current = await _load_group(db, group_id)
                if current and any(item.module_id == module_id for item in current.members):
                    return current
            raise
        return await _load_group(db, group_id) or group


async def remove_module(db: AsyncSession, group_id: int, module_id: int) -> ModuleGroup:
    async with group_operation_guard(group_id), _member_locks([module_id]), module_plan_lock(module_id):
        group = await get_group(db, group_id)
        member = next((item for item in group.members if item.module_id == module_id), None)
        if member is None:
            return group
        _reset_execution_stats(group)
        if group.icon_module_id == module_id:
            group.icon_module_id = None
        await db.delete(member)
        await db.flush()
        remaining = [item for item in group.members if item.module_id != module_id]
        for index, item in enumerate(
            sorted(remaining, key=lambda value: (value.position, value.id))
        ):
            item.position = index
        if group.type == GROUP_TYPE_EXECUTION:
            from .push_state import sync_changed_expectations

            await sync_changed_expectations(db)
        await db.commit()
        return await _load_group(db, group_id) or group


async def reorder_modules(
    db: AsyncSession, group_id: int, module_ids: list[int]
) -> ModuleGroup:
    group = await get_group(db, group_id)
    current = {member.module_id: member for member in group.members}
    if len(module_ids) != len(current) or set(module_ids) != set(current):
        raise GroupValidationError("模块顺序列表与分组成员不一致")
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


async def _send_group_push(
    group_id: int,
    *,
    cycle_id: str,
    group_name: str,
    status: str,
    message: str,
    details: str,
    push_unified: bool,
    push_independent: bool,
    owner_created_at: datetime,
) -> None:
    from .push import send_independent_group
    from .push_pool import record_group_unified_result

    try:
        if push_unified:
            await record_group_unified_result(
                group_id,
                owner_created_at=owner_created_at,
                cycle_id=cycle_id,
                status=status,
                message=message,
                details=details,
                trigger="schedule",
            )
        elif push_independent:
            await send_independent_group(
                group_id,
                cycle_id=cycle_id,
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
    current_local = (now or utcnow()).astimezone(settings.timezone_info)
    async with group_plan_lock(group_id), SessionLocal() as db:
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
        if start != end and current_local >= end_dt:
            raise ScheduleError("本期时间窗口已结束，无法重新生成")
        row = await db.scalar(
            select(ModuleGroupSchedule).where(
                ModuleGroupSchedule.group_id == group_id,
                ModuleGroupSchedule.period_start == period,
            )
        )
        if row is not None and row.status == SCHEDULE_RUNNING:
            raise ScheduleError("本期任务正在执行，不能重新生成")
        if row is not None and row.status == SCHEDULE_EXECUTED:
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
            row.generated_at = next_generation(row.generated_at)
            row.executed_at = None
        from .push_state import invalidate_report_time

        await invalidate_report_time(db, period.isoformat())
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


async def _run_group_members(
    members: list[tuple[ModuleGroupMember, Module]], *, cycle_id: str | None,
    progress: GroupRun | None = None,
) -> int:
    """Members run silently. The group alone reports failures and the skipped tail."""
    from .execution import run_scheduled_result

    success = 0
    trigger = TRIGGER_SCHEDULE if cycle_id is not None else TRIGGER_MANUAL
    for _, module in members:
        if not module.enabled or module.load_error:
            break
        result = await run_scheduled_result(
            module.id, suppress_push=True, trigger=trigger, cycle_id=cycle_id,
        )
        if result is None or result.status != STATUS_SUCCESS:
            break
        success += 1
        if progress is not None:
            progress.success = success
    return success


async def _execute_group_locked(
    group_id: int, *, notify: bool, plan: ScheduleIdentity | None,
    progress: GroupRun | None = None,
) -> dict[str, int]:
    """A claimed plan stays running until its group-level result is recorded."""
    started_at = utcnow()
    async with SessionLocal() as db:
        group = await _load_group(db, group_id)
        if progress is not None:
            _check_run_group(group, progress)
        if group is None or group.type != GROUP_TYPE_EXECUTION:
            return {"success": 0, "failed": 0}
        members = await member_modules(db, group)
    if progress is not None:
        progress.total = len(members)
    if not members:
        logger.info("执行分组 %s 没有成员，跳过本次执行", group.name)
        return {"success": 0, "failed": 0}
    success = await _run_group_members(
        members, cycle_id=plan.period_start.isoformat() if plan else None, progress=progress,
    )
    total = len(members)
    failed = total - success
    async with SessionLocal() as db:
        current = await db.get(ModuleGroup, group_id)
        if progress is not None:
            _check_run_group(current, progress)
        if current is None:
            return {"success": 0, "failed": 0}
        current.last_run_at = started_at
        if plan is not None:
            current.last_scheduled_run_at = started_at
        current.last_success_count = success
        current.last_failed_count = failed
        await db.commit()
    if plan is not None and notify:
        name = current.name
        rate = round(success * 100 / total)
        await _send_group_push(
            group_id,
            owner_created_at=current.created_at,
            cycle_id=plan.period_start.isoformat(),
            group_name=name,
            status="failed" if failed else "success",
            message=f"{name}执行失败，成功率{rate}%" if failed else f"{name}执行成功",
            details=f"{name}：成功 {success}/{total}，失败 {failed}/{total}",
            push_unified=bool(current.push_unified),
            push_independent=bool(current.push_independent),
        )
    return {"success": success, "failed": failed}


def _check_run_group(group: ModuleGroup | None, run: GroupRun) -> None:
    if group is None or group.created_at != run.group_created_at or group.type != GROUP_TYPE_EXECUTION:
        raise GroupExecutionBusyError("分组已变更，请刷新后再执行")


async def _refresh_after_run(group_id: int) -> None:
    from .scheduler import scheduler_service

    try:
        await scheduler_service.refresh_group(group_id)
    except Exception:
        logger.exception("执行分组结束后刷新调度失败：%s", group_id)


async def _run_in_background(run: GroupRun) -> None:
    try:
        result = await _execute_group_locked(run.group_id, notify=False, plan=None, progress=run)
        run.success, run.failed = result["success"], result["failed"]
        run.result_confirmed = True
    finally:
        _executing_groups.discard(run.group_id)
        await _refresh_after_run(run.group_id)


async def start_group_run(group: ModuleGroup) -> GroupRun:
    """Reserve the existing group lock before handing off only scalar identity and counts."""
    from .execution import track_background_task

    active = group_run(group)
    if active is not None:
        return active
    lock = _group_lock(group.id)
    if lock.locked():
        raise GroupExecutionBusyError("执行分组正在运行，请等待本次执行结束")
    run = GroupRun(group.id, group.created_at, uuid4().hex, len(group.members))

    def finish(task: asyncio.Task[None]) -> None:
        # Also runs when shutdown cancels a worker before its first instruction.
        _executing_groups.discard(run.group_id)
        _active_runs.pop(run.group_id, None)
        # Cancelling the subsequent scheduler refresh cannot undo the commit.
        if run.result_confirmed:
            run.status = "completed"
        else:
            run.status = "cancelled" if task.cancelled() else "failed"
        _finished_runs[run.run_id] = run
        if len(_finished_runs) > _FINISHED_RUN_LIMIT:
            _finished_runs.popitem(last=False)

    await lock.acquire()
    _executing_groups.add(run.group_id)
    _active_runs[run.group_id] = run
    worker = _run_in_background(run)
    try:
        task = asyncio.create_task(worker, name=f"group-run:{run.group_id}")
    except BaseException:
        worker.close()
        _active_runs.pop(run.group_id, None)
        _executing_groups.discard(run.group_id)
        lock.release()
        raise
    task.add_done_callback(finish)
    track_background_task(task, lock)
    return run


async def execute_execution_group(
    group_id: int, *, notify: bool = True, scheduled: bool = True,
    plan: ScheduleIdentity | None = None,
) -> dict[str, int]:
    """Only the exact due callback can consume a plan. Manual runs are independent."""
    if scheduled and (plan is None or plan.owner_id != group_id or not plan.is_group):
        return {"success": 0, "failed": 0}
    if not scheduled:
        plan = None
    lock = _group_lock(group_id)
    if lock.locked():
        if not scheduled:
            raise GroupExecutionBusyError("执行分组正在运行，请等待本次执行结束")
        if is_group_executing(group_id):
            return {"success": 0, "failed": 0}
        # An editor can register an already-due one-shot job before it releases
        # the guard. Wait for the edit, then revalidate its version and deadline.
    refresh = False
    try:
        async with lock:
            if plan is not None and not await claim_group_for_execution(plan):
                return {"success": 0, "failed": 0}
            refresh = True
            _executing_groups.add(group_id)
            status = SCHEDULE_MISSED
            try:
                result = await _execute_group_locked(group_id, notify=notify, plan=plan)
                if result["success"] or result["failed"]:
                    status = SCHEDULE_EXECUTED
                return result
            finally:
                try:
                    if plan is not None:
                        await mark_schedule_finished(plan, status=status)
                finally:
                    _executing_groups.discard(group_id)
    finally:
        if refresh:
            await _refresh_after_run(group_id)
