"""Random schedule generation and persistence.

This service owns the ModuleSchedule rows.  APScheduler registration lives in
``scheduler.py``; keeping date math and DB writes here keeps both pieces small
and testable.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..database import SessionLocal
from ..models import (
    GROUP_TYPE_EXECUTION, Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule, ModuleSchedule,
)
from ..scheduling import (
    GROUP_PLAN_TIME,
    SCHEDULE_MISFIRE_GRACE_SECONDS as SCHEDULE_MISFIRE_GRACE_SECONDS,
    ScheduleError,
    current_period_start,
    dispatch_periods,
    execution_day_status,
    midpoint_scheduled_at,
    occurrence_expired,
    period_start_for,
    random_scheduled_at,
    schedule_window,
    validate_schedule,
)
from ..timeutils import utcnow
from .lock_registry import KeyLockRegistry
from .push_lock import get_cycle_lock

logger = logging.getLogger(__name__)

SCHEDULE_PENDING = "pending"
SCHEDULE_FALLBACK = "fallback"
SCHEDULE_RUNNING = "running"
SCHEDULE_EXECUTED = "executed"
SCHEDULE_MISSED = "missed"
SCHEDULE_CANCELLED = "cancelled"

_schedule_locks = KeyLockRegistry[int](max_unlocked=256)
_group_plan_locks = KeyLockRegistry[int](max_unlocked=256)


def group_plan_lock(group_id: int) -> asyncio.Lock:
    """Held only for planning or a short plan write, never during member execution."""
    return _group_plan_locks.get(group_id)


def next_generation(previous: datetime) -> datetime:
    """Keep generations distinct even under a frozen or corrected clock."""
    return max(utcnow(), previous + timedelta(microseconds=1))


@dataclass(frozen=True)
class ScheduleIdentity:
    owner_id: int
    schedule_id: int
    period_start: date
    scheduled_at: datetime
    generated_at: datetime
    is_group: bool

    @classmethod
    def of(cls, row: ModuleSchedule | ModuleGroupSchedule) -> ScheduleIdentity:
        is_group = isinstance(row, ModuleGroupSchedule)
        owner_id = row.group_id if isinstance(row, ModuleGroupSchedule) else row.module_id
        return cls(owner_id, row.id, row.period_start, row.scheduled_at, row.generated_at, is_group)

    def is_due(self, now: datetime) -> bool:
        tz = settings.timezone_info
        return (
            self.period_start == self.scheduled_at.astimezone(tz).date() == now.astimezone(tz).date()
            and self.scheduled_at <= now.astimezone(timezone.utc)
            and not occurrence_expired(self.period_start, self.scheduled_at, now, tz)
        )

    def conditions(self) -> tuple:
        model = ModuleGroupSchedule if self.is_group else ModuleSchedule
        owner = ModuleGroupSchedule.group_id if self.is_group else ModuleSchedule.module_id
        return (
            model.id == self.schedule_id, owner == self.owner_id,
            model.period_start == self.period_start, model.scheduled_at == self.scheduled_at,
            model.generated_at == self.generated_at,
        )


def module_plan_lock(module_id: int) -> asyncio.Lock:
    return _schedule_locks.get(module_id)


# Kept for existing plan-lock users.
_lock_for = module_plan_lock


def _validate_module_schedule(module: Module) -> tuple[str, str, str, str]:
    return validate_schedule(
        module.start_time,
        module.end_time,
        module.repeat_cycle,
        module.repeat_sub_value,
    )


def _local_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(settings.timezone_info)


async def get_schedule_for_period(
    db: AsyncSession, module_id: int, period_start: date
) -> ModuleSchedule | None:
    return await db.scalar(
        select(ModuleSchedule).where(
            ModuleSchedule.module_id == module_id,
            ModuleSchedule.period_start == period_start,
        )
    )


def module_schedule_period(module: Module, now: datetime | None = None) -> date | None:
    """Single-item and catalog reads must use the same recurrence and local date."""
    try:
        _, _, cycle, sub_value = _validate_module_schedule(module)
        return period_start_for(cycle, _local_now(now).date(), sub_value)
    except ScheduleError:
        return None


async def current_schedule(
    db: AsyncSession, module: Module, now: datetime | None = None
) -> ModuleSchedule | None:
    period = module_schedule_period(module, now)
    if period is None:
        return None
    return await get_schedule_for_period(db, module.id, period)


def _new_schedule(
    module: Module,
    period: date,
    scheduled_at: datetime,
    *,
    status: str,
    source: str,
    fallback_used: bool = False,
    note: str | None = None,
) -> ModuleSchedule:
    return ModuleSchedule(
        module_id=module.id,
        period_start=period,
        scheduled_at=scheduled_at,
        status=status,
        source=source,
        fallback_used=fallback_used,
        generated_at=utcnow(),
        note=note,
    )


async def _settle_existing_schedule(
    db: AsyncSession,
    module: Module,
    row: ModuleSchedule,
    current_local: datetime,
    period: date,
    start_time: str,
    end_time: str,
) -> ModuleSchedule:
    if row.status in {SCHEDULE_EXECUTED, SCHEDULE_RUNNING, SCHEDULE_MISSED}:
        return row
    if row.status == SCHEDULE_CANCELLED:
        scheduled_at = random_scheduled_at(
            period, start_time, end_time, settings.timezone_info,
            now=current_local,
            min_lead_seconds=settings.schedule_min_lead_seconds,
        )
        if scheduled_at is None:
            return row
        row.scheduled_at = scheduled_at
        row.status = SCHEDULE_PENDING
        row.source = "auto"
        row.fallback_used = False
        row.generated_at = next_generation(row.generated_at)
        row.executed_at = None
        row.note = "配置变更后重新生成"
        await db.commit()
        await db.refresh(row)
        return row
    if row.status in {SCHEDULE_PENDING, SCHEDULE_FALLBACK}:
        if not occurrence_expired(period, row.scheduled_at, current_local, settings.timezone_info):
            return row
        row.status = SCHEDULE_MISSED
        row.note = "执行时间已过，未触发执行"
        await db.commit()
        await db.refresh(row)
    return row


async def _create_schedule_for_period(
    db: AsyncSession,
    module: Module,
    current_local: datetime,
    period: date,
    start_time: str,
    end_time: str,
) -> ModuleSchedule | None:
    scheduled_at = random_scheduled_at(
        period, start_time, end_time, settings.timezone_info,
        now=current_local,
        min_lead_seconds=settings.schedule_min_lead_seconds,
    )
    if scheduled_at is None:
        return None
    row = _new_schedule(
        module, period, scheduled_at,
        status=SCHEDULE_PENDING, source="auto",
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return await get_schedule_for_period(db, module.id, period)
    await db.refresh(row)
    return row


async def _ensure_current_locked(
    module_id: int,
    *,
    now: datetime | None = None,
    only_if_enabled: bool = True,
) -> ModuleSchedule | None:
    current_local = _local_now(now)
    async with SessionLocal() as db:
        module = await db.get(Module, module_id)
        if module is None:
            return None
        if await db.scalar(_managed_module_ids().where(ModuleGroupMember.module_id == module_id)) is not None:
            return None
        if only_if_enabled and (not module.enabled or module.load_error):
            return None
        try:
            start_time, end_time, cycle, sub_value = _validate_module_schedule(module)
        except ScheduleError as exc:
            logger.warning("模块 %s 的随机时间配置无效：%s", module.key, exc)
            return None
        row = None
        for period in dispatch_periods(
            current_local.date(), start_time, end_time, cycle, sub_value, time.min,
        ):
            row = await get_schedule_for_period(db, module_id, period)
            if row is not None:
                row = await _settle_existing_schedule(
                    db, module, row, current_local, period, start_time, end_time
                )
            else:
                row = await _create_schedule_for_period(
                    db, module, current_local, period, start_time, end_time
                )
            if row is not None and row.status in {SCHEDULE_PENDING, SCHEDULE_FALLBACK}:
                break
        return row


async def ensure_current_schedule(
    module_id: int,
    *,
    now: datetime | None = None,
    only_if_enabled: bool = True,
) -> ModuleSchedule | None:
    lock = module_plan_lock(module_id)
    async with lock:
        return await _ensure_current_locked(
            module_id, now=now, only_if_enabled=only_if_enabled
        )


async def regenerate_current_schedule(
    module_id: int, *, now: datetime | None = None
) -> ModuleSchedule:
    """Manually replace the current period's random time (before execution)."""
    lock = module_plan_lock(module_id)
    async with lock:
        current_local = _local_now(now)
        async with SessionLocal() as db:
            module = await db.get(Module, module_id)
            if module is None:
                raise ScheduleError("模块不存在")
            if not module.enabled or module.load_error:
                raise ScheduleError("请先启用模块并确保模块加载正常")
            if await db.scalar(_independent_modules().where(Module.id == module_id)) is None:
                raise ScheduleError("模块由执行分组统一调度，不能单独重新生成计划")
            try:
                start_time, end_time, cycle, sub_value = _validate_module_schedule(module)
            except ScheduleError as exc:
                raise ScheduleError(f"随机时间配置无效：{exc}") from exc

            period = period_start_for(cycle, current_local.date(), sub_value)
            if current_local.date() != period:
                raise ScheduleError("当前不是本周期执行日，无法重新生成")
            _start_dt, end_dt = schedule_window(
                period, start_time, end_time, settings.timezone_info
            )
            if start_time != end_time and current_local >= end_dt:
                raise ScheduleError("本期随机时间窗口已结束，无法重新生成")

            row = await get_schedule_for_period(db, module.id, period)
            if row is not None and row.status in {
                SCHEDULE_RUNNING,
                SCHEDULE_EXECUTED,
            }:
                raise ScheduleError("本期任务已执行或正在执行，不能重新生成")

            scheduled_at = random_scheduled_at(
                period,
                start_time,
                end_time,
                settings.timezone_info,
                now=current_local,
                min_lead_seconds=settings.schedule_min_lead_seconds,
            )
            if scheduled_at is None:
                raise ScheduleError("无法在剩余时间窗内生成新的执行时间")

            if row is None:
                row = _new_schedule(
                    module,
                    period,
                    scheduled_at,
                    status=SCHEDULE_PENDING,
                    source="manual",
                    note="手动重新生成",
                )
                db.add(row)
            else:
                row.scheduled_at = scheduled_at
                row.status = SCHEDULE_PENDING
                row.source = "manual"
                row.fallback_used = False
                row.generated_at = next_generation(row.generated_at)
                row.executed_at = None
                row.note = "手动重新生成"
            from .push_state import invalidate_report_time

            await invalidate_report_time(db, period.isoformat())
            await db.commit()
            await db.refresh(row)
            return row


