"""Push pool state management: CRUD, batch lifecycle, and record queries."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..database import SessionLocal, begin_sqlite_write
from ..scheduling import ScheduleError, occurrence_expired, schedule_window
from .push_lock import get_cycle_lock as _lock
from .redaction import redact_text
from .push_outbox import enqueue as enqueue_outbox, make_idempotency_key
from .push_time import cycle_id_for, module_due
from ..timeutils import utcnow
from ..models import (
    GROUP_TYPE_EXECUTION,
    Module,
    ModuleGroup,
    ModuleGroupMember,
    ModuleGroupSchedule,
    ModuleSchedule,
    PushBatch,
    PushPool,
    PushRecord,
)
from .schedules import (
    SCHEDULE_CANCELLED,
    SCHEDULE_PENDING,
    SCHEDULE_RUNNING,
    SCHEDULE_EXECUTED,
)

logger = logging.getLogger(__name__)


class BatchStatus(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    TIMEOUT = "timeout"
    NOOP = "noop"
    EXPIRED = "expired"


class InvalidStateTransitionError(ValueError):
    pass


_ALLOWED = {
    BatchStatus.PENDING: {BatchStatus.SENT, BatchStatus.FAILED, BatchStatus.NOOP, BatchStatus.TIMEOUT, BatchStatus.EXPIRED},
    BatchStatus.FAILED: {BatchStatus.TIMEOUT, BatchStatus.EXPIRED, BatchStatus.NOOP},
    BatchStatus.SENT: set(),
    BatchStatus.TIMEOUT: set(),
    BatchStatus.NOOP: {BatchStatus.PENDING},
    BatchStatus.EXPIRED: set(),
}


def set_batch_status(batch: PushBatch, target: BatchStatus) -> None:
    """The only legal batch status write path."""
    batch.status = transition(batch.status, target).value


def transition(current: str | BatchStatus, target: BatchStatus) -> BatchStatus:
    current_status = BatchStatus(current)
    if target not in _ALLOWED[current_status]:
        raise InvalidStateTransitionError(f"illegal transition: {current_status} -> {target}")
    return target


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

POOL_PENDING = "pending"
POOL_SUCCESS = "success"
POOL_FAILED = "failed"
POOL_SKIPPED = "skipped"
POOL_TIMEOUT = "timeout"

BATCH_PENDING = "pending"
BATCH_SENT = "sent"
BATCH_FAILED = "failed"
BATCH_TIMEOUT = "timeout"
BATCH_NOOP = "noop"
BATCH_EXPIRED = "expired"


async def _counts(db: AsyncSession, cycle_id: str) -> dict[str, int]:
    rows = (
        await db.execute(
            select(PushPool.status, func.count())
            .where(PushPool.cycle_id == cycle_id)
            .group_by(PushPool.status)
        )
    ).all()
    mapping = {str(row[0]): int(row[1]) for row in rows}
    return {
        "success": mapping.get(POOL_SUCCESS, 0),
        "failed": mapping.get(POOL_FAILED, 0),
        "skipped": mapping.get(POOL_SKIPPED, 0),
        "timeout": mapping.get(POOL_TIMEOUT, 0),
        "pending": mapping.get(POOL_PENDING, 0),
    }


async def _execution_group_member_ids(db: AsyncSession) -> set[int]:
    return set(
        (
            await db.execute(
                select(ModuleGroupMember.module_id)
                .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
                .where(ModuleGroup.type == GROUP_TYPE_EXECUTION)
            )
        ).scalars()
    )


@dataclass(frozen=True)
class _GroupPlans:
    members: list[tuple[ModuleGroup, list[Module]]]
    starts: dict[int, datetime]
    unplanned: set[int]


@dataclass(frozen=True)
class DailyPlans:
    modules: list[Module]
    starts: dict[int, datetime]
    groups: _GroupPlans


def _awaiting_plan(group: ModuleGroup, day: date, now: datetime) -> bool:
    """A missing, still possible occurrence is different from an explicit cancellation."""
    tz = settings.timezone_info
    if day != now.astimezone(tz).date() or not _group_due(group, day):
        return False
    try:
        start, end = schedule_window(day, group.start_time, group.end_time, tz)
    except ScheduleError:
        return False
    if start == end:
        return not occurrence_expired(day, start, now, tz)
    return now < end


def _group_plan_query(day: date):
    return (
        select(ModuleGroup, ModuleGroupSchedule.status, ModuleGroupSchedule.scheduled_at)
        .outerjoin(ModuleGroupSchedule, (ModuleGroupSchedule.group_id == ModuleGroup.id)
                   & (ModuleGroupSchedule.period_start == day))
        .where(ModuleGroup.type == GROUP_TYPE_EXECUTION, ModuleGroup.push_unified.is_(True))
    )


async def awaiting_group_plans(db: AsyncSession, cycle_id: str) -> bool:
    """Recheck the calendar under the delivery transaction, including newly added groups."""
    day, now = date.fromisoformat(cycle_id), utcnow()
    if now.astimezone(settings.timezone_info).date() != day:
        return False
    missing = _group_plan_query(day).where(
        ModuleGroupSchedule.id.is_(None),
        select(ModuleGroupMember.id).where(ModuleGroupMember.group_id == ModuleGroup.id).exists(),
    )
    return any(_awaiting_plan(group, day, now) for group in await db.scalars(missing))

async def has_running_group(
    db: AsyncSession, cycle_id: str, group_ids: set[int] | None = None,
) -> bool:
    query = (
        select(ModuleGroupSchedule.id)
        .join(ModuleGroup, ModuleGroup.id == ModuleGroupSchedule.group_id)
        .where(
            ModuleGroupSchedule.period_start == date.fromisoformat(cycle_id),
            ModuleGroupSchedule.status == SCHEDULE_RUNNING,
            ModuleGroup.type == GROUP_TYPE_EXECUTION,
            ModuleGroup.push_unified.is_(True),
        )
    )
    if group_ids is not None:
        query = query.where(ModuleGroupSchedule.group_id.in_(group_ids))
    return await db.scalar(query.limit(1)) is not None


async def _group_plans(db: AsyncSession, day: date, cycle_id: str | None = None) -> _GroupPlans:
    now = utcnow()
    plans = await db.execute(_group_plan_query(day).order_by(ModuleGroup.id))
    candidates: dict[int, ModuleGroup] = {}
    starts: dict[int, datetime] = {}
    unplanned: set[int] = set()
    completed: set[int] | None = None
    for group, status, scheduled_at in plans:
        if status is None:
            # Deadline-only reads do not create placeholders for another cycle.
            if cycle_id is None or not _awaiting_plan(group, day, now):
                continue
            unplanned.add(group.id)
        elif status == SCHEDULE_RUNNING or (
            status == SCHEDULE_PENDING
            and not occurrence_expired(day, scheduled_at, now, settings.timezone_info)
        ):
            starts[group.id] = scheduled_at
        elif status == SCHEDULE_EXECUTED and cycle_id is not None:
            if completed is None:
                completed = set(await db.scalars(select(PushPool.group_id).where(
                    PushPool.cycle_id == cycle_id, PushPool.group_id.is_not(None),
                )))
            if group.id not in completed:
                continue
        else:
            continue
        candidates[group.id] = group
    ordered: dict[int, list[Module]] = {}
    ids = list(candidates)
    for offset in range(0, len(ids), 500):
        rows = await db.execute(
            select(ModuleGroupMember.group_id, Module)
            .join(Module, Module.id == ModuleGroupMember.module_id)
            .where(ModuleGroupMember.group_id.in_(ids[offset:offset + 500]))
            .order_by(ModuleGroupMember.group_id, ModuleGroupMember.position, ModuleGroupMember.id)
        )
        for group_id, module in rows:
            ordered.setdefault(group_id, []).append(module)
    members = [(candidates[gid], items) for gid, items in ordered.items()]
    return _GroupPlans(members, starts, unplanned.intersection(ordered))


async def _load_expected_groups(
    db: AsyncSession, day: date, cycle_id: str | None = None,
) -> list[tuple[ModuleGroup, list[Module]]]:
    return (await _group_plans(db, day, cycle_id)).members


async def _daily_plans(db: AsyncSession, day: date, cycle_id: str) -> DailyPlans:
    managed = (select(ModuleGroupMember.module_id)
               .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
               .where(ModuleGroup.type == GROUP_TYPE_EXECUTION))
    rows = await db.execute(
        select(Module, ModuleSchedule.status, ModuleSchedule.scheduled_at)
        .outerjoin(ModuleSchedule, (ModuleSchedule.module_id == Module.id)
                   & (ModuleSchedule.period_start == day))
        .where(Module.enabled.is_(True), Module.load_error.is_(None),
               Module.push_unified.is_(True), Module.id.not_in(managed))
        .order_by(Module.id)
    )
    modules = []
    starts = {}
    for module, status, scheduled_at in rows:
        modules.append(module)
        if (scheduled_at is not None and status != SCHEDULE_CANCELLED
                and scheduled_at.astimezone(settings.timezone_info).date() == day):
            starts[module.id] = scheduled_at
    return DailyPlans(modules, starts, await _group_plans(db, day, cycle_id))

def _group_due(group: ModuleGroup, day: date) -> bool:
    from ..scheduling import period_start_for

    try:
        return period_start_for(
            group.repeat_cycle or "daily", day, group.repeat_sub_value or ""
        ) == day
    except ScheduleError:
        return True


async def _rehome_group_placeholders(
    db: AsyncSession,
    rows: list[PushPool],
    expected_ids: set[int],
    group_members: dict[int, set[int]],
) -> None:
    """Move group FK placeholders when their borrowed member becomes standalone."""
    for row in rows:
        if row.group_id is None or row.group_id not in group_members:
            continue
        if row.module_id in group_members[row.group_id]:
            continue
        replacement = next(
            (
                member_id
                for member_id in group_members[row.group_id]
                if member_id not in expected_ids
            ),
            None,
        )
        if replacement is None:
            await db.delete(row)
        else:
            row.module_id = replacement
    await db.flush()


async def _sync_pool_rows(
    db: AsyncSession,
    modules: list[Module],
    groups: list[tuple[ModuleGroup, list[Module]]],
    cycle_id: str,
    day: date,
) -> None:
    """Create missing pool rows; group rows use a member id as FK placeholder."""
    existing = (
        (
            await db.execute(
                select(PushPool).where(PushPool.cycle_id == cycle_id)
            )
        )
        .scalars()
        .all()
    )
    expected_ids = {module.id for module in modules}
    expected_group_ids = {group.id for group, _ in groups}
    group_members = {
        group.id: {member.id for member in members}
        for group, members in groups
    }
    for row in existing:
        if row.group_id is not None:
            if row.group_id not in expected_group_ids:
                await db.delete(row)
        elif row.module_id not in expected_ids:
            await db.delete(row)
    # A group row borrows a member module_id only as an FK placeholder. If
    # that member leaves the group and becomes a standalone unified module,
    # move the placeholder before adding the module's own row (unique key!).
    await db.flush()
    await _rehome_group_placeholders(db, existing, expected_ids, group_members)
    by_module = {
        row.module_id: row
        for row in existing
        if row.group_id is None and row.module_id in expected_ids
    }
    for module in modules:
        due, reason = module_due(module, day)
        if module.id in by_module:
            row = by_module[module.id]
            row.module_name = module.name
            row.module_key = module.key
            if row.status in {POOL_PENDING, POOL_SKIPPED}:
                row.status = POOL_PENDING if due else POOL_SKIPPED
                row.message = row.details = None if due else reason
            continue
        db.add(
            PushPool(
                cycle_id=cycle_id,
                module_id=module.id,
                module_key=module.key,
                module_name=module.name,
                status=POOL_PENDING if due else POOL_SKIPPED,
                trigger="schedule",
                message=None if due else reason,
                details=None if due else reason,
            )
        )
    by_group = {
        row.group_id: row for row in existing if row.group_id is not None
    }
    for group, members in groups:
        if group.id in by_group:
            by_group[group.id].module_name = group.name
            continue
        due = _group_due(group, day)
        db.add(
            PushPool(
                cycle_id=cycle_id,
                module_id=members[0].id,
                group_id=group.id,
                module_key=f"group:{group.id}",
                module_name=group.name,
                status=POOL_PENDING if due else POOL_SKIPPED,
                trigger="schedule",
                message=None if due else "非执行日",
                details=None if due else "非执行日",
            )
        )


async def details_cleared(db: AsyncSession, cycle_id: str) -> bool:
    return await db.scalar(select(PushPool.id).where(PushPool.cycle_id == cycle_id).limit(1)) is None


async def _refresh_batch_counts(db: AsyncSession, batch: PushBatch) -> None:
    """Publish the same transaction's pool totals, preserving completed snapshots."""
    await db.flush()
    if batch.status not in {BATCH_PENDING, BATCH_FAILED} or fallback_finished(batch):
        batch.details_cleared = await details_cleared(db, batch.cycle_id)
        return
    counts = await _counts(db, batch.cycle_id)
    total = sum(counts.values())
    if not total and batch.summary and (batch.status == BATCH_FAILED or batch.delivery_started_at is not None):
        batch.details_cleared = True
        return
    batch.details_cleared = not total
    batch.expected_count = total
    batch.success_count = counts["success"]
    batch.failed_count = counts["failed"]
    batch.skipped_count = counts["skipped"]
    batch.pending_count = counts["pending"]
    batch.timeout_count = counts["timeout"]


def plan_is_frozen(batch: PushBatch) -> bool:
    # An interrupted delivery still owns its original plan until it is reclaimed.
    return (
        batch.status in {BATCH_SENT, BATCH_TIMEOUT, BATCH_EXPIRED}
        or fallback_finished(batch) or batch.delivery_started_at is not None
    )


async def sync_expected(
    db: AsyncSession, cycle_id: str, *, planning: bool = False, existing_only: bool = False,
) -> PushBatch | None:
    batch, _ = await sync_daily_plans(db, cycle_id, planning=planning, existing_only=existing_only)
    return batch


async def sync_daily_plans(
    db: AsyncSession, cycle_id: str, *, planning: bool = False, existing_only: bool = False,
) -> tuple[PushBatch | None, DailyPlans | None]:
    """Return the same transaction's ordered plans for deadline calculation."""
    # A SELECT alone does not start a real sqlite3 transaction in legacy mode.
    await begin_sqlite_write(db)
    day = date.fromisoformat(cycle_id)
    batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle_id))
    if batch is None and existing_only:
        return None, None
    if batch is not None and plan_is_frozen(batch):
        return batch, None
    plans = await _daily_plans(db, day, cycle_id)
    modules, groups = plans.modules, plans.groups.members
    if batch is not None and batch.status == BATCH_NOOP:
        if not planning or not (groups or any(module_due(item, day)[0] for item in modules)):
            return batch, plans
        set_batch_status(batch, BatchStatus.PENDING)
        batch.details_cleared = False
        batch.summary = None
        batch.timeout_attempted_at = None
    if not modules and not groups:
        if batch is None:
            return None, plans
        if planning:
            if batch.status == BATCH_FAILED:
                await _mark_noop(db, batch, [])
                batch.summary = f"预期项已清空，批次无需推送 cycle={cycle_id}"
                return batch, plans
            await db.execute(delete(PushPool).where(PushPool.cycle_id == cycle_id))
            await db.delete(batch)
            return None, plans
        if not existing_only:
            return None, plans
    if batch is None:
        batch = PushBatch(cycle_id=cycle_id, status=BATCH_PENDING)
        db.add(batch)
    if not batch.idempotency_key:
        batch.idempotency_key = f"unified:{cycle_id}"
    await _sync_pool_rows(db, modules, groups, cycle_id, day)
    await _refresh_batch_counts(db, batch)
    return batch, plans


async def sync_changed_expectations(db: AsyncSession) -> None:
    """Refresh existing counts and invalidate stale callbacks until jobs are rebuilt."""
    cycle = cycle_id_for()
    if await db.scalar(select(PushBatch.id).where(PushBatch.cycle_id == cycle)) is None:
        return
    await db.flush()
    batch = await sync_expected(db, cycle, existing_only=True)
    if batch is not None and batch.status == BATCH_PENDING and not plan_is_frozen(batch):
        batch.trigger_at = None
        batch.timeout_at = None


async def invalidate_report_time(db: AsyncSession, cycle_id: str) -> None:
    """Fence a queued old callback in the transaction replacing its execution plan."""
    await db.execute(
        update(PushBatch).where(
            PushBatch.cycle_id == cycle_id, PushBatch.status == BATCH_PENDING,
            PushBatch.delivery_started_at.is_(None),
        ).values(trigger_at=None, timeout_at=None)
    )


async def ensure_batch(cycle_id: str | None = None) -> PushBatch | None:
    """Create the expected set (enabled + unified) and pre-generate skips."""
    cycle_id = cycle_id or cycle_id_for()
    async with _lock(cycle_id), SessionLocal.begin() as db:
        return await sync_expected(db, cycle_id)


async def _upsert_pool_result(
    db: AsyncSession,
    *,
    module: Module,
    cycle_id: str,
    status: str,
    message: str,
    details: str,
    trigger: str,
    delivery_started_at: datetime | None = None,
) -> None:
    """Insert or overwrite the single pool row for this module and cycle."""
    row = await db.scalar(
        select(PushPool).where(
            PushPool.cycle_id == cycle_id,
            PushPool.module_id == module.id,
        )
    )
    final_status = POOL_SUCCESS if status == "success" else POOL_FAILED
    note = redact_text(message or "")
    if row is None:
        row = PushPool(
            cycle_id=cycle_id,
            module_id=module.id,
            module_key=module.key,
            module_name=module.name,
        )
        db.add(row)
    row.owner_created_at = module.created_at
    was_skipped = row.status == POOL_SKIPPED
    row.status = final_status
    row.trigger = trigger
    row.message = (
        f"手动补执行：{note}" if trigger == "manual" and was_skipped else note
    )
    row.details = redact_text(details or note)
    if delivery_started_at is not None:
        row.updated_at = max(utcnow(), delivery_started_at + timedelta(microseconds=1))
    if trigger == "manual" and was_skipped:
        row.manual_override = True


