"""Persistent execution retries for connection and request timeouts."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..contracts import RetryAccount
from ..database import SessionLocal
from ..models import (
    GROUP_TYPE_EXECUTION,
    STATUS_FAILED,
    STATUS_SUCCESS,
    TRIGGER_RETRY,
    ExecutionLog,
    Module,
    ModuleGroup,
    ModuleGroupMember,
    ModuleRetry,
    PushPool,
)
from .push import load_unified_settings
from .push_plan import configured_timeout_at
from .ring_log import ring_log


@dataclass(frozen=True)
class RetryAttempt:
    cycle_id: str
    group_id: str
    notify: bool
    deadline: datetime | None
    accounts: list[RetryAccount]


def is_network_timeout(message: object) -> bool:
    return isinstance(message, str) and any(reason in message for reason in ("连接超时", "请求超时"))


def next_retry_at(finished_at: datetime, deadline: datetime | None) -> datetime | None:
    candidate = finished_at + timedelta(hours=1)
    return candidate if deadline is None or candidate < deadline else None


def can_start_retry(now: datetime, due: datetime, deadline: datetime | None) -> bool:
    return due <= now and (deadline is None or now < deadline)


async def _deadline(db: AsyncSession, module: Module, cycle_id: str) -> datetime | None:
    group_push = await db.scalar(
        select(ModuleGroup.push_unified)
        .join(ModuleGroupMember, ModuleGroupMember.group_id == ModuleGroup.id)
        .where(
            ModuleGroup.type == GROUP_TYPE_EXECUTION,
            ModuleGroupMember.module_id == module.id,
        )
    )
    if not (module.push_unified if group_push is None else group_push):
        return None
    return configured_timeout_at(cycle_id, await load_unified_settings(db))


async def cancel_retry(db: AsyncSession, module_id: int) -> None:
    await db.execute(delete(ModuleRetry).where(ModuleRetry.module_id == module_id))


async def discard_interrupted_retries() -> None:
    """After matching running logs, discard only finished or unrecoverable claims."""
    async with SessionLocal() as db:
        await db.execute(delete(ModuleRetry).where(ModuleRetry.retry_at.is_(None)))
        await db.commit()


async def claim_retry(db: AsyncSession, module: Module, now: datetime) -> RetryAttempt | None:
    row = await db.get(ModuleRetry, module.id)
    if row is None or row.retry_at is None or now < row.retry_at:
        return None
    deadline = await _deadline(db, module, row.cycle_id)
    if not can_start_retry(now, row.retry_at, deadline):
        await db.delete(row)
        return None
    group_id = row.retry_group_id or uuid.uuid4().hex
    row.retry_group_id = group_id
    row.retry_at = None
    return RetryAttempt(row.cycle_id, group_id, row.notify, deadline, row.accounts)


async def store_next_retry(
    db: AsyncSession,
    module: Module,
    log: ExecutionLog,
    finished_at: datetime,
    accounts: list[RetryAccount],
    *,
    attempt: RetryAttempt | None,
    notify: bool,
    cycle_id: str | None = None,
) -> datetime | None:
    if not module.enabled or module.load_error or not any(a["retryable"] for a in accounts):
        return None
    cycle_id = (
        attempt.cycle_id if attempt else cycle_id or log.started_at.astimezone(settings.timezone_info).date().isoformat()
    )
    cutoff = await _retry_cutoff(db, module, cycle_id, attempt)
    due = next_retry_at(finished_at, cutoff)
    if due is None:
        return None
    if attempt is None:
        row = ModuleRetry(
            module_id=module.id, cycle_id=cycle_id, retry_group_id=uuid.uuid4().hex,
            notify=notify, accounts=accounts, retry_at=due,
        )
        db.add(row)
    else:
        row = await db.get(ModuleRetry, module.id)
        if (
            row is None or row.retry_at is not None or row.cycle_id != attempt.cycle_id
            or row.retry_group_id != attempt.group_id
        ):
            return None  # The module was disabled or its claim was replaced.
        row.accounts = accounts
        row.retry_at = due
    log.retry_group_id = row.retry_group_id
    return due


async def _retry_cutoff(
    db: AsyncSession, module: Module, cycle_id: str, attempt: RetryAttempt | None,
) -> datetime | None:
    cutoff = await _deadline(db, module, cycle_id)
    if attempt and attempt.deadline is not None:
        return attempt.deadline if cutoff is None else min(cutoff, attempt.deadline)
    return cutoff


async def restore_claimed_retry(
    db: AsyncSession, module: Module, log: ExecutionLog, finished_at: datetime,
    *, attempt: RetryAttempt | None = None,
) -> datetime | None:
    """Requeue the original accounts only if this interrupted claim still owns them."""
    if (
        log.trigger != TRIGGER_RETRY or not log.retry_group_id or not module.enabled
        or module.id != log.module_id or module.key != log.module_key
        or module.last_run_at != log.started_at
    ):
        return None
    row = await db.get(ModuleRetry, module.id)
    if (
        row is None or row.retry_at is not None or row.retry_group_id != log.retry_group_id
        or (attempt and (row.cycle_id != attempt.cycle_id or row.retry_group_id != attempt.group_id))
    ):
        return None
    cutoff = await _retry_cutoff(db, module, row.cycle_id, attempt)
    row.retry_at = next_retry_at(finished_at, cutoff)
    return row.retry_at if not module.load_error else None


async def finish_retry(module_id: int, attempt: RetryAttempt) -> None:
    # Keep the claim until the push pool has received the final result.
    async with SessionLocal() as db:
        await db.execute(
            delete(ModuleRetry).where(
                ModuleRetry.module_id == module_id,
                ModuleRetry.retry_group_id == attempt.group_id,
                ModuleRetry.retry_at.is_(None),
            )
        )
        await db.commit()


async def clear_recovered_timeouts(db: AsyncSession, log: ExecutionLog) -> None:
    """Remove earlier failures in the same transaction that saves the successful retry."""
    if log.trigger != TRIGGER_RETRY or log.status != STATUS_SUCCESS or not log.retry_group_id:
        return
    # Drain the separate SQLite writer before begin_nested() flushes the success
    # and takes the write lock. A cleanup error rolls back only the savepoint.
    await ring_log.flush_async()
    async with db.begin_nested():
        failed = (
            ExecutionLog.module_id == log.module_id,
            ExecutionLog.retry_group_id == log.retry_group_id,
            ExecutionLog.status == STATUS_FAILED,
            ExecutionLog.id < log.id,
        )
        ids = list(await db.scalars(select(ExecutionLog.id).where(*failed)))
        if ids:
            await ring_log.delete_execution_bodies(db, ids)
            await db.execute(delete(ExecutionLog).where(*failed))


async def batch_waiting_for_retries(db: AsyncSession, cycle_id: str, now: datetime) -> bool:
    retry_times = list(await db.scalars(
        select(ModuleRetry.retry_at)
        .join(Module, Module.id == ModuleRetry.module_id)
        .join(PushPool, (PushPool.module_id == Module.id) & (PushPool.cycle_id == cycle_id))
        .where(
            ModuleRetry.cycle_id == cycle_id,
            ModuleRetry.notify.is_(True),
            Module.enabled.is_(True),
            Module.load_error.is_(None),
            Module.push_unified.is_(True),
            PushPool.group_id.is_(None),
        )
    ))
    if not retry_times:
        return False
    cutoff = configured_timeout_at(cycle_id, await load_unified_settings(db))
    return now < cutoff and any(retry_at is None or retry_at < cutoff for retry_at in retry_times)