async def apply_fallback(
    module_id: int, *, now: datetime | None = None
) -> tuple[ModuleSchedule | None, bool]:
    """Create a midpoint schedule if no schedule exists for the current period.

    Returns (schedule, created).  The caller is responsible for sending the
    "random schedule generation failed" notification when created is True.
    """
    lock = module_plan_lock(module_id)
    async with lock:
        current_local = _local_now(now)
        async with SessionLocal() as db:
            module = await db.get(Module, module_id)
            if module is None or not module.enabled or module.load_error:
                return None, False
            if await db.scalar(_independent_modules().where(Module.id == module_id)) is None:
                return None, False
            try:
                start_time, end_time, cycle, sub_value = _validate_module_schedule(module)
            except ScheduleError:
                return None, False

            period = period_start_for(cycle, current_local.date(), sub_value)
            if current_local.date() != period:
                return None, False
            fallback_at = midpoint_scheduled_at(
                period, start_time, end_time, settings.timezone_info
            )
            existing = await get_schedule_for_period(db, module.id, period)
            if existing is not None and existing.status != SCHEDULE_CANCELLED:
                return existing, False

            _start_dt, end_dt = schedule_window(
                period, start_time, end_time, settings.timezone_info
            )
            effective_at = fallback_at
            if start_time == end_time:
                if occurrence_expired(period, fallback_at, current_local, settings.timezone_info):
                    return existing, False
            elif current_local >= end_dt:
                return existing, False
            elif effective_at <= current_local:
                effective_at = current_local + timedelta(
                    seconds=max(1, settings.schedule_min_lead_seconds)
                )
                if effective_at > end_dt:
                    return existing, False

            if existing is None:
                row = _new_schedule(
                    module,
                    period,
                    effective_at.astimezone(timezone.utc),
                    status=SCHEDULE_FALLBACK,
                    source="fallback",
                    fallback_used=True,
                    note="随机时间生成失败，使用时间窗中点兜底",
                )
                db.add(row)
            else:
                row = existing
                row.scheduled_at = effective_at.astimezone(timezone.utc)
                row.status = SCHEDULE_FALLBACK
                row.source = "fallback"
                row.fallback_used = True
                row.generated_at = next_generation(row.generated_at)
                row.executed_at = None
                row.note = "随机时间生成失败，使用时间窗中点兜底"
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                return await get_schedule_for_period(db, module_id, period), False
            await db.refresh(row)
            return row, True


def _managed_module_ids():
    return (
        select(ModuleGroupMember.module_id)
        .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
        .where(ModuleGroup.type == GROUP_TYPE_EXECUTION)
    )


def _independent_modules():
    return select(Module.id).where(
        Module.enabled.is_(True), Module.load_error.is_(None), Module.id.not_in(_managed_module_ids()),
    )


async def owns_running_schedule(db: AsyncSession, plan: ScheduleIdentity) -> bool:
    """Recheck the claim under the launch lock after membership changes or deletion."""
    if plan.is_group:
        return False
    return await db.scalar(select(ModuleSchedule.id).where(
        *plan.conditions(), ModuleSchedule.status == SCHEDULE_RUNNING,
        ModuleSchedule.module_id.in_(_independent_modules()),
    )) is not None


async def _claim(plan: ScheduleIdentity, now: datetime | None) -> bool:
    model = ModuleGroupSchedule if plan.is_group else ModuleSchedule
    owner = ModuleGroup if plan.is_group else Module
    if plan.is_group:
        eligible = select(ModuleGroup.id).where(ModuleGroup.type == GROUP_TYPE_EXECUTION)
        owner_id = ModuleGroupSchedule.group_id
        available = [SCHEDULE_PENDING]
        lock = group_plan_lock(plan.owner_id)
    else:
        eligible = _independent_modules()
        owner_id = ModuleSchedule.module_id
        available = [SCHEDULE_PENDING, SCHEDULE_FALLBACK]
        lock = module_plan_lock(plan.owner_id)
    async with lock, SessionLocal() as db:
        recurrence = (await db.execute(
            select(owner.repeat_cycle, owner.repeat_sub_value).where(owner.id == plan.owner_id)
        )).one_or_none()
        if recurrence is None:
            return False
        cycle, sub = recurrence
        try:
            if not execution_day_status(cycle, plan.period_start, sub)[0]:
                return False
        except ScheduleError:
            return False
        eligible = eligible.where(owner.repeat_cycle == cycle, owner.repeat_sub_value == sub)
        if not plan.is_due(now or utcnow()):
            return False
        result = await db.execute(
            update(model).where(*plan.conditions(), model.status.in_(available), owner_id.in_(eligible))
            .values(status=SCHEDULE_RUNNING)
        )
        await db.commit()
        return result.rowcount == 1