async def _mark_noop(
    db: AsyncSession, batch: PushBatch, rows: list[PushPool]
) -> dict[str, object]:
    """All expected modules skipped: terminal no-op, no third-party call."""
    set_batch_status(batch, BatchStatus.NOOP)
    batch.expected_count = len(rows)
    batch.timeout_count = 0
    batch.success_count = 0
    batch.failed_count = 0
    batch.skipped_count = len(rows)
    batch.pending_count = 0
    batch.summary = f"全 skip 批次 cycle={batch.cycle_id} skipped={len(rows)}"
    batch.details_cleared = True
    await db.execute(delete(PushPool).where(PushPool.cycle_id == batch.cycle_id))
    return {"cycle_id": batch.cycle_id, "skipped": len(rows)}


@dataclass
class SupplementInfo:
    owner_created_at: datetime
    module_id: int
    module_key: str
    module_name: str


@dataclass
class ApplyOrProbeResult:
    applied: bool
    reject_reason: str | None = None
    supplement: SupplementInfo | None = None


async def apply_or_probe(
    db: AsyncSession,
    cycle_id: str,
    module_id: int,
    result_data: dict[str, object],
) -> ApplyOrProbeResult:
    await begin_sqlite_write(db)
    module = await db.get(Module, module_id)
    # On PostgreSQL a finalizer and a late writer must observe each other's commit.
    batch = await db.scalar(
        select(PushBatch).where(PushBatch.cycle_id == cycle_id).with_for_update()
    )
    if module is None or batch is None or not module.push_unified:
        return ApplyOrProbeResult(False, "not_unified")
    created = result_data.get("owner_created_at")
    if created is not None and module.created_at != created:
        return ApplyOrProbeResult(False, "owner_changed")
    if batch.status in {BATCH_PENDING, BATCH_FAILED, BATCH_NOOP} and (not module.enabled or module.load_error is not None):
        return ApplyOrProbeResult(False, "not_unified")
    if await db.scalar(
        select(ModuleGroupMember.id)
        .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
        .where(
            ModuleGroup.type == GROUP_TYPE_EXECUTION,
            ModuleGroupMember.module_id == module_id,
        )
    ):
        return ApplyOrProbeResult(False, "not_unified")
    if fallback_finished(batch):
        return ApplyOrProbeResult(False, "fallback_failed")
    if batch.status == BATCH_NOOP:
        set_batch_status(batch, BatchStatus.PENDING)
        batch.details_cleared = False
        # A late result reopens the batch; make it immediately eligible for
        # the next sweep instead of keeping the old (already passed) trigger.
        batch.trigger_at = utcnow()
        batch.timeout_at = None
    if batch.status in {BATCH_SENT, BATCH_TIMEOUT, BATCH_EXPIRED}:
        reason = "expired" if batch.status == BATCH_EXPIRED else "terminal"
        supplement = None
        if reason != "expired":
            supplement = SupplementInfo(module.created_at, module.id, module.key, module.name)
        await db.rollback()
        return ApplyOrProbeResult(False, reason, supplement)
    await _upsert_pool_result(
        db, module=module, cycle_id=cycle_id,
        status=str(result_data.get("status", "failed")),
        message=str(result_data.get("message", "")),
        details=str(result_data.get("details", "")),
        trigger=str(result_data.get("trigger", "schedule")),
        delivery_started_at=batch.delivery_started_at,
    )
    await _refresh_batch_counts(db, batch)
    await db.commit()
    return ApplyOrProbeResult(True)


