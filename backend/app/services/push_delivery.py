"""Push delivery: summary rendering, sending, retrying, and auditing.

This module owns all outbound unified-push effects:

* rendering the daily summary through :mod:`push_summary`;
* retrying the configured HTTP channel with bounded exponential backoff;
* writing durable ``PushRecord`` rows and transactional outbox audit events;
* executing the main trigger and the timeout fallback after state has
  selected the batch.

It intentionally delegates batch selection, status transitions and pool CRUD
to ``push_state`` so that delivery never becomes the source of truth for the
unified-push state machine.
"""
from __future__ import annotations
import asyncio
import json
import secrets
import time as clock
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Literal, cast
from datetime import datetime, timedelta, timezone
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from ..config import settings
from ..database import SessionLocal
from .push_lock import get_cycle_lock as _lock
from .push_plan import _timeout_at_for_cycle
from .push_plan import cycle_id_for
from ..models import (
    TRIGGER_RETRY,
    PushBatch,
    PushPool,
    PushRecord,
)
from ..timeutils import utcnow
from .push_outbox import drain as drain_outbox, enqueue as enqueue_outbox, make_idempotency_key
from .push_summary import render_summary
from .push import (
    EVENT_LABELS,
    PushConfigError,
    load_push_config,
    load_unified_settings,
    render_template,
    send_message,
)
from .redaction import redact_text
from .module_retries import batch_waiting_for_retries
from .push_state import (
    BatchStatus,
    set_batch_status,
    POOL_PENDING,
    POOL_SUCCESS,
    POOL_FAILED,
    POOL_SKIPPED,
    POOL_TIMEOUT,
    BATCH_PENDING,
    BATCH_FAILED,
    get_due_and_expire_batches,
    has_running_group,
    has_active_delivery,
    can_deliver,
    fallback_finished,
    details_cleared,
)
from .ring_log import ring_log

logger = logging.getLogger(__name__)


@dataclass
class SendOutcome:
    sent: bool
    channel: str | None = None
    response: object = None
    error: str | None = None
    reason: str | None = None


FLUSH_MAIN = "main"
FLUSH_TIMEOUT = "timeout"


# ---------------------------------------------------------------------------
# Post-flush supplement delivery
# ---------------------------------------------------------------------------


async def _send_supplement(
    module_id: int,
    module_key: str,
    module_name: str,
    cycle_id: str,
    status: str,
    message: str,
) -> bool:
    if settings.push_after_flush_mode != "single":
        return True
    try:
        async with SessionLocal() as db:
            config = await load_push_config(db)
    except PushConfigError as exc:
        logger.warning("补发单条读取推送配置失败：%s", exc)
        return False
    if config["channel"] == "none":
        return False
    variables = {
        "event": EVENT_LABELS.get("success" if status == "success" else "failure", status),
        "module_name": module_name,
        "module_key": module_key,
        "account": "—",
        "status": "成功" if status == "success" else "失败",
        "result": message,
        "duration": "—",
        "error": "" if status == "success" else message,
        "time": datetime.now(settings.timezone_info).strftime("%Y-%m-%d %H:%M:%S"),
        "summary": message,
        "details": f"批次 {cycle_id} 已汇总，补发本条手动补执行结果",
    }
    title = render_template(config["title_template"], variables)  # type: ignore[arg-type]  # TypedDict value invariance; runtime only reads
    body = render_template(config["body_template"], variables)  # type: ignore[arg-type]  # TypedDict value invariance; runtime only reads
    key = make_idempotency_key("supplement", cycle_id, module_id, message, clock.time_ns())
    async with SessionLocal() as db:
        record = PushRecord(
            kind="supplement",
            channel=str(config["channel"]),
            module_id=module_id,
            module_key=module_key,
            module_name=module_name,
            cycle_id=cycle_id,
            idempotency_key=key,
            status="pending",
            title=title,
            body=body,
        )
        db.add(record)
        await db.commit()
        record_id = record.id
    result = await send_message(
        config["channel"],
        config["config"],  # type: ignore[arg-type]  # TypedDict value invariance; runtime only reads
        title,
        body,
        idempotency_key=key,
    )
    async with SessionLocal() as db:
        stored = await db.get(PushRecord, record_id)
        if stored is not None:
            # Keep failed supplements pending for recover_pending_supplements.
            stored.status = "success" if result.get("sent") else "pending"
            stored.response = redact_text(
                json.dumps(result, ensure_ascii=False)[: settings.push_response_max_chars]
            )
            stored.error = (
                None
                if result.get("sent")
                else redact_text(str(result.get("error") or ""))
            )
            await db.commit()
    await asyncio.to_thread(
        ring_log.append_push,
        (
            f"flush 后手动补发 cycle={cycle_id} module={module_key} "
            f"sent={bool(result.get('sent'))}"
        ),
        "INFO" if result.get("sent") else "ERROR",
    )
    return bool(result.get("sent"))