async def claim_schedule_for_execution(plan: ScheduleIdentity, *, now: datetime | None = None) -> bool:
    return not plan.is_group and await _claim(plan, now)


async def claim_group_for_execution(plan: ScheduleIdentity, *, now: datetime | None = None) -> bool:
    if not plan.is_group:
        return False
    async with get_cycle_lock(plan.period_start.isoformat()):
        return await _claim(plan, now)


async def mark_schedule_finished(
    plan: ScheduleIdentity, *, status: str = SCHEDULE_EXECUTED, note: str | None = None,
) -> bool:
    if status not in {SCHEDULE_EXECUTED, SCHEDULE_MISSED}:
        raise ValueError("无效的计划终态")
    model = ModuleGroupSchedule if plan.is_group else ModuleSchedule
    statement = (
        update(model).where(*plan.conditions(), model.status == SCHEDULE_RUNNING)
        .values(status=status, executed_at=utcnow())
    )
    if note and not plan.is_group:
        statement = statement.values(note=note[:1000])
    async with SessionLocal() as db:
        result = await db.execute(statement)
        await db.commit()
        return result.rowcount == 1


async def ensure_group_schedule(
    db: AsyncSession, group: ModuleGroup, *, now: datetime | None = None,
) -> ModuleGroupSchedule | None:
    """Caller holds the group plan lock. Only pending occurrences can expire here."""
    local = _local_now(now)
    start, end, cycle, sub = validate_schedule(
        group.start_time, group.end_time, group.repeat_cycle, group.repeat_sub_value,
    )
    periods = dispatch_periods(local.date(), start, end, cycle, sub, GROUP_PLAN_TIME)
    plans = list(await db.scalars(select(ModuleGroupSchedule).where(
        ModuleGroupSchedule.group_id == group.id,
        (ModuleGroupSchedule.period_start.in_(periods))
        | (ModuleGroupSchedule.status == SCHEDULE_PENDING),
    )))
    existing = {row.period_start: row for row in plans}
    for row in plans:
        if row.status == SCHEDULE_PENDING and occurrence_expired(
            row.period_start, row.scheduled_at, local, settings.timezone_info,
        ):
            row.status = SCHEDULE_MISSED
    selected = None
    for period in periods:
        row = existing.get(period)
        if row is not None and row.status == SCHEDULE_PENDING:
            selected = row
            break
        if row is not None and row.status != SCHEDULE_CANCELLED:
            continue
        at = random_scheduled_at(
            period, start, end, settings.timezone_info, now=local,
            min_lead_seconds=settings.schedule_min_lead_seconds,
        )
        if at is None:
            continue
        if row is None:
            row = ModuleGroupSchedule(group_id=group.id, period_start=period, generated_at=utcnow())
            db.add(row)
        else:
            row.generated_at = next_generation(row.generated_at)
        row.scheduled_at = at
        row.status = SCHEDULE_PENDING
        row.executed_at = None
        selected = row
        break
    if db.dirty or db.new:
        await db.commit()
    return selected