async def _execution_deadlines(
    db: AsyncSession, jobs: list[tuple[datetime, list[Module]]], cutoff: datetime,
) -> list[datetime]:
    """Resolve the owner once per snapshot, then sum each serial budget in order."""
    from ..crypto import EncryptionContext
    from .module_query_service import _safe_account_count
    from .ownership import owner_user_id
    from .push_plan import serial_deadline

    owner = None
    deadlines = []
    for base, members in jobs:
        budgets: list[tuple[int, int]] = []
        for module in members:
            count = 1
            if module.multi_account and module.accounts_encrypted:
                if owner is None:
                    owner = await owner_user_id(db)
                context = EncryptionContext(user_id=owner, module_key=module.key, account_index=-1)
                count = max(1, await asyncio.to_thread(_safe_account_count, module, context))
            limit = module.execution_timeout_seconds
            budgets.append((300 if limit is None else limit, count))
        deadlines.append(serial_deadline(base, budgets, settings.account_interval_max_seconds, cutoff))
    return deadlines


def _group_jobs(groups: _GroupPlans, day: date) -> list[tuple[datetime, list[Module]]]:
    return [(groups.starts[g.id], members) for g, members in groups.members
            if g.id in groups.starts and _group_due(g, day)]


async def _group_deadlines(
    db: AsyncSession, cycle_id: str, day: date, *_legacy_helpers: object,
    cutoff: datetime | None = None,
) -> tuple[set[int], list[datetime]]:
    from .push import load_unified_settings
    from .push_plan import configured_timeout_at

    if cutoff is None:
        cutoff = configured_timeout_at(cycle_id, await load_unified_settings(db))
    jobs = _group_jobs(await _group_plans(db, day), day)
    return await _execution_group_member_ids(db), await _execution_deadlines(db, jobs, cutoff)


