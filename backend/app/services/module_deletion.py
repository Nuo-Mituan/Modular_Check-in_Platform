"""Hard deletion under the caller's group, execution and parameter locks."""

from __future__ import annotations

import asyncio
import logging
import re
from functools import partial
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import settings
from ..models import AppSetting, Module, ModuleGroup, ModuleGroupMember, ModuleSchedule, PushBatch, PushPool
from ..module_loader import ModuleConfigError, get_module_physical_path
from . import module_groups
from .chrome_sync import delete_module_sync, invalidate_module_support
from .maintenance import delete_execution_history
from .module_directories import directory_changes, finish_before_cancel, require_exclusive_directory
from .module_retries import cancel_retry
from .push_pool import detach_group_placeholders_for_module
from .push_state import _refresh_batch_counts, invalidate_report_time, plan_is_frozen
from .push_time import cycle_id_for

logger = logging.getLogger(__name__)


class ModuleDeletionError(RuntimeError):
    """The deletion failed or requires recovery."""


@dataclass(frozen=True)
class CommittedDeletion:
    cleaned: bool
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


_DELETE_PREFIX = "module-delete:"
_TRASH = re.compile(r"\.trash-v2-([0-9a-f]{32})-([0-9]+)-([0-9]{20})-([a-zA-Z0-9][a-zA-Z0-9_-]{0,79})")


def _stage_path(module: Module, physical: Path, token: str) -> Path:
    # One rename records the operation, original owner and physical directory.
    stamp = module.created_at.strftime("%Y%m%d%H%M%S%f")
    return physical.with_name(f".trash-v2-{token}-{module.id}-{stamp}-{physical.name}")


def _restore(staged: Path, physical: Path) -> None:
    if not staged.exists():
        return
    if physical.exists() or physical.is_symlink() or staged.is_symlink():
        raise ModuleDeletionError("模块目录已变更，保留删除暂存目录供核对")
    staged.rename(physical)


async def _cleanup_committed(
    sessions: async_sessionmaker[AsyncSession], marker: str, staged: Path | None,
) -> bool:
    try:
        if staged is not None:
            try:
                await asyncio.to_thread(shutil.rmtree, staged)
            except FileNotFoundError:
                pass
        async with sessions.begin() as db:
            await db.execute(delete(AppSetting).where(AppSetting.key == marker))
        return True
    except (OSError, SQLAlchemyError):
        logger.exception("删除已提交，待启动时清理暂存目录或标记：%s", marker)
        return False


async def _recover_one(
    sessions: async_sessionmaker[AsyncSession], marker: str, staged: Path | None,
) -> bool:
    """Use a new transaction after a lost acknowledgement or process restart."""
    async with sessions() as db:
        receipt = await db.get(AppSetting, marker)
        if receipt is not None:
            if staged is not None and receipt.value != staged.name:
                raise ModuleDeletionError("删除确认记录与暂存目录不匹配")
        elif staged is not None:
            match = _TRASH.fullmatch(staged.name)
            if match is None:
                raise ModuleDeletionError("无法识别删除暂存目录")
            token, owner, _, directory = match.groups()
            module = await db.get(Module, int(owner))
            physical = staged.parent / directory
            if (module is None or (module.directory_name or module.key) != directory
                    or _stage_path(module, physical, token) != staged):
                raise ModuleDeletionError("模块身份已变更，保留删除暂存目录供核对")
            await asyncio.to_thread(_restore, staged, physical)
    if receipt is None:
        return False
    await _cleanup_committed(sessions, marker, staged)
    return True


async def recover_module_deletions(db: AsyncSession) -> None:
    """Ignore unrelated hidden directories and unidentifiable legacy names."""
    sessions = async_sessionmaker(bind=db.bind)
    async with directory_changes.mutation():
        stages = await asyncio.to_thread(lambda: list(settings.modules_dir.glob(".trash-v2-*")))
        pending: dict[str, Path | None] = {
            key: None for key in await db.scalars(select(AppSetting.key).where(
                AppSetting.key.startswith(_DELETE_PREFIX, autoescape=True)
            )) if re.fullmatch("[0-9a-f]{32}", key.removeprefix(_DELETE_PREFIX))
        }
        for staged in stages:
            match = _TRASH.fullmatch(staged.name)
            if match is not None:
                pending[_DELETE_PREFIX + match[1]] = staged
        for marker, path in pending.items():
            await finish_before_cancel(_recover_one(sessions, marker, path))


async def delete_module_data(
    db: AsyncSession, module: Module, *, delete_files: bool,
) -> CommittedDeletion:
    """The caller holds operation, plan and directory locks through resolution."""
    key, token = module.key, uuid.uuid4().hex
    marker = _DELETE_PREFIX + token
    physical = None
    if delete_files:
        await require_exclusive_directory(db, key, module.directory_name or key)
        physical = await asyncio.to_thread(_deletion_directory, module)
    staged = _stage_path(module, physical, token) if physical is not None else None
    sessions = async_sessionmaker(bind=db.bind)
    committed = cleaned = False
    cancelled = None

    async def settle(error: BaseException | None) -> None:
        nonlocal committed, cleaned
        if error is None:
            try:
                await db.commit()
            except (Exception, asyncio.CancelledError) as exc:
                error = exc
            else:
                committed = True
                cleaned = await _cleanup_committed(sessions, marker, staged)
        if not committed:
            recover = partial(_recover_one, sessions, marker, staged)
            try:
                try:
                    await db.rollback()
                except SQLAlchemyError:
                    await db.invalidate()
                committed = await recover()
            except (OSError, SQLAlchemyError, ModuleDeletionError) as exc:
                directory_changes.defer_recovery(recover)
                raise ModuleDeletionError("无法确认删除结果，已保留暂存目录等待恢复") from exc
            if not committed:
                if isinstance(error, (asyncio.CancelledError, ModuleDeletionError)):
                    raise error
                raise ModuleDeletionError("数据库删除失败，模块目录已保留") from error
            cleaned = staged is None or not await asyncio.to_thread(staged.exists)
            logger.warning("模块删除已提交，已通过独立会话确认：%s", key)
        invalidate_module_support(key)

    failure = None
    try:
        await _remove_rows(db, module)
        db.add(AppSetting(key=marker, value=staged.name if staged else "record"))
        if physical is not None and staged is not None:
            try:
                await finish_before_cancel(asyncio.to_thread(physical.rename, staged))
            except OSError as exc:
                raise ModuleDeletionError("无法移动模块目录，删除已取消") from exc
    except (Exception, asyncio.CancelledError) as exc:
        failure = exc
    try:
        await finish_before_cancel(settle(failure))
    except asyncio.CancelledError as exc:
        if not committed:
            raise
        cancelled = exc
    return CommittedDeletion(cleaned, cancelled)