async def cancel_current_pending(module_id: int, note: str = "配置变更") -> None:
    lock = module_plan_lock(module_id)
    async with lock:
        async with SessionLocal() as db:
            module = await db.get(Module, module_id)
            if module is None:
                return
            try:
                _start, _end, cycle, sub_value = _validate_module_schedule(module)
            except ScheduleError:
                return
            period = period_start_for(cycle, _local_now().date(), sub_value)
            row = await get_schedule_for_period(db, module_id, period)
            if row is not None and row.status in {
                SCHEDULE_PENDING,
                SCHEDULE_FALLBACK,
            }:
                row.status = SCHEDULE_CANCELLED
                row.note = note[:1000]
                await db.commit()


async def suspend_for_group(db: AsyncSession, module_id: int) -> None:
    """Under the plan lock, avoid taking SQLite's writer slot for a no-op."""
    pending = await db.scalar(select(ModuleSchedule.id).where(
        ModuleSchedule.module_id == module_id,
        ModuleSchedule.status.in_([SCHEDULE_PENDING, SCHEDULE_FALLBACK]),
    ).limit(1))
    if pending is not None:
        await _cancel_pending_in_session(db, module_id, "加入执行分组，独立计划已取消")


async def _cancel_pending_in_session(db: AsyncSession, module_id: int, note: str) -> int:
    """Cancel unclaimed plans in the caller's transaction, preserving running/history rows."""
    result = await db.execute(
        update(ModuleSchedule)
        .where(
            ModuleSchedule.module_id == module_id,
            ModuleSchedule.status.in_([SCHEDULE_PENDING, SCHEDULE_FALLBACK]),
        )
        .values(status=SCHEDULE_CANCELLED, note=note[:1000])
    )
    return result.rowcount


async def commit_module_settings(
    db: AsyncSession, module: Module, *, schedule_changed: bool = False,
) -> None:
    """Invalidate unclaimed plans in the same transaction as their setting change."""
    from .push_state import sync_changed_expectations

    if module.enabled and not schedule_changed:
        await sync_changed_expectations(db)
        await db.commit()
        return
    from .module_retries import cancel_retry

    async with module_plan_lock(module.id):
        if not module.enabled:
            await cancel_retry(db, module.id)
        note = "调度配置变更，旧计划已取消" if module.enabled else "模块已暂停"
        await _cancel_pending_in_session(db, module.id, note)
        await sync_changed_expectations(db)
        await db.commit()


async def cancel_pending_for_module(
    module_id: int, note: str = "调度配置变更，旧计划已取消"
) -> int:
    """Cancel all pending/fallback rows for a module (used on schedule edits)."""
    lock = module_plan_lock(module_id)
    async with lock:
        async with SessionLocal() as db:
            count = await _cancel_pending_in_session(db, module_id, note)
            if count:
                await db.commit()
            return count


async def mark_stale_running_schedules() -> int:
    """An interrupted plan must never be replayed on startup."""
    async with SessionLocal() as db:
        modules = await db.execute(
            update(ModuleSchedule).where(ModuleSchedule.status == SCHEDULE_RUNNING)
            .values(status=SCHEDULE_MISSED, note="服务重启，执行状态丢失")
        )
        groups = await db.execute(
            update(ModuleGroupSchedule).where(ModuleGroupSchedule.status == SCHEDULE_RUNNING)
            .values(status=SCHEDULE_MISSED)
        )
        await db.commit()
        return modules.rowcount + groups.rowcount


def schedule_to_dict(row: ModuleSchedule | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "id": row.id,
        "period_start": row.period_start,
        "scheduled_at": row.scheduled_at,
        "status": row.status,
        "source": row.source,
        "fallback_used": row.fallback_used,
        "generated_at": row.generated_at,
        "executed_at": row.executed_at,
        "note": row.note,
    }


async def current_period_date(module: Module, now: datetime | None = None) -> date:
    return current_period_start(
        module.repeat_cycle or "daily",
        settings.timezone_info,
        now,
        module.repeat_sub_value,
    )