async def scheduled_deadlines(
    db: AsyncSession, cycle_id: str, timeout_settings: dict[str, object],
    plans: DailyPlans | None = None,
) -> list[datetime]:
    from .push_plan import configured_timeout_at

    day = date.fromisoformat(cycle_id)
    cutoff = configured_timeout_at(cycle_id, timeout_settings)
    if plans is None:
        plans = await _daily_plans(db, day, cycle_id)
    jobs = [(plans.starts[m.id], [m]) for m in plans.modules
            if m.id in plans.starts and module_due(m, day)[0]]
    jobs.extend(_group_jobs(plans.groups, day))
    return await _execution_deadlines(db, jobs, cutoff)

async def get_scheduled_deadlines(cycle_id: str) -> list[datetime]:
    from .push import load_unified_settings

    async with SessionLocal() as db:
        return await scheduled_deadlines(db, cycle_id, await load_unified_settings(db))


def _is_stale_claim(value: datetime | None, now: datetime) -> bool:
    if value is None:
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    attempts = max(1, int(settings.push_retry_attempts))
    # Each outer attempt allows two requests, each with separate connect,
    # write and read timeouts. Also cover both layers of retry delays.
    request = settings.push_connect_timeout_seconds + 2 * settings.push_http_timeout_seconds
    lease = (
        (2 * request + settings.push_request_retry_seconds) * attempts
        + settings.push_retry_base_seconds * (2 ** (attempts - 1) - 1)
        + 120
    )
    return (now - value).total_seconds() > lease


