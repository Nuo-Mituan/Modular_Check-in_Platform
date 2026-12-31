"""Persistent supplement ownership. No channel I/O or facade dependency here."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import Module, ModuleGroup, PushBatch, PushOutbox, PushPool, PushRecord
from ..timeutils import utcnow
from ..push_drivers.receipt import normalize_receipt
from .push import render_independent_message
from .push_outbox import enqueue, make_idempotency_key
from .push_state import details_cleared
from .redaction import redact_text

MIN_CLAIM_TTL = timedelta(minutes=5)
RETRY_DELAY = timedelta(minutes=5)
RETRY_WINDOW = timedelta(hours=24)


def business_key(
    cycle_id: str, module_id: int | None, group_id: int | None, owner_created_at: datetime | None = None,
) -> str:
    if group_id is None and module_id is None:
        raise ValueError("补发需要模块或分组 ID")
    kind, owner_id = ("group", group_id) if group_id is not None else ("module", module_id)
    if owner_created_at is None:
        return make_idempotency_key("supplement", cycle_id, kind, owner_id)
    stamp = owner_created_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return make_idempotency_key("supplement", cycle_id, kind, owner_id, stamp)


async def registration_identity(
    db: AsyncSession, cycle: str, module_id: int | None, group_id: int | None,
    created: datetime | None,
) -> tuple[str, datetime | None]:
    if created is None:
        if group_id is not None:
            created = await db.scalar(select(ModuleGroup.created_at).where(ModuleGroup.id == group_id))
        else:
            created = await db.scalar(select(Module.created_at).where(Module.id == module_id))
    legacy = business_key(cycle, module_id, group_id)
    if created is None:
        return legacy, None
    # An upgraded task retains its original idempotency key, including after a restart.
    existing = await db.scalar(select(PushRecord.id).where(
        PushRecord.idempotency_key == legacy, PushRecord.owner_created_at.is_(None),
        PushRecord.created_at >= created,
    ))
    return (legacy if existing is not None else business_key(cycle, module_id, group_id, created)), created


async def register(
    db: AsyncSession, config: Mapping[str, object], *, cycle_id: str,
    module_id: int | None, group_id: int | None, module_key: str, module_name: str,
    status: str, message: str, details: str, batch_id: int | None = None, pool_id: int | None = None,
    owner_created_at: datetime | None = None,
) -> int | None:
    """Register once in the caller's transaction. A duplicate must not initiate a send."""
    group = group_id is not None
    success = status == "success"
    title, body, unavailable = render_independent_message(
        config, module_name, module_key,
        event="schedule" if group else ("success" if success else "failure"),
        status_text="成功" if success else "失败", result=message,
        account="分组" if group else "—", duration="—", error="" if success else message,
        summary=message,
        details=(f"{details}\n批次 {cycle_id} 已汇总，补发本次组级结果" if group else
                 f"批次 {cycle_id} 已汇总，补发本条手动补执行结果"),
    )
    if unavailable:
        return None
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    key, owner_created_at = await registration_identity(db, cycle_id, module_id, group_id, owner_created_at)
    stmt = insert(PushRecord).values(
        kind="group_independent" if group else "supplement", channel=config["channel"],
        config_revision=config.get("config_revision"), cycle_id=cycle_id,
        module_id=None if group else module_id, module_name=module_name, module_key=module_key,
        supplement_group_id=group_id, supplement_pool_id=pool_id, batch_id=batch_id,
        idempotency_key=key, owner_created_at=owner_created_at,
        status="pending", title=title, body=body, next_attempt_at=utcnow(),
    ).on_conflict_do_nothing(index_elements=[PushRecord.idempotency_key])
    return await db.scalar(stmt.returning(PushRecord.id))


async def record_unhandled(
    db: AsyncSession, cycle_id: str, module_id: int | None, group_id: int | None, reason: str,
    owner_created_at: datetime | None = None,
) -> None:
    """Repeated callbacks for a disabled destination share one audit event."""
    key, _ = await registration_identity(db, cycle_id, module_id, group_id, owner_created_at)
    subject = f"group={group_id}" if group_id is not None else f"module={module_id}"
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    await db.execute(insert(PushOutbox).values(
        idempotency_key=make_idempotency_key("supplement-unhandled", key, reason),
        kind="group_supplement_fail" if group_id is not None else "supplement_unhandled",
        message=f"迟到结果未补发 cycle={cycle_id} {subject} reason={reason}", level="WARNING",
    ).on_conflict_do_nothing(index_elements=[PushOutbox.idempotency_key]))


def destination_error(record: PushRecord, config: Mapping[str, object]) -> str | None:
    channel = config.get("channel")
    if not channel or channel == "none":
        return "未配置推送渠道，暂停补发"
    if not record.channel or record.channel == "none":
        return "原推送渠道无法确认，暂停补发"
    if record.channel != channel:
        return "推送渠道已变更，暂停补发"
    if record.config_revision and record.config_revision != config.get("config_revision"):
        return "原渠道的目标配置已变更，暂停补发"
    return None


