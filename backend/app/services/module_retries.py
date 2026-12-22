"""Network timeout retries, separate from the recurring module schedule."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..contracts import RetryAccount
from ..models import (
    STATUS_FAILED,
    STATUS_SUCCESS,
    TRIGGER_RETRY,
    TRIGGER_TEST,
    ExecutionLog,
    Module,
    ModuleRetry,
)
from .push import load_unified_settings
from .push_plan import configured_timeout_at
from .ring_log import ring_log

if TYPE_CHECKING:
    from .execution import ExecutionOutcome

logger = logging.getLogger(__name__)

RETRY_INTERVAL = timedelta(hours=1)
RETRY_TIMEOUT = "timeout"


@dataclass(frozen=True)
class RetryContext:
    accounts: dict[str, RetryAccount]
    cycle_id: str
    deadline: datetime | None
    retry_group_id: str | None


def is_network_timeout(message: str) -> bool:
    return "连接超时" in message or "请求超时" in message


def retry_accounts(outcome: ExecutionOutcome, trigger: str) -> dict[str, RetryAccount]:
    """Use final per-account results, never log output or a multi-account summary."""
    if trigger == TRIGGER_TEST or outcome.cancelled or outcome.status != STATUS_FAILED:
        return {}
    accounts: dict[str, RetryAccount] = {}
    for item in outcome.account_results:
        if item.success:
            status = STATUS_SUCCESS
        elif is_network_timeout(item.message) or is_network_timeout(item.error):
            status = RETRY_TIMEOUT
        else:
            status = STATUS_FAILED
        accounts[item.account_id] = {"status": status, "message": item.message}
    return accounts if any(a["status"] == RETRY_TIMEOUT for a in accounts.values()) else {}


def only_timeout_failures(accounts: dict[str, RetryAccount]) -> bool:
    """A log containing other failures must survive even if those accounts are removed."""
    failures = {a["status"] for a in accounts.values() if a["status"] != STATUS_SUCCESS}
    return failures == {RETRY_TIMEOUT}


async def clear_resolved_timeouts(db: AsyncSession, log: ExecutionLog, retry_group_id: str) -> None:
    if log.trigger != TRIGGER_RETRY or log.status != STATUS_SUCCESS:
        return
    conditions = (
        ExecutionLog.module_id == log.module_id,
        ExecutionLog.retry_group_id == retry_group_id,
        ExecutionLog.status == STATUS_FAILED,
        ExecutionLog.trigger != TRIGGER_TEST,
    )
    try:
        # Flush the writer before begin_nested() flushes the success row and locks SQLite.
        await ring_log.flush_async()
        async with db.begin_nested():
            await ring_log.delete_execution_bodies(db, select(ExecutionLog.id).where(*conditions))
            await db.execute(delete(ExecutionLog).where(*conditions))
    except Exception:
        # A cleanup failure must not leave the successful retry marked as running.
        logger.exception("清理已恢复的超时执行记录失败（retry_group_id=%s）", retry_group_id)


async def _deadline(db: AsyncSession, module: Module, cycle_id: str) -> datetime | None:
    if not module.push_unified:
        return None
    return configured_timeout_at(cycle_id, await load_unified_settings(db))


def next_retry_at(finished_at: datetime, deadline: datetime | None) -> datetime | None:
    retry_at = finished_at + RETRY_INTERVAL
    return retry_at if deadline is None or retry_at < deadline else None


async def plan_retry(
    db: AsyncSession,
    module: Module,
    log: ExecutionLog,
    accounts: dict[str, RetryAccount],
    cycle_id: str,
    retry_group_id: str | None,
) -> datetime | None:
    """Called in the same transaction as the failed execution's final status."""
    if not accounts or not module.enabled or module.load_error or log.finished_at is None:
        return None
    retry_at = next_retry_at(log.finished_at, await _deadline(db, module, cycle_id))
    if retry_at is None:
        return None
    group_id = retry_group_id or uuid4().hex
    if only_timeout_failures(accounts):
        log.retry_group_id = group_id
    db.add(
        ModuleRetry(
            module_id=module.id,
            retry_at=retry_at,
            cycle_id=cycle_id,
            retry_group_id=group_id,
            accounts=accounts,
        )
    )
    return retry_at


async def cancel_retry(db: AsyncSession, module_id: int) -> None:
    await db.execute(delete(ModuleRetry).where(ModuleRetry.module_id == module_id))


async def claim_retry(db: AsyncSession, module: Module, now: datetime) -> RetryContext | None:
    """Consume a due row once. A stale timer cannot consume a newer, future retry."""
    row = await db.scalar(
        delete(ModuleRetry)
        .where(ModuleRetry.module_id == module.id, ModuleRetry.retry_at <= now)
        .returning(ModuleRetry)
    )
    if row is None:
        return None
    deadline = await _deadline(db, module, row.cycle_id)
    if deadline is not None and now >= deadline:
        return None
    return RetryContext(row.accounts, row.cycle_id, deadline, row.retry_group_id)
