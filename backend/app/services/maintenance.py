"""Daily retention, startup recovery and legacy-file cleanup helpers."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..database import SessionLocal
from ..models import (
    STATUS_FAILED,
    STATUS_RUNNING,
    TRIGGER_RETRY,
    ExecutionLog,
    Module,
    PushBatch,
    PushPool,
    PushRecord,
)
from ..timeutils import utcnow
from .module_retries import restore_claimed_retry
from .ring_log import ring_log

logger = logging.getLogger(__name__)

_BATCH = 1000


async def mark_stale_running_logs() -> int:
    """A process restart means any 'running' row is orphaned; close it cleanly."""
    async with SessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(ExecutionLog).where(ExecutionLog.status == STATUS_RUNNING)
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return 0
        now = utcnow()
        module_ids = {row.module_id for row in rows}
        for row in rows:
            row.status = STATUS_FAILED
            row.message = "服务重启，执行被中断"
            row.finished_at = now
            if row.started_at:
                row.duration_ms = max(
                    0, int((now - row.started_at).total_seconds() * 1000)
                )
            await asyncio.to_thread(
                ring_log.append_execution,
                module_key=row.module_key,
                log_id=row.id,
                text="\n[系统] 服务重启，执行流中断。\n",
                level="WARNING",
            )
        modules = (
            (
                await db.execute(
                    select(Module).where(
                        Module.id.in_(module_ids),
                        Module.last_status == STATUS_RUNNING,
                    )
                )
            )
            .scalars()
            .all()
        )
        # Recover only an unfinished retry matching the latest module start.
        # Commit its new due time atomically with the interruption record.
        by_id = {module.id: module for module in modules}
        for row in rows:
            if row.trigger == TRIGGER_RETRY and row.module_id in by_id:
                await restore_claimed_retry(db, by_id[row.module_id], row, now)
        for module in modules:
            module.last_status = STATUS_FAILED
            module.last_message = "服务重启，执行被中断"
        await db.commit()
        logger.info("已将 %s 条遗留运行记录标记为失败", len(rows))
        return len(rows)


def _prune_log_files(cutoff: datetime) -> int:
    base = settings.logs_dir / "executions"
    if not base.exists():
        return 0
    removed = 0
    for path in base.rglob("*.log"):
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            if modified < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    for directory in sorted(
        (item for item in base.rglob("*") if item.is_dir()),
        key=lambda item: len(item.parts),
        reverse=True,
    ):
        try:
            if not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue
    return removed


async def _purge_legacy_execution_rows(cutoff: datetime) -> int:
    """Delete old metadata in batches; ring bodies are trimmed separately."""
    removed = 0
    while True:
        async with SessionLocal() as db:
            ids = list(
                (
                    await db.execute(
                        select(ExecutionLog.id)
                        .where(
                            ExecutionLog.started_at < cutoff,
                            ExecutionLog.status != STATUS_RUNNING,
                        )
                        .order_by(ExecutionLog.id.asc())
                        .limit(_BATCH)
                    )
                ).scalars()
            )
            if not ids:
                return removed
            await db.execute(
                delete(ExecutionLog).where(ExecutionLog.id.in_(ids))
            )
            await db.commit()
            removed += len(ids)


async def _purge_push_tables(cutoff: datetime) -> None:
    """Remove expired push audit rows and orphaned old pool details."""
    async with SessionLocal() as db:
        await db.execute(delete(PushPool).where(PushPool.created_at < cutoff))
        await db.execute(delete(PushRecord).where(PushRecord.created_at < cutoff))
        await db.execute(delete(PushBatch).where(PushBatch.created_at < cutoff))
        await db.commit()
    from .push_outbox import cleanup_dead_outbox, cleanup_processed_outbox

    removed = await cleanup_processed_outbox(cutoff)
    if removed:
        logger.info("清理过期推送审计回执 %s 条", removed)
    await cleanup_dead_outbox()


async def purge_old_logs(days: int | None = None) -> tuple[int, int]:
    """Apply the unified retention policy and legacy-file cleanup once.

    The ring body is trimmed in 1000-row batches; old execution metadata and
    pre-ring file mirrors are removed with the same cutoff.  The remaining old
    Ring log rows are the only execution output source after TD-19b.
    a read-only fallback until their row is deleted.
    """
    retention = (
        ring_log.get_retention_days()
        if days is None
        else max(1, min(365, int(days)))
    )
    cutoff = utcnow() - timedelta(days=retention)
    ring_removed = await asyncio.to_thread(ring_log.trim_retention, retention)
    rows_removed = await _purge_legacy_execution_rows(cutoff)
    await _purge_push_tables(cutoff)
    files_removed = await asyncio.to_thread(_prune_log_files, cutoff)
    if ring_removed or rows_removed or files_removed:
        logger.info(
            "清理过期日志：环形日志 %s 条，历史记录 %s 条，旧文件 %s 个（保留 %s 天）",
            ring_removed,
            rows_removed,
            files_removed,
            retention,
        )
    return rows_removed, files_removed


async def delete_execution_history(
    db: AsyncSession, module_id: int | None = None, *, include_running: bool = False,
) -> int:
    """Delete a fixed snapshot in the caller's transaction, before other writes."""
    stmt = select(ExecutionLog.id)
    if module_id is not None:
        stmt = stmt.where(ExecutionLog.module_id == module_id)
    if not include_running:
        stmt = stmt.where(ExecutionLog.status != STATUS_RUNNING)
    ids = list((await db.execute(stmt)).scalars())
    if not ids:
        return 0

    # The ring writer has its own SQLite connection. Never wait for it after
    # acquiring the transaction's write lock, even between delete batches.
    await ring_log.flush_async()
    removed = 0
    for start in range(0, len(ids), _BATCH):
        batch = ids[start : start + _BATCH]
        await ring_log.delete_execution_bodies(db, batch)
        result = await db.execute(delete(ExecutionLog).where(ExecutionLog.id.in_(batch)))
        removed += result.rowcount or 0
    return removed


async def purge_all_logs(module_id: int | None = None) -> int:
    async with SessionLocal() as db:
        removed = await delete_execution_history(db, module_id, include_running=True)
        await db.commit()
        return removed


def remove_empty_log_dirs() -> None:
    base = settings.logs_dir / "executions"
    if not base.exists():
        return
    for directory in sorted(
        [item for item in base.iterdir() if item.is_dir()],
        key=lambda item: item.name,
    ):
        try:
            if not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue
