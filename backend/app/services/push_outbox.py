"""Transactional push audit outbox and idempotency-key helpers."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import SessionLocal
from ..models import PushOutbox
from ..timeutils import utcnow
from .redaction import redact_text
from .ring_log import ring_log

logger = logging.getLogger(__name__)
MAX_OUTBOX_ATTEMPTS = 10
CLAIM_TTL = timedelta(minutes=5)
MIN_RECEIPT_RETENTION = timedelta(days=30)
PROCESSED_BATCH_SIZE = 500
DEAD_RETENTION_DAYS = 7
DEAD_MAX_ROWS = 1000
DEAD_CLEANUP_THRESHOLD = 800


def make_idempotency_key(kind: str, *parts: object) -> str:
    digest = hashlib.sha256(
        "\x1f".join(str(part) for part in parts).encode("utf-8")
    ).hexdigest()[:32]
    return f"{kind}:{digest}"


def enqueue(
    db: AsyncSession,
    *,
    idempotency_key: str,
    kind: str,
    message: str,
    level: str = "INFO",
    batch_id: int | None = None,
) -> PushOutbox:
    """Add an outbox row; caller must commit it with business state."""
    row = PushOutbox(
        idempotency_key=idempotency_key,
        kind=kind,
        message=redact_text(message),
        level=level,
        batch_id=batch_id,
    )
    db.add(row)
    return row


async def _claim(limit: int, token: str) -> list[PushOutbox]:
    """Claim a bounded set in one statement, releasing SQLite before logging."""
    now = utcnow()
    eligible = or_(
        PushOutbox.status == "pending",
        and_(
            PushOutbox.status == "processing",
            or_(PushOutbox.claimed_at <= now - CLAIM_TTL, PushOutbox.audit_seq.is_not(None)),
        ),
    )
    candidates = select(PushOutbox.id).where(eligible).order_by(PushOutbox.id).limit(limit)
    async with SessionLocal.begin() as db:
        rows = await db.scalars(
            update(PushOutbox)
            .where(PushOutbox.id.in_(candidates), eligible)
            .values(status="processing", claim_token=token, claimed_at=now)
            .returning(PushOutbox)
        )
        return sorted(rows, key=lambda row: row.id)


async def _finish_claim(token: str, rows: list[PushOutbox], errors: dict[int, str]) -> int:
    """Confirm only our own committed receipts, even if a claim expired mid-write."""
    owned = (PushOutbox.status == "processing", PushOutbox.claim_token == token)
    async with SessionLocal.begin() as db:
        done = set(await db.scalars(
            update(PushOutbox).where(*owned, PushOutbox.audit_seq.is_not(None))
            .values(status="processed", processed_at=utcnow(), last_error=None,
                    claimed_at=None, claim_token=None)
            .returning(PushOutbox.id)
        ))
        for row in rows:
            if row.id in done:
                continue
            error = errors.get(row.id, "环形日志未提交审计回执")
            dead = row.attempts + 1 >= MAX_OUTBOX_ATTEMPTS
            failed = await db.scalar(
                update(PushOutbox)
                .where(*owned, PushOutbox.id == row.id, PushOutbox.audit_seq.is_(None))
                .values(status="dead" if dead else "pending", attempts=row.attempts + 1,
                        processed_at=utcnow() if dead else None, last_error=error,
                        claimed_at=None, claim_token=None)
                .returning(PushOutbox.id)
            )
            if failed is not None:
                if dead:
                    logger.error("推送审计 outbox 进入死信：id=%s error=%s", row.id, error)
                else:
                    logger.warning("推送审计 outbox 处理失败：id=%s error=%s", row.id, error)
    return len(done)


async def drain(limit: int = 200) -> int:
    """Persist claimed events once. An interrupted consumer can replay receipts."""
    if limit <= 0:
        return 0
    token = secrets.token_hex(16)
    rows = await _claim(limit, token)
    errors: dict[int, str] = {}
    for row in rows:
        if row.audit_seq is not None:
            continue
        try:
            await asyncio.to_thread(
                ring_log.append_push, row.message, row.level, row.batch_id,
                audit_event=(row.idempotency_key, token), block=False,
            )
        except Exception as exc:
            errors[row.id] = redact_text(f"{type(exc).__name__}: {exc}")
    drained = await _finish_claim(token, rows, errors) if rows else 0
    await maybe_cleanup_dead_outbox()
    return drained


async def cleanup_processed_outbox(log_cutoff: datetime | None = None) -> int:
    """Keep receipts at least as long as the log window and for 30 full days after ACK."""
    now = utcnow()
    if log_cutoff is None:
        log_cutoff = now - timedelta(days=ring_log.get_retention_days())
    cutoff = min(log_cutoff, now - MIN_RECEIPT_RETENTION)
    eligible = (
        PushOutbox.status == "processed",
        PushOutbox.processed_at < cutoff,
        PushOutbox.audit_seq.is_not(None),
        PushOutbox.claim_token.is_(None),
        PushOutbox.claimed_at.is_(None),
    )
    candidates = (
        select(PushOutbox.id).where(*eligible)
        .order_by(PushOutbox.processed_at, PushOutbox.id).limit(PROCESSED_BATCH_SIZE)
    )
    # Recheck ownership on the DELETE. Commit each bounded batch separately so
    # claims and the SQLite ring writer can make progress between batches.
    purge = (
        delete(PushOutbox).where(PushOutbox.id.in_(candidates), *eligible)
        .returning(PushOutbox.id).execution_options(synchronize_session=False)
    )
    removed = 0
    while True:
        async with SessionLocal.begin() as db:
            count = len((await db.scalars(purge)).all())
        removed += count
        if count < PROCESSED_BATCH_SIZE:
            return removed


async def _dead_count() -> int:
    async with SessionLocal() as db:
        rows = await db.execute(
            select(PushOutbox.id).where(PushOutbox.status == "dead")
        )
        return len(list(rows.scalars()))


async def maybe_cleanup_dead_outbox() -> int:
    """Capacity-triggered cleanup; the periodic purge remains the backstop."""
    if await _dead_count() < DEAD_CLEANUP_THRESHOLD:
        return 0
    return await cleanup_dead_outbox()


async def cleanup_dead_outbox() -> int:
    """Archive and delete expired/excess dead rows; return deleted count."""
    async with SessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(PushOutbox)
                    .where(PushOutbox.status == "dead")
                    .order_by(PushOutbox.created_at.asc(), PushOutbox.id.asc())
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return 0
        cutoff = utcnow() - timedelta(days=DEAD_RETENTION_DAYS)
        stale = [row for row in rows if row.created_at < cutoff]
        excess = max(0, len(rows) - len(stale) - DEAD_MAX_ROWS)
        doomed = stale + [row for row in rows if row not in stale][:excess]
        if not doomed:
            return 0
        ids = [row.id for row in doomed]
        await asyncio.to_thread(
            ring_log.append_push,
            f"清理 outbox 死信 count={len(ids)} ids={ids[:20]}",
            "WARNING",
        )
        await db.execute(delete(PushOutbox).where(PushOutbox.id.in_(ids)))
        await db.commit()
        return len(ids)


async def dead_count() -> int:
    return await _dead_count()


async def pending_count() -> int:
    async with SessionLocal() as db:
        rows = await db.execute(
            select(PushOutbox.id).where(PushOutbox.status.in_(("pending", "processing")))
        )
        return len(list(rows.scalars()))