async def recover_pending_supplements() -> int:
    """Re-send stale pending supplement records with short transactions."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    async with SessionLocal() as db:
        rows = list(
            (
                await db.execute(
                    select(PushRecord).where(
                        PushRecord.kind == "supplement",
                        PushRecord.status == "pending",
                        PushRecord.created_at < cutoff,
                    ).limit(50)
                )
            ).scalars()
        )
        if not rows:
            return 0
        try:
            config = await load_push_config(db)
        except Exception:
            logger.exception(
                "推送恢复读取配置失败，本轮跳过，PENDING 记录下轮重试"
            )
            return 0
        if config["channel"] == "none":
            return 0
        pending = [
            (r.id, r.title or "", r.body or "", r.idempotency_key or "",
             r.created_at)
            for r in rows
        ]
    retried = 0
    for record_id, title, body, key, created_at in pending:
        try:
            result = await send_message(
                config["channel"], config["config"], title, body,  # type: ignore[arg-type]  # TypedDict value invariance
                idempotency_key=key,
            )
            async with SessionLocal() as db:
                row = await db.get(PushRecord, record_id)
                if row is None:
                    continue
                row.response = redact_text(
                    json.dumps(result, ensure_ascii=False)[: settings.push_response_max_chars]
                )
                if result.get("sent"):
                    row.status = "success"
                    row.error = None
                elif datetime.now(timezone.utc) - created_at > timedelta(hours=24):
                    row.status = "failed"
                    row.error = redact_text(str(result.get("error") or "重发超过 24 小时"))
                if row.status != "pending" and row.cycle_id is not None:
                    await db.execute(
                        delete(PushPool).where(
                            PushPool.cycle_id == row.cycle_id,
                            PushPool.module_id == row.module_id,
                            PushPool.group_id.is_(None),
                        )
                    )
                    if await details_cleared(db, row.cycle_id):
                        await db.execute(update(PushBatch).where(
                            PushBatch.cycle_id == row.cycle_id,
                        ).values(details_cleared=True))
                await db.commit()
            retried += 1
        except Exception:
            logger.exception("补发 PENDING 记录恢复失败 id=%s", record_id)
            continue
    return retried


async def _supplement_after_flush(
    module_id: int,
    module_key: str,
    module_name: str,
    cycle_id: str,
    trigger: str,
    status: str,
    message: str,
) -> bool:
    """Return True only when the late result was actually delivered.

    mode=none intentionally sends nothing, so callers must keep the pool row
    instead of treating the result as consumed.
    """
    if trigger != "schedule":
        return False
    if settings.push_after_flush_mode == "single":
        return await _send_supplement(
            module_id, module_key, module_name, cycle_id, status, message
        )
    logger.warning(
        "push_after_flush_mode=none：迟到结果保留池明细 cycle=%s module=%s",
        cycle_id, module_key,
    )
    return False
# ---------------------------------------------------------------------------
# Main / timeout flush execution
# ---------------------------------------------------------------------------


async def _load_push_config() -> dict[str, object]:
    try:
        async with SessionLocal() as config_db:
            return await load_push_config(config_db)  # type: ignore[return-value]  # runtime shape is PushConfigData
    except PushConfigError as exc:
        logger.warning("推送配置预加载失败，按未配置处理：%s", exc)
        return {"channel": "none", "config": {}}


async def _drain_committed_audits() -> None:
    """Failure to acknowledge a durable event must not change the delivery result."""
    try:
        await drain_outbox()
    except Exception:
        logger.exception("推送审计确认失败，将在后续检查中恢复")


async def _complete_noop(db: AsyncSession, batch: PushBatch, rows: list[PushPool]) -> bool:
    """Finalize an empty or all-skipped batch without contacting the provider."""
    from .push_state import _mark_noop

    if any(row.status != POOL_SKIPPED for row in rows):
        return False
    summary = render_summary(batch.cycle_id, rows, _pool_counts(rows))
    await _mark_noop(db, batch, rows)
    batch.summary = summary
    enqueue_outbox(
        db,
        idempotency_key=make_idempotency_key("outbox-noop", batch.cycle_id, batch.delivery_claim_token),
        kind="noop", batch_id=batch.id,
        message=(
            f"全 skip 批次无需推送 cycle={batch.cycle_id} skipped={len(rows)}"
            if rows else f"空批次无需推送 cycle={batch.cycle_id}"
        ),
    )
    batch.delivery_started_at = None
    batch.delivery_claim_token = None
    await db.commit()
    return True


def _pool_counts(rows: list[PushPool]) -> dict[str, int]:
    return {
        "success": sum(1 for row in rows if row.status == POOL_SUCCESS),
        "failed": sum(1 for row in rows if row.status == POOL_FAILED),
        "skipped": sum(1 for row in rows if row.status == POOL_SKIPPED),
        "timeout": sum(1 for row in rows if row.status == POOL_TIMEOUT),
    }


_Selection = Literal["direct", "scheduled", "early", "skipped"]


class _FlushResult(Enum):
    SENT = "sent"
    FAILED = "failed"
    NOOP = "noop"
    CONTENDED = "contended"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class _Claim:
    batch_id: int
    token: str
    counts: dict[str, int]
    summary: str


async def _claim_batch(db: AsyncSession, batch: PushBatch, now: datetime, timeout: bool) -> str | None:
    """Compare the plan and owner that passed the guards before taking the write lock."""
    token = secrets.token_hex(16)
    claimed = await db.scalar(
        update(PushBatch).where(
            PushBatch.id == batch.id,
            PushBatch.cycle_id == batch.cycle_id,
            PushBatch.status == batch.status,
            PushBatch.delivery_claim_token == batch.delivery_claim_token,
            PushBatch.delivery_started_at == batch.delivery_started_at,
            PushBatch.trigger_at == batch.trigger_at,
            PushBatch.timeout_at == batch.timeout_at,
            PushBatch.timeout_attempted_at == batch.timeout_attempted_at,
        ).values(
            delivery_claim_token=token, delivery_started_at=now,
            timeout_attempted_at=now if timeout else None,
        ).returning(PushBatch.id)
    )
    return token if claimed is not None else None


async def _prepare_flush(
    cycle_id: str, mode: str, config: dict[str, object], *, wait_for_retries: bool = False,
    selection: _Selection = "direct",
) -> _Claim | _FlushResult | None:
    """Claim, snapshot pending rows and persist the summary in one transaction."""
    timeout = mode == FLUSH_TIMEOUT
    async with _lock(cycle_id), SessionLocal() as db:
        batch = await db.scalar(select(PushBatch).where(PushBatch.cycle_id == cycle_id))
        if batch is None:
            return None
        now = utcnow()
        if has_active_delivery(batch, now):
            return _FlushResult.CONTENDED
        if selection == "skipped":
            if batch.status != BATCH_PENDING or batch.timeout_attempted_at is not None:
                return None
        elif not can_deliver(batch, now, timeout=timeout):
            return None
        elif selection == "scheduled" and not timeout and (
            batch.trigger_at is None or (batch.timeout_at is not None and batch.timeout_at <= now)
        ):
            return None
        token = await _claim_batch(db, batch, now, timeout)
        if token is None:
            return _FlushResult.CONTENDED
        rows = list(await db.scalars(
            select(PushPool).where(PushPool.cycle_id == cycle_id).order_by(PushPool.id)
        ))
        pending = [row for row in rows if row.status == POOL_PENDING]
        # An edit can invalidate the early trigger while the channel is loading.
        if selection == "early" and (batch.trigger_at is None or not rows or pending):
            return None
        if await _complete_noop(db, batch, rows):
            return _FlushResult.NOOP
        if selection == "skipped":
            return None
        if not timeout:
            if wait_for_retries and await batch_waiting_for_retries(db, cycle_id, now):
                return None
            groups = {row.group_id for row in pending if row.group_id is not None}
            if groups and await has_running_group(db, cycle_id, groups):
                return None
        for row in pending:
            row.status = POOL_TIMEOUT if timeout else POOL_FAILED
            row.message = "推送超时（兜底触发）" if timeout else "主触发时仍未完成"
            row.details = "到达用户配置的超时时间，模块仍未完成" if timeout else "到达统一推送计划时间，模块仍未完成"
            # Claim-time conversions are part of the snapshot, never late results.
            row.updated_at = now
        counts = _pool_counts(rows)
        summary = render_summary(cycle_id, rows, counts, timeout=timeout)
        _set_snapshot(batch, counts, summary)
        await db.commit()
        return _Claim(batch.id, token, counts, summary)


async def flush_batch(
    cycle_id: str | None = None, *, mode: str = FLUSH_MAIN, wait_for_retries: bool = False,
    scheduled: bool = False,
) -> bool:
    """Compatibility: True when an actual attempt was finalized, even on failure."""
    outcome = await _flush_result(
        cycle_id or cycle_id_for(), mode, wait_for_retries=wait_for_retries,
        selection="scheduled" if scheduled else "direct",
    )
    return outcome in {_FlushResult.SENT, _FlushResult.FAILED}


async def _flush_result(
    cycle_id: str, mode: str, *, wait_for_retries: bool = False, selection: _Selection = "direct",
) -> _FlushResult:
    config = await _load_push_config()
    prepared = await _prepare_flush(
        cycle_id, mode, config, wait_for_retries=wait_for_retries,
        selection=selection,
    )
    if prepared is None:
        return _FlushResult.SKIPPED
    if isinstance(prepared, _FlushResult):
        if prepared is _FlushResult.NOOP:
            await _drain_committed_audits()
        return prepared
    async with SessionLocal() as db:
        batch = await db.get(PushBatch, prepared.batch_id)
        if batch is None or batch.delivery_claim_token != prepared.token:
            return _FlushResult.CONTENDED
        config, result = await _send_summary(
            db, batch, prepared.summary, config=config, timeout=mode == FLUSH_TIMEOUT,
        )
    async with _lock(cycle_id), SessionLocal() as db:
        # Fence the result with the same token used before the network call.
        batch = await db.scalar(
            update(PushBatch).where(
                PushBatch.id == prepared.batch_id,
                PushBatch.delivery_claim_token == prepared.token,
                PushBatch.status.in_((BATCH_PENDING, BATCH_FAILED)),
            ).values(delivery_claim_token=prepared.token).returning(PushBatch)
        )
        if batch is None:
            logger.warning("忽略失去发送租约的批次 cycle=%s", cycle_id)
            return _FlushResult.CONTENDED
        claim_at = batch.delivery_started_at
        await _finalize_flush(db, batch, prepared.counts, prepared.summary, config, result, mode=mode)
    await _drain_committed_audits()
    if not result.sent:
        return _FlushResult.FAILED
    if claim_at is not None and not batch.details_cleared:
        try:
            await _deliver_late_rows(cycle_id, prepared.batch_id, claim_at)
        except Exception:
            logger.exception("汇总已送达，补发处理未完成 cycle=%s", cycle_id)
    return _FlushResult.SENT


async def _deliver_late_row(row: PushPool) -> bool:
    message = row.message or row.details or ""
    if row.group_id is not None:
        from .push_pool import _send_group_supplement

        return await _send_group_supplement(
            row.group_id, row.module_name, row.cycle_id, row.status, message, row.details or "",
        )
    return await _supplement_after_flush(
        row.module_id, row.module_key, row.module_name, row.cycle_id, "schedule", row.status, message,
    )


async def _deliver_late_rows(cycle_id: str, batch_id: int, claim_at: datetime) -> None:
    async with SessionLocal() as db:
        late_rows = list(await db.scalars(select(PushPool).where(
            PushPool.cycle_id == cycle_id,
            PushPool.updated_at > claim_at,
            PushPool.trigger != TRIGGER_RETRY,
        )))
    sent_ids: list[int] = []
    for row in late_rows:
        try:
            handled = await _deliver_late_row(row)
        except Exception:
            logger.exception("迟到结果补发异常 id=%s cycle=%s", row.id, cycle_id)
            handled = False
        if handled:
            sent_ids.append(row.id)
        else:
            logger.error("迟到结果补发失败，保留池明细 id=%s cycle=%s", row.id, cycle_id)
            async with SessionLocal.begin() as db:
                enqueue_outbox(
                    db, idempotency_key=make_idempotency_key("late-supplement-failed", cycle_id, row.id),
                    kind="supplement_failed", message=f"迟到结果补发失败 cycle={cycle_id} pool_id={row.id}",
                    level="ERROR", batch_id=batch_id,
                )
    if sent_ids:
        async with _lock(cycle_id), SessionLocal.begin() as db:
            await db.execute(delete(PushPool).where(
                PushPool.cycle_id == cycle_id, PushPool.id.in_(sent_ids),
            ))
            if await details_cleared(db, cycle_id):
                await db.execute(update(PushBatch).where(PushBatch.id == batch_id).values(details_cleared=True))


async def maybe_flush_batch(cycle_id: str | None = None) -> bool:
    """Backward-compatible main flush; only runs after trigger_at."""
    return await flush_batch(cycle_id, mode=FLUSH_MAIN)


def _set_snapshot(batch: PushBatch, counts: dict[str, int], summary: str) -> None:
    batch.expected_count = sum(counts.values())
    batch.success_count = counts["success"]
    batch.failed_count = counts["failed"]
    batch.skipped_count = counts["skipped"]
    batch.pending_count = 0
    batch.timeout_count = counts["timeout"]
    batch.summary = summary


# ---------------------------------------------------------------------------
# Summary transmission with bounded retry
# ---------------------------------------------------------------------------


async def _log_attempt(batch: PushBatch, result: SendOutcome, number: int, attempts: int) -> None:
    """Diagnostic logging must not turn a provider success into another delivery."""
    try:
        await asyncio.to_thread(
            ring_log.append_push,
            f"统一汇总 attempt={number}/{attempts} cycle={batch.cycle_id} sent={result.sent} "
            f"error={result.error or result.reason or ''}",
            "INFO" if result.sent else "WARNING", batch.id, block=False,
        )
    except Exception:
        logger.exception("记录投递尝试失败 cycle=%s", batch.cycle_id)


async def _send_summary(
    db: AsyncSession, batch: PushBatch, summary: str, *,
    config: dict[str, object], timeout: bool = False
) -> tuple[dict[str, object], SendOutcome]:
    """Send the unified summary with retries; returns (config, outcome)."""
    result = SendOutcome(False, error="未配置推送渠道")
    attempts = max(1, settings.push_retry_attempts)
    try:
        if config["channel"] == "none":
            raise PushConfigError("未配置全局推送渠道")
        title = _flush_title(batch.cycle_id, timeout)
        for attempt in range(attempts):
            owned = await db.scalar(
                update(PushBatch).where(
                    PushBatch.id == batch.id,
                    PushBatch.delivery_claim_token == batch.delivery_claim_token,
                ).values(retry_count=attempt, last_attempt_at=utcnow()).returning(PushBatch.id)
            )
            await db.commit()
            if owned is None:
                return config, SendOutcome(False, reason="投递租约已移交")
            raw_result = await send_message(
                cast(str, config["channel"]),
                cast(dict[str, object], config["config"]),
                title,
                summary,
                idempotency_key=batch.idempotency_key,
            )
            result = SendOutcome(
                sent=bool(raw_result.get("sent")),
                channel=raw_result.get("channel"),
                response=raw_result.get("response"),
                error=raw_result.get("error"),
                reason=raw_result.get("reason"),
            )
            await _log_attempt(batch, result, attempt + 1, attempts)
            if result.sent:
                break
            if attempt + 1 < attempts:
                await asyncio.sleep(settings.push_retry_base_seconds * (2 ** attempt))
    except PushConfigError as exc:
        logger.warning("推送配置错误 cycle=%s: %s", batch.cycle_id, exc)
        result = SendOutcome(False, error=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("统一推送发送异常 cycle=%s", batch.cycle_id)
        result = SendOutcome(False, error=f"{type(exc).__name__}: {exc}")
    return config, result


# ---------------------------------------------------------------------------
# Terminal status, audit record and pool cleanup
# ---------------------------------------------------------------------------


# Terminal state transition, durable PushRecord and pool cleanup live here.
# The state module still owns all status writes through set_batch_status.


def _flush_title(cycle_id: str, timeout: bool) -> str:
    if timeout:
        return f"⚠️ 部分模块推送超时（兜底触发）｜{cycle_id}"
    return f"签到日报｜{cycle_id}"


async def _finalize_flush(
    db: AsyncSession,
    batch: PushBatch,
    counts: dict[str, int],
    summary: str,
    config: dict[str, object],
    result: SendOutcome,
    *,
    mode: str,
) -> None:
    timeout = mode == FLUSH_TIMEOUT
    success = result.sent
    if timeout:
        batch.timeout_attempted_at = batch.timeout_attempted_at or utcnow()
        if success:
            set_batch_status(batch, BatchStatus.TIMEOUT)
        elif batch.status != BatchStatus.FAILED:
            set_batch_status(batch, BatchStatus.FAILED)
    else:
        set_batch_status(batch, BatchStatus.SENT if success else BatchStatus.FAILED)
    batch.flushed_at = utcnow()
    if success:
        _set_snapshot(batch, counts, summary)
        batch.error = None
    else:
        batch.error = redact_text(
            str(result.error or result.reason or "汇总推送失败")
        )
    title = _flush_title(batch.cycle_id, timeout)
    db.add(
        PushRecord(
            kind="unified",
            channel=str(config.get("channel", "none")),
            cycle_id=batch.cycle_id,
            idempotency_key=make_idempotency_key(
                "unified-record", batch.cycle_id, mode, clock.time_ns()
            ),
            batch_id=batch.id,
            status="success" if success else "failed",
            title=title,
            body=summary,
            response=redact_text(
                json.dumps(result.__dict__, ensure_ascii=False)[
                    : settings.push_response_max_chars
                ]
            ),
            error=None if success else batch.error,
        )
    )
    enqueue_outbox(
        db,
        idempotency_key=make_idempotency_key(
            "outbox-unified", batch.cycle_id, mode, batch.delivery_claim_token
        ),
        kind="unified",
        level="INFO" if success else "ERROR",
        batch_id=batch.id,
        message=(
            f"统一汇总完成 cycle={batch.cycle_id} mode={mode} status={batch.status} "
            f"success={counts['success']} failed={counts['failed']} "
            f"skipped={counts['skipped']} timeout={counts['timeout']}"
        ),
    )
    if success:
        stmt = delete(PushPool).where(PushPool.cycle_id == batch.cycle_id)
        if batch.delivery_started_at is not None:
            stmt = stmt.where(or_(
                PushPool.updated_at <= batch.delivery_started_at,
                PushPool.trigger == TRIGGER_RETRY,
            ))
        await db.execute(stmt)
    batch.details_cleared = await details_cleared(db, batch.cycle_id)
    batch.delivery_started_at = None
    batch.delivery_claim_token = None
    await db.commit()


# ---------------------------------------------------------------------------
# Periodic delivery sweep (selection is delegated to state)
# ---------------------------------------------------------------------------


@dataclass
class FlushStats:
    sent: int = 0
    noop: int = 0
    expired: int = 0
    failed: int = 0
    retried: int = 0
    contended: int = 0
    skipped: int = 0

    @property
    def total_processed(self) -> int:
        return self.sent + self.noop + self.expired + self.failed


def _count_cleanup_events(events: list[dict[str, object]], stats: FlushStats) -> None:
    for event in events:
        if event["kind"] == "noop":
            stats.noop += 1
        else:
            stats.expired += 1


async def _due_batch_state(
    cycle_id: str, now: datetime, all_skipped: bool = False
) -> tuple[datetime | None, datetime | None, str] | None:
    """Load a batch and settings only when its stored trigger/timeout is due."""
    async with _lock(cycle_id), SessionLocal() as db:
        stored = await db.scalar(
            select(PushBatch).where(PushBatch.cycle_id == cycle_id)
        )
        if stored is None or fallback_finished(stored):
            return None
        status = stored.status
        if all_skipped and status == BATCH_PENDING:
            # All-skipped batches finalize without a time-based trigger.
            return None, None, status
        trigger_at = stored.trigger_at
        timeout_at = stored.timeout_at
        main_due = (
            status == BATCH_PENDING
            and trigger_at is not None
            and now >= trigger_at.astimezone(timezone.utc)
        )
        timeout_due = (
            status in {BATCH_PENDING, BATCH_FAILED}
            and timeout_at is not None
            and now >= timeout_at.astimezone(timezone.utc)
        )
        if not main_due and not timeout_due:
            return None
        if main_due and not timeout_due and await batch_waiting_for_retries(db, cycle_id, now):
            return None
        if stored.delivery_started_at is not None:
            # A replacement must resume the persisted mode, including a fallback
            # interrupted before the user disabled future fallback deliveries.
            return trigger_at, timeout_at, status
        timeout_settings = await load_unified_settings(db)
        computed_timeout = _timeout_at_for_cycle(
            cycle_id, trigger_at, timeout_settings
        )
        if timeout_at != computed_timeout:
            # Settings were read without holding SQLite's writer slot. A concurrent
            # schedule edit may have withdrawn both times since that read.
            updated = await db.scalar(update(PushBatch).where(
                PushBatch.id == stored.id, PushBatch.status == status,
                PushBatch.trigger_at == trigger_at, PushBatch.timeout_at == timeout_at,
                PushBatch.delivery_started_at.is_(None),
            ).values(timeout_at=computed_timeout).returning(PushBatch.id))
            if updated is None:
                return None
            await db.commit()
        return trigger_at, computed_timeout, status


async def flush_due_batches() -> FlushStats:
    """Sweep persisted batches and execute due main/timeout deliveries."""
    await _drain_committed_audits()
    now = datetime.now(timezone.utc)
    from .push_state import cleanup_cross_day_pending
    events = await cleanup_cross_day_pending()
    stats = FlushStats()
    batches = await get_due_and_expire_batches(expired_events=events)
    if events:
        _count_cleanup_events(events, stats)
        await _drain_committed_audits()
    for batch, all_skipped in batches:
        cycle_id = batch.cycle_id
        try:
            due = await _due_batch_state(cycle_id, now, all_skipped)
            if due is None:
                continue
            trigger_at, timeout_at, status = due
            timeout = timeout_at is not None and now >= timeout_at
            noop = all_skipped and status == BATCH_PENDING
            if not (noop or timeout or (status == BATCH_PENDING and trigger_at and now >= trigger_at)):
                continue
            result = await _flush_result(
                cycle_id, FLUSH_TIMEOUT if timeout else FLUSH_MAIN,
                wait_for_retries=True, selection="skipped" if noop else "scheduled",
            )
            if result is _FlushResult.SENT:
                stats.sent += 1
            elif result is _FlushResult.FAILED:
                stats.failed += 1
            elif result is _FlushResult.NOOP:
                stats.noop += 1
            elif result is _FlushResult.CONTENDED:
                stats.contended += 1
            else:
                stats.skipped += 1
            if timeout and result in {_FlushResult.SENT, _FlushResult.FAILED}:
                stats.retried += 1
        except Exception:
            stats.failed += 1
            logger.exception("统一推送批次检查失败：%s", cycle_id)
    if batches:
        await _drain_committed_audits()
    return stats
