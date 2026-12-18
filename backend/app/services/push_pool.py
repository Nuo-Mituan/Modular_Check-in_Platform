"""Facade for unified-push public API."""

from __future__ import annotations

from datetime import datetime, timezone
import logging

from .push_delivery import (
    FLUSH_MAIN,
    FLUSH_TIMEOUT,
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
from ..database import SessionLocal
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
    ensure_batch,
    get_scheduled_deadlines,
    list_batches,
    persist_schedule,
    apply_or_probe,
    list_records,
)


logger = logging.getLogger(__name__)


async def _remove_unified_job(cycle_id: str) -> None:
    from .scheduler import scheduler_service

    scheduler_service.remove_unified_main_job(cycle_id)


async def _get_timeout_settings() -> dict[str, object]:
    async with SessionLocal() as db:
        return await load_unified_settings(db)


async def calculate_unified_trigger_at(cycle_id: str) -> datetime | None:
    deadlines = await get_scheduled_deadlines(cycle_id)
    return latest_trigger(deadlines)


async def configure_daily_batch(cycle_id: str | None = None):
    cycle_id = cycle_id or cycle_id_for()
    batch = await ensure_batch(cycle_id)
    if batch is None:
        return None
    times = await get_scheduled_deadlines(cycle_id)
    settings_data = await _get_timeout_settings()
    plan = _configure_daily_batch(cycle_id, times, settings_data)
    batch = await persist_schedule(
        cycle_id, plan["trigger_at"], plan["timeout_at"]
    )
    await _remove_unified_job(cycle_id)
    return batch


async def _flush_early_if_complete(cycle_id: str) -> None:
    """Flush as soon as every expected module has a terminal pool result."""
    from sqlalchemy import func, select

    from ..models import PushBatch, PushPool

    async with SessionLocal() as db:
        batch = await db.scalar(
            select(PushBatch).where(PushBatch.cycle_id == cycle_id)
        )
        if batch is None or batch.status != BATCH_PENDING or batch.expected_count <= 0:
            return
        pending = await db.scalar(
            select(func.count())
            .select_from(PushPool)
            .where(
                PushPool.cycle_id == cycle_id,
                PushPool.status == POOL_PENDING,
            )
        )
        if pending:
            return
        # Make the normal main-trigger guard eligible without waiting for the
        # per-module execution timeout deadline.
        batch.trigger_at = datetime.now(timezone.utc)
        await db.commit()
    await flush_batch(cycle_id, mode=FLUSH_MAIN)


async def record_unified_result(
    module_id: int,
    *,
    status: str,
    message: str,
    details: str,
    trigger: str,
    cycle_id: str | None = None,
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
        await _flush_early_if_complete(cycle_id)
        try:
            from .scheduler import scheduler_service

            await scheduler_service.refresh_unified_sweep()
        except Exception:
            logger.exception("刷新统一推送 sweep 计划失败")


async def record_group_unified_result(
    group_id: int,
    *,
    status: str,
    message: str,
    details: str,
    trigger: str = "schedule",
) -> None:
    """Record one serial execution-group result in the daily unified pool."""
    from sqlalchemy import select

    from ..models import ModuleGroup, ModuleGroupMember, PushBatch, PushPool

    cycle_id = cycle_id_for()
    batch = await ensure_batch(cycle_id)
    if batch is None:
        return
    async with _lock(cycle_id):
        async with SessionLocal() as db:
            group = await db.get(ModuleGroup, group_id)
            if group is None or not bool(group.push_unified):
                return
            batch = await db.scalar(
                select(PushBatch).where(PushBatch.cycle_id == cycle_id)
            )
            if batch is None or batch.status not in {BATCH_PENDING, BATCH_FAILED}:
                return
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
                    return
                row = PushPool(
                    cycle_id=cycle_id,
                    module_id=member_id,
                    group_id=group_id,
                    module_key=f"group:{group_id}",
                    module_name=group.name,
                )
                db.add(row)
            row.status = POOL_SUCCESS if status == "success" else POOL_FAILED
            row.trigger = trigger
            row.message = message
            row.details = details
            await db.flush()
            await _refresh_batch_counts(db, batch)
            await db.commit()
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
    "refresh_unified_plan",
    "list_records", "maybe_flush_batch", "record_unified_result",
    "record_group_unified_result",
]
