"""Hard deletion under the caller's group, execution and parameter locks."""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import Module, ModuleGroup, ModuleGroupMember, ModuleSchedule, PushBatch, PushPool
from ..module_loader import ModuleConfigError, get_module_physical_path
from . import module_groups
from .chrome_sync import delete_module_sync, invalidate_module_support
from .maintenance import delete_execution_history
from .module_directories import require_exclusive_directory
from .module_retries import cancel_retry
from .push_pool import detach_group_placeholders_for_module
from .push_state import _refresh_batch_counts, invalidate_report_time, plan_is_frozen
from .push_time import cycle_id_for

logger = logging.getLogger(__name__)


class ModuleDeletionError(RuntimeError):
    """The delete did not commit."""


@dataclass(frozen=True)
class CommittedDeletion:
    trash_path: Path | None
    cancelled: asyncio.CancelledError | None


def _deletion_directory(module: Module) -> Path | None:
    root = settings.modules_dir.resolve()
    physical = get_module_physical_path(module)
    entry = root / (module.directory_name or module.key)
    if entry.is_symlink() or physical.parent != root:
        raise ModuleConfigError("模块目录路径不合法")
    return physical if physical.exists() else None


async def _remove_rows(db: AsyncSession, module: Module) -> None:
    # Drain the independent SQLite writer before taking any write lock. The
    # caller excludes active runs, so even abandoned running rows can go.
    await delete_execution_history(db, module.id, include_running=True)
    await delete_module_sync(db, module.id)
    await module_groups.reset_execution_stats_for_module(db, module.id)
    await detach_group_placeholders_for_module(db, module.id)
    await cancel_retry(db, module.id)
    affected = list(await db.scalars(select(PushBatch).where(
        PushBatch.cycle_id.in_(select(PushPool.cycle_id).where(PushPool.module_id == module.id)),
    )))
    for model in (ModuleSchedule, PushPool, ModuleGroupMember):
        await db.execute(delete(model).where(model.module_id == module.id))
    await db.execute(
        update(ModuleGroup)
        .where(ModuleGroup.icon_module_id == module.id)
        .values(icon_module_id=None)
    )
    await db.delete(module)
    await db.flush()
    for batch in affected:
        await _refresh_batch_counts(db, batch)
        if batch.cycle_id == cycle_id_for() and not plan_is_frozen(batch):
            await invalidate_report_time(db, batch.cycle_id)


async def delete_module_data(
    db: AsyncSession,
    module: Module,
    *,
    delete_files: bool,
) -> CommittedDeletion:
    """Roll back on failure. Once COMMIT starts, wait for its actual outcome."""
    key = module.key
    physical = None
    if delete_files:
        await require_exclusive_directory(db, key, module.directory_name or key)
        physical = await asyncio.to_thread(_deletion_directory, module)
    trash_path: Path | None = None
    cancelled = None
    try:
        await _remove_rows(db, module)
        if physical is not None:
            staged = physical.parent / f".trash-{key}-{uuid.uuid4().hex[:8]}"
            move = asyncio.create_task(asyncio.to_thread(physical.rename, staged))
            try:
                trash_path = await asyncio.shield(move)
            except asyncio.CancelledError:
                # The worker can still complete rename after the request stops.
                trash_path = await move
                raise
            except OSError as exc:
                raise ModuleDeletionError("无法移动模块目录，删除已取消") from exc
        commit = asyncio.create_task(db.commit())
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError as exc:
            await commit
            cancelled = exc  # propagate only after post-commit cleanup
    except (Exception, asyncio.CancelledError) as exc:
        try:
            await db.rollback()
        finally:
            if trash_path is not None and physical is not None:
                try:
                    await asyncio.to_thread(trash_path.rename, physical)
                except OSError as restore_error:
                    logger.exception("数据库删除失败且无法恢复模块目录：%s", trash_path)
                    raise ModuleDeletionError(
                        "数据库删除失败，模块目录需手动恢复，请查看服务日志"
                    ) from restore_error
        if isinstance(exc, (ModuleDeletionError, asyncio.CancelledError)):
            raise
        raise ModuleDeletionError("数据库删除失败，模块目录已保留") from exc

    invalidate_module_support(key)
    return CommittedDeletion(trash_path, cancelled)


async def clean_staged_directory(trash_path: Path | None) -> bool:
    if trash_path is not None:
        try:
            await asyncio.to_thread(shutil.rmtree, trash_path)
        except OSError:
            logger.exception("模块数据库已删除，但物理目录清理失败：%s", trash_path)
            return False
    return True