def has_active_delivery(batch: PushBatch, now: datetime) -> bool:
    return batch.delivery_started_at is not None and not _is_stale_claim(batch.delivery_started_at, now)


def fallback_finished(batch: PushBatch) -> bool:
    """The attempt timestamp survives finalization, the shared lease does not."""
    return (
        batch.status == BATCH_FAILED
        and batch.timeout_attempted_at is not None
        and batch.delivery_started_at is None
    )


def can_deliver(batch: PushBatch, now: datetime, *, timeout: bool) -> bool:
    if has_active_delivery(batch, now) or fallback_finished(batch):
        return False
    if timeout:
        return (
            batch.status in {BATCH_PENDING, BATCH_FAILED}
            and batch.timeout_at is not None and now >= batch.timeout_at
        )
    return (
        batch.status == BATCH_PENDING
        and batch.timeout_attempted_at is None
        and (batch.trigger_at is None or now >= batch.trigger_at)
    )


async def _close_old_batch(
    db: AsyncSession, batch: PushBatch,
) -> dict[str, object]:
    """Write the transition, the audit event and the pool deletion together."""
    cycle = batch.cycle_id
    target = BatchStatus.EXPIRED
    reason = "cross_day_failed"
    skipped = 0
    await _refresh_batch_counts(db, batch)
    if batch.status == BATCH_PENDING:
        skipped = batch.skipped_count
        if batch.expected_count == skipped:
            target = BatchStatus.NOOP
            reason = "cross_day_pending_skip"
        else:
            reason = "cross_day_pending_active"
    set_batch_status(batch, target)
    batch.delivery_started_at = None
    batch.delivery_claim_token = None
    batch.details_cleared = True
    kind = target.value
    enqueue_outbox(
        db, idempotency_key=make_idempotency_key(f"outbox-{kind}", cycle, reason),
        kind=kind, batch_id=batch.id, message=f"历史批次 {cycle} 清理为 {kind}: {reason}",
    )
    await db.execute(delete(PushPool).where(PushPool.cycle_id == cycle))
    await db.commit()
    return {"cycle_id": cycle, "kind": kind, "skipped": skipped}


# A restart may miss the planned wakeup. Retain a cross-midnight primary for
# one day after its own deadline, never borrowing the new day's fallback.
_CROSS_DAY_RECOVERY = timedelta(days=1)


def cross_day_window(batch: PushBatch, now: datetime) -> bool:
    trigger = batch.trigger_at
    return (
        batch.status == BATCH_PENDING and trigger is not None
        and trigger.astimezone(settings.timezone_info).date().isoformat() > batch.cycle_id
        and now < trigger + _CROSS_DAY_RECOVERY
    )


async def sweep_candidates(db: AsyncSession, today: str, now: datetime) -> list[PushBatch]:
    candidates = await db.scalars(select(PushBatch).where(or_(
        and_(PushBatch.cycle_id == today, PushBatch.status.in_((BATCH_PENDING, BATCH_FAILED))),
        and_(PushBatch.cycle_id < today, PushBatch.status == BATCH_PENDING,
             PushBatch.trigger_at > now - _CROSS_DAY_RECOVERY),
    )))
    return [b for b in candidates if b.cycle_id == today or cross_day_window(b, now)]