def _eligible(now: datetime):
    # One send_message may make two HTTP attempts. Keep the normal five-minute
    # floor while covering longer configured connect, write and read timeouts.
    attempt = settings.push_connect_timeout_seconds + 2 * settings.push_http_timeout_seconds
    lease = max(MIN_CLAIM_TTL, timedelta(seconds=2 * attempt + settings.push_request_retry_seconds + 120))
    return and_(
        or_(PushRecord.kind == "supplement",
            and_(PushRecord.kind == "group_independent", PushRecord.supplement_group_id.is_not(None))),
        PushRecord.status == "pending",
        or_(PushRecord.claim_token.is_(None), PushRecord.claimed_at <= now - lease),
        # Legacy pending records had a five-minute grace period for the first send.
        or_(PushRecord.next_attempt_at <= now,
            and_(PushRecord.next_attempt_at.is_(None), PushRecord.created_at <= now - RETRY_DELAY)),
    )


async def candidates(db: AsyncSession) -> list[int]:
    return list(await db.scalars(select(PushRecord.id).where(_eligible(utcnow()))
                                 .order_by(func.coalesce(PushRecord.next_attempt_at, PushRecord.created_at),
                                           PushRecord.id).limit(50)))


async def claim(db: AsyncSession, record_id: int) -> PushRecord | None:
    now = utcnow()
    row = await db.scalar(update(PushRecord).where(
        PushRecord.id == record_id, _eligible(now),
    ).values(claim_token=secrets.token_hex(16), claimed_at=now).returning(PushRecord))
    if row is not None and not row.idempotency_key:
        row.idempotency_key = make_idempotency_key("legacy-supplement", row.id, row.created_at)
    return row


async def _clear_detail(db: AsyncSession, record: PushRecord) -> None:
    if not record.cycle_id:
        return
    if record.supplement_pool_id is None:
        # Only legacy records can own a detail without an explicit pool ID.
        # A new callback after the batch closed never inserted a pool row.
        if (record.owner_created_at is not None or record.module_id is None
                or record.idempotency_key == business_key(record.cycle_id, record.module_id, None)):
            return
    # Serialize simultaneous acknowledgements before checking for the last remaining detail.
    await db.scalar(select(PushBatch.id).where(PushBatch.cycle_id == record.cycle_id).with_for_update())
    match = delete(PushPool).where(PushPool.cycle_id == record.cycle_id)
    if record.supplement_pool_id is not None:
        match = match.where(PushPool.id == record.supplement_pool_id)
    if record.owner_created_at is not None:
        match = match.where(or_(
            PushPool.owner_created_at == record.owner_created_at,
            and_(PushPool.owner_created_at.is_(None), PushPool.created_at <= record.created_at),
        ))
    else:
        match = match.where(PushPool.owner_created_at.is_(None))
    if record.supplement_group_id is not None:
        match = match.where(PushPool.group_id == record.supplement_group_id)
    else:
        match = match.where(PushPool.module_id == record.module_id, PushPool.group_id.is_(None))
    await db.execute(match)
    if await details_cleared(db, record.cycle_id):
        await db.execute(update(PushBatch).where(PushBatch.cycle_id == record.cycle_id)
                         .values(details_cleared=True))


async def finish(
    db: AsyncSession, record: PushRecord, result: Mapping[str, object] | None,
    *, paused: str | None = None,
) -> bool:
    """Fence the receipt and its detail cleanup with the same claim token."""
    if not record.claim_token:
        return False
    now = utcnow()
    reply = normalize_receipt(record.channel, result)
    sent = reply["sent"] and not paused
    error = paused
    if not sent and not error:
        error = str(reply.get("error") or reply.get("reason") or "补发未成功")
    expired = not paused and now - record.created_at > RETRY_WINDOW
    status = "success" if sent else "failed" if expired else "pending"
    response = (redact_text(json.dumps(reply, ensure_ascii=False, default=str))[:settings.push_response_max_chars]
                if result is not None else record.response)
    owned = await db.scalar(update(PushRecord).where(
        PushRecord.id == record.id, PushRecord.claim_token == record.claim_token,
        PushRecord.status == "pending", PushRecord.idempotency_key == record.idempotency_key,
    ).values(status=status, response=response, error=redact_text(error) if error else None,
             claim_token=None, claimed_at=None,
             next_attempt_at=now + RETRY_DELAY if status == "pending" else None).returning(PushRecord.id))
    if owned is None:
        return False
    if sent or (status == "failed" and record.supplement_pool_id is None):
        await _clear_detail(db, record)
    if record.supplement_pool_id is not None:
        enqueue(db, idempotency_key=make_idempotency_key("supplement-receipt", record.idempotency_key, record.claim_token),
                kind="supplement_sent" if sent else "supplement_failed", batch_id=record.batch_id,
                level="INFO" if sent else "ERROR",
                message=f"迟到结果补发 cycle={record.cycle_id} record={record.id} channel={record.channel} status={status}")
    return sent
