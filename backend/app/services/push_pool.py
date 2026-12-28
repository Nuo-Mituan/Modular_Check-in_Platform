"""Facade for unified-push public API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .push_delivery import (
    FLUSH_MAIN,
    FLUSH_TIMEOUT,
    _flush_result,
    _supplement_after_flush,
    flush_batch,
    flush_due_batches,
    maybe_flush_batch,
)
from .push_plan import (
    _timeout_at_for_cycle,
    business_date,
    configure_daily_batch as _configure_daily_batch,
    cycle_id_for,
    latest_trigger,
)
from ..database import SessionLocal, begin_sqlite_write
from ..models import PushBatch, PushPool
from .push import load_unified_settings
from .push_outbox import enqueue as enqueue_outbox, make_idempotency_key
from .push_lock import get_cycle_lock as _lock
from .push_state import (
    BATCH_EXPIRED,
    BATCH_FAILED,
    BATCH_NOOP,
    BATCH_PENDING,
    BATCH_SENT,
    BATCH_TIMEOUT,
    POOL_FAILED,
    POOL_PENDING,
    POOL_SKIPPED,
    POOL_SUCCESS,
    POOL_TIMEOUT,
    _refresh_batch_counts,
    fallback_finished,
    plan_is_frozen,
    ensure_batch,
    get_scheduled_deadlines,
    list_batches,
    scheduled_deadlines,
    sync_expected,
    apply_or_probe,
    list_records,
)


logger = logging.getLogger(__name__)


async def _remove_unified_job(cycle_id: str) -> None:
    from .scheduler import scheduler_service

    scheduler_service.remove_unified_main_job(cycle_id)


async def calculate_unified_trigger_at(cycle_id: str) -> datetime | None:
    deadlines = await get_scheduled_deadlines(cycle_id)
    return latest_trigger(deadlines)


async def configure_daily_batch(cycle_id: str | None = None) -> PushBatch | None:
    """Publish one consistent set of expectations and deadlines before replacing jobs."""
    cycle_id = cycle_id or cycle_id_for()
    async with _lock(cycle_id):
        async with SessionLocal.begin() as db:
            batch = await sync_expected(db, cycle_id, planning=True)
            if (batch is not None and batch.status in {BATCH_PENDING, BATCH_FAILED}
                    and not plan_is_frozen(batch)):
                settings_data = await load_unified_settings(db)
                times = await scheduled_deadlines(db, cycle_id, settings_data)
                if batch.status == BATCH_PENDING and not batch.pending_count and (
                    batch.success_count or batch.failed_count
                ):
                    # Restart or a membership edit may leave all results ready.
                    times = [datetime.now(timezone.utc)]
                if batch.status == BATCH_FAILED and batch.trigger_at is not None:
                    # The primary already ran. Settings may still move its fallback.
                    times = [batch.trigger_at]
                plan = _configure_daily_batch(cycle_id, times, settings_data)
                batch.trigger_at = plan["trigger_at"]
                batch.timeout_at = plan["timeout_at"]
        await _remove_unified_job(cycle_id)
        return batch


async def _flush_early_if_complete(cycle_id: str, *, defer: bool = False) -> None:
    """Flush as soon as every expected module has a terminal pool result."""
    async with _lock(cycle_id), SessionLocal.begin() as db:
        eligible = update(PushBatch).where(
            PushBatch.cycle_id == cycle_id, PushBatch.status == BATCH_PENDING,
            PushBatch.delivery_started_at.is_(None), PushBatch.expected_count > 0,
            ~select(PushPool.id).where(
                PushPool.cycle_id == cycle_id, PushPool.status == POOL_PENDING,
            ).exists(),
        )
        if defer:
            eligible = eligible.where(PushBatch.trigger_at.is_(None))
        ready = await db.scalar(eligible.values(trigger_at=datetime.now(timezone.utc)).returning(PushBatch.id))
    if ready is not None and not defer:
        await _flush_result(cycle_id, FLUSH_MAIN, wait_for_retries=True, selection="early")


async def record_unified_result(
    module_id: int,
    *,
    status: str,
    message: str,
    details: str,
    trigger: str,
    cycle_id: str | None = None,
    defer_early: bool = False,
) -> None:
    cycle_id = cycle_id or cycle_id_for()
    batch = await ensure_batch(cycle_id)
    if batch is None:
        return
    async with _lock(cycle_id):
        async with SessionLocal() as db:
            decision = await apply_or_probe(
                db,
                cycle_id,
                module_id,
                {
                    "status": status,
                    "message": message,
                    "details": details,
                    "trigger": trigger,
                },
            )
    if not decision.applied:
        if decision.reject_reason == "expired":
            logger.warning("拒绝过期批次迟到结果 cycle=%s module=%s", cycle_id, module_id)
            return
        if decision.supplement is not None and trigger == "schedule":
            handled = await _supplement_after_flush(
                decision.supplement.module_id,
                decision.supplement.module_key,
                decision.supplement.module_name,
                cycle_id,
                trigger,
                status,
                message,
            )
            if not handled:
                logger.warning(
                    "迟到结果未补发 cycle=%s module=%s reason=supplement_not_handled",
                    cycle_id,
                    decision.supplement.module_id,
                )
                async with SessionLocal() as outbox_db:
                    enqueue_outbox(
                        outbox_db,
                        idempotency_key=make_idempotency_key(
                            "supplement_unhandled",
                            cycle_id,
                            decision.supplement.module_id,
                            status,
                            message,
                        ),
                        kind="supplement_unhandled",
                        message=(
                            f"迟到结果未处理 cycle={cycle_id} "
                            f"module={decision.supplement.module_key} status={status}"
                        ),
                    )
                    await outbox_db.commit()

    if decision.applied:
        if defer_early:
            await _flush_early_if_complete(cycle_id, defer=True)
        else:
            await _flush_early_if_complete(cycle_id)
        try:
            from .scheduler import scheduler_service

            await scheduler_service.refresh_unified_sweep()
        except Exception:
            logger.exception("刷新统一推送 sweep 计划失败")


async def detach_group_placeholders_for_module(
    db: AsyncSession, module_id: int
) -> int:
    """Rehome group-level pool rows before deleting their member module FK."""
    from ..models import Module, ModuleGroupMember, PushPool

    rows = list(
        (
            await db.execute(
                select(PushPool).where(
                    PushPool.module_id == module_id,
                    PushPool.group_id.is_not(None),
                )
            )
        ).scalars()
    )
    if not rows:
        return 0
    taken_by_cycle: dict[str, set[int]] = {}
    for cycle_id in {row.cycle_id for row in rows}:
        taken_by_cycle[cycle_id] = set(
            (
                await db.execute(
                    select(PushPool.module_id).where(PushPool.cycle_id == cycle_id)
                )
            ).scalars()
        )
    moved = 0
    for row in rows:
        candidates = list(
            (
                await db.execute(
                    select(ModuleGroupMember.module_id)
                    .join(Module, Module.id == ModuleGroupMember.module_id)
                    .where(
                        ModuleGroupMember.group_id == row.group_id,
                        ModuleGroupMember.module_id != module_id,
                    )
                    .order_by(
                        ModuleGroupMember.position.asc(),
                        ModuleGroupMember.id.asc(),
                    )
                )
            ).scalars()
        )
        taken = taken_by_cycle[row.cycle_id]
        replacement = next(
            (candidate for candidate in candidates if candidate not in taken),
            None,
        )
        if replacement is None:
            if row.status != POOL_PENDING:
                enqueue_outbox(
                    db,
                    idempotency_key=make_idempotency_key(
                        "group_result_removed",
                        row.cycle_id,
                        row.group_id,
                        row.status,
                    ),
                    kind="group_result_removed",
                    message=(
                        "删除模块后无可占位成员，移除执行分组统一结果 "
                        f"cycle={row.cycle_id} group={row.group_id} "
                        f"status={row.status}"
                    ),
                )
            continue
        row.module_id = replacement
        taken.add(replacement)
        moved += 1
    await db.flush()
    return moved


async def refresh_after_schedule_change() -> None:
    """A committed module/group edit remains successful if replanning needs a retry."""
    try:
        await refresh_unified_plan()
    except Exception:
        logger.exception("调度变更已保存，统一推送计划待刷新")


async def reconcile_unified_after_module_delete() -> None:
    await refresh_after_schedule_change()


async def reconcile_group_after_update(group_id: int) -> None:
    # Moving one group member also changes the independent module set.
    await refresh_after_schedule_change()


async def _enqueue_group_supplement_outbox(
    cycle_id: str, group_id: int, status: str, message: str, reason: str
) -> None:
    try:
        async with SessionLocal() as outbox_db:
            enqueue_outbox(
                outbox_db,
                idempotency_key=make_idempotency_key(
                    "group_supplement_unhandled",
                    cycle_id,
                    group_id,
                    status,
                    message,
                ),
                kind="group_supplement_fail",
                message=(
                    f"组级迟到结果未补发 cycle={cycle_id} group={group_id} "
                    f"status={status} reason={reason}"
                ),
            )
            await outbox_db.commit()
    except Exception:
        logger.exception("写入组级补发失败 outbox 失败：group=%s", group_id)


async def _send_group_supplement(
    group_id: int,
    group_name: str,
    cycle_id: str,
    status: str,
    message: str,
    details: str,
) -> bool:
    from ..config import settings
    from .push import send_independent_group

    if settings.push_after_flush_mode != "single":
        logger.warning(
            "push_after_flush_mode=none：组级迟到结果未补发 cycle=%s group=%s",
            cycle_id,
            group_id,
        )
        await _enqueue_group_supplement_outbox(
            cycle_id, group_id, status, message, "mode=none"
        )
        return False
    try:
        result = await send_independent_group(
            group_id,
            group_name=group_name,
            message=message,
            details=f"{details}\n批次 {cycle_id} 已汇总，补发本次组级结果",
            trigger="schedule",
            status=status,
            cycle_id=cycle_id,
        )
    except Exception:
        logger.exception("组级迟到结果补发失败：group=%s", group_id)
        await _enqueue_group_supplement_outbox(
            cycle_id, group_id, status, message, "exception"
        )
        return False
    sent = bool(result.get("sent"))
    if not sent:
        reason = str(result.get("reason") or result.get("error") or "send_failed")
        logger.warning(
            "组级迟到结果未发送：group=%s reason=%s",
            group_id,
            reason,
        )
        await _enqueue_group_supplement_outbox(
            cycle_id, group_id, status, message, reason
        )
    return sent


async def _upsert_group_pool_row(
    db, *, cycle_id: str, delivery_started_at: datetime | None,
    group_id: int, group_name: str, status: str,
    trigger: str, message: str, details: str,
) -> bool:
    from ..models import ModuleGroupMember, PushPool

    row = await db.scalar(
        select(PushPool).where(
            PushPool.cycle_id == cycle_id,
            PushPool.group_id == group_id,
        )
    )
    if row is None:
        member_id = await db.scalar(
            select(ModuleGroupMember.module_id)
            .where(ModuleGroupMember.group_id == group_id)
            .order_by(ModuleGroupMember.position.asc())
            .limit(1)
        )
        if member_id is None:
            return False
        row = PushPool(
            cycle_id=cycle_id,
            module_id=member_id,
            group_id=group_id,
            module_key=f"group:{group_id}",
            module_name=group_name,
        )
        db.add(row)
    row.status = POOL_SUCCESS if status == "success" else POOL_FAILED
    row.trigger = trigger
    row.message = message
    row.details = details
    if delivery_started_at is not None:
        # The summary was already captured, even if the clock has not advanced.
        row.updated_at = max(datetime.now(timezone.utc), delivery_started_at + timedelta(microseconds=1))
    return True


async def _unified_group_state(group_id: int, cycle_id: str):
    from ..models import ModuleGroup, PushBatch

    async with SessionLocal() as db:
        group = await db.get(ModuleGroup, group_id)
        if group is None or not bool(group.push_unified):
            return None
        batch = await db.scalar(
            select(PushBatch).where(PushBatch.cycle_id == cycle_id)
        )
        return group.name, batch


async def record_group_unified_result(
    group_id: int,
    *,
    status: str,
    message: str,
    details: str,
    trigger: str = "schedule",
    cycle_id: str | None = None,
) -> None:
    """Record one serial execution-group result in the daily unified pool."""
    from sqlalchemy import select

    from ..models import ModuleGroup, PushBatch

    cycle_id = cycle_id or cycle_id_for()
    state = await _unified_group_state(group_id, cycle_id)
    if state is None:
        return
    group_name, existing_batch = state
    if existing_batch is not None and existing_batch.status == BATCH_EXPIRED:
        return
    if existing_batch is not None and existing_batch.status in {
        BATCH_SENT,
        BATCH_TIMEOUT,
    }:
        await _send_group_supplement(
            group_id, group_name, cycle_id, status, message, details
        )
        return
    batch = await ensure_batch(cycle_id)
    if batch is None:
        return
    supplement: tuple[str, str, str, str] | None = None
    async with _lock(cycle_id):
        async with SessionLocal() as db:
            await begin_sqlite_write(db)
            group = await db.get(ModuleGroup, group_id)
            if group is None or not bool(group.push_unified):
                return
            group_name = group.name
            batch = await db.scalar(
                select(PushBatch).where(PushBatch.cycle_id == cycle_id)
            )
            if batch is None:
                return
            if batch.status in {BATCH_SENT, BATCH_TIMEOUT}:
                supplement = (group_name, status, message, details)
            elif batch.status in {BATCH_PENDING, BATCH_FAILED} and not fallback_finished(batch):
                if not await _upsert_group_pool_row(
                    db,
                    cycle_id=cycle_id,
                    delivery_started_at=batch.delivery_started_at,
                    group_id=group_id,
                    group_name=group.name,
                    status=status,
                    trigger=trigger,
                    message=message,
                    details=details,
                ):
                    return
                await _refresh_batch_counts(db, batch)
                await db.commit()
            else:
                return
    if supplement is not None:
        await _send_group_supplement(
            group_id, supplement[0], cycle_id, supplement[1], supplement[2], supplement[3]
        )
        return
    await _flush_early_if_complete(cycle_id)
    try:
        from .scheduler import scheduler_service

        await scheduler_service.refresh_unified_sweep()
    except Exception:
        logger.exception("刷新统一推送 sweep 计划失败")


async def refresh_unified_plan() -> None:
    """Recompute today's batch times and refresh the dynamic sweep."""
    from .scheduler import scheduler_service

    await scheduler_service.plan_unified_batch()


__all__ = [
    "BATCH_EXPIRED", "BATCH_FAILED", "BATCH_NOOP", "BATCH_PENDING",
    "BATCH_SENT", "BATCH_TIMEOUT", "FLUSH_MAIN", "FLUSH_TIMEOUT",
    "POOL_FAILED", "POOL_PENDING", "POOL_SKIPPED", "POOL_SUCCESS",
    "POOL_TIMEOUT", "_timeout_at_for_cycle", "business_date",
    "calculate_unified_trigger_at", "configure_daily_batch", "cycle_id_for",
    "ensure_batch", "flush_batch", "flush_due_batches", "list_batches",
    "refresh_unified_plan", "refresh_after_schedule_change",
    "list_records", "maybe_flush_batch", "record_unified_result",
    "record_group_unified_result", "reconcile_group_after_update",
    "reconcile_unified_after_module_delete",
    "detach_group_placeholders_for_module",
]