async def _restore_running_deadline(db: AsyncSession, batch: PushBatch, now: datetime) -> bool:
    """Recover an invalidated plan only for pending rows with a running occurrence."""
    if batch.delivery_started_at is not None:
        return False
    day = date.fromisoformat(batch.cycle_id)
    running = await db.execute(
        select(ModuleSchedule.scheduled_at, Module)
        .join(Module, Module.id == ModuleSchedule.module_id)
        .join(PushPool, PushPool.module_id == Module.id)
        .where(ModuleSchedule.period_start == day, ModuleSchedule.status == SCHEDULE_RUNNING,
               PushPool.cycle_id == batch.cycle_id, PushPool.group_id.is_(None),
               PushPool.status == POOL_PENDING)
    )
    jobs = [(at, [module]) for at, module in running if at.astimezone(settings.timezone_info).date() == day]
    if not jobs:
        return False
    # The configured cutoff lies in the original business day. Only an actual
    # execution budget extending beyond midnight can keep this batch open.
    day_start = datetime.combine(day, datetime.min.time(), tzinfo=settings.timezone_info)
    deadline = max(await _execution_deadlines(db, jobs, day_start))
    if deadline.astimezone(settings.timezone_info).date() <= day or now >= deadline + _CROSS_DAY_RECOVERY:
        return False
    batch.trigger_at = deadline
    batch.timeout_at = None
    await db.commit()
    return True


async def _cleanup_old_batches(today: str, status: str) -> list[dict[str, object]]:
    async with SessionLocal() as db:
        cycles = list(await db.scalars(select(PushBatch.cycle_id).where(
            PushBatch.cycle_id < today, PushBatch.status == status,
        )))
    events = []
    for cycle in cycles:
        # Never retain a read transaction while waiting for a result writer.
        async with _lock(cycle), SessionLocal() as db:
            batch = await db.scalar(select(PushBatch).where(
                PushBatch.cycle_id == cycle, PushBatch.status == status,
            ))
            if batch is None or await has_running_group(db, cycle):
                continue
            now = utcnow()
            if has_active_delivery(batch, now) or cross_day_window(batch, now):
                continue
            if status == BATCH_PENDING and await _restore_running_deadline(db, batch, now):
                continue
            events.append(await _close_old_batch(db, batch))
    return events


async def get_due_and_expire_batches(
    *, expired_events: list[dict[str, object]] | None = None,
) -> list[tuple[PushBatch, bool]]:
    """Retain due cross-day primaries alongside the current business day."""
    today = cycle_id_for()
    expired = await _cleanup_old_batches(today, BATCH_FAILED)
    if expired_events is not None:
        expired_events.extend(expired)
    async with SessionLocal() as db:
        now = utcnow()
        batches = [b for b in await sweep_candidates(db, today, now)
                   if b.cycle_id == today or (b.trigger_at is not None and b.trigger_at <= now)]
        if not batches:
            return []
        candidate_ids = [batch.cycle_id for batch in batches]
        executing = set(
            (
                await db.execute(
                    select(PushPool.cycle_id)
                    .where(
                        PushPool.cycle_id.in_(candidate_ids),
                        PushPool.status != POOL_SKIPPED,
                    )
                    .distinct()
                )
            ).scalars()
        )
        return [(batch, batch.cycle_id not in executing) for batch in batches]


async def cleanup_cross_day_pending() -> list[dict[str, object]]:
    """Recheck each old batch under the same business-date lock as result delivery."""
    return await _cleanup_old_batches(cycle_id_for(), BATCH_PENDING)


async def list_batches(
    *, page: int, page_size: int, status: str | None = None
) -> tuple[list[PushBatch], int]:
    async with SessionLocal() as db:
        conditions = []
        if status:
            conditions.append(PushBatch.status == status)
        total = int(
            await db.scalar(
                select(func.count()).select_from(PushBatch).where(*conditions)
            )
            or 0
        )
        rows = (
            (
                await db.execute(
                    select(PushBatch)
                    .where(*conditions)
                    .order_by(PushBatch.created_at.desc(), PushBatch.id.desc())
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            )
            .scalars()
            .all()
        )
        return list(rows), total


async def list_records(
    *, page: int, page_size: int, kind: str | None = None, status: str | None = None
) -> tuple[list[PushRecord], int]:
    async with SessionLocal() as db:
        conditions = []
        if kind:
            conditions.append(PushRecord.kind == kind)
        if status:
            conditions.append(PushRecord.status == status)
        total = int(
            await db.scalar(
                select(func.count()).select_from(PushRecord).where(*conditions)
            )
            or 0
        )
        rows = (
            (
                await db.execute(
                    select(PushRecord)
                    .where(*conditions)
                    .order_by(PushRecord.created_at.desc(), PushRecord.id.desc())
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            )
            .scalars()
            .all()
        )
        return list(rows), total
