"""Coordinate ZIP publication with the catalog transaction and startup recovery."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..models import AppSetting, Module
from ..module_loader import DatabaseUnavailableError, ScanPublication, SyncResult
from .execution import module_operation_guard
from .auth_sessions import invalidate_all_sessions
from .module_directories import (
    DirectoryConflictError,
    directory_changes,
    finish_before_cancel,
    require_exclusive_directory,
)
from .module_upload import (
    UPLOAD_MARKER_PREFIX,
    UPLOAD_TOKEN,
    ModuleUploadError,
    StagedModule,
    UploadedArchive,
    inspect_archive,
    recover_staged_directories,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UploadTarget:
    key: str
    directory: str
    identity: tuple[int, datetime] | None

    def validate(self, result: SyncResult, module: Module | None) -> None:
        errors = [
            reason
            for key, reason in result.invalid
            if key == self.key or result.invalid_directories.get(key, key) == self.directory
        ]
        if module is not None and module.load_error:
            errors.append(module.load_error)
        if errors:
            raise ModuleUploadError("模块同步失败：" + "；".join(dict.fromkeys(errors)))
        if (
            module is None
            or module.key != self.key
            or (module.directory_name or module.key) != self.directory
        ):
            raise ModuleUploadError("模块同步失败：模块标识或物理目录与上传目标不一致")
        if self.identity is not None and self.identity != (module.id, module.created_at):
            raise DirectoryConflictError("模块已被替换，请刷新后重试上传")


@dataclass(frozen=True)
class InstalledModule:
    target: UploadTarget
    result: SyncResult
    cancelled: asyncio.CancelledError | None


async def _resolve_target(db: AsyncSession, key: str) -> UploadTarget:
    # Select columns directly so an earlier ORM lookup cannot hide a remapping.
    row = (
        await db.execute(
            select(Module.id, Module.created_at, Module.directory_name).where(Module.key == key)
        )
    ).one_or_none()
    directory = (row.directory_name if row else None) or key
    await require_exclusive_directory(db, key, directory)
    return UploadTarget(key, directory, (row.id, row.created_at) if row else None)


async def _confirmed(sessions: async_sessionmaker[AsyncSession], staged: StagedModule) -> bool:
    for _ in range(2):
        try:
            async with sessions() as check:
                marker = await check.get(AppSetting, staged.marker)
                return marker is not None and marker.value == staged.target.name
        except SQLAlchemyError as exc:
            last_error = exc
    raise DatabaseUnavailableError("无法确认模块安装事务，暂存目录已保留") from last_error


async def _finish_staged(
    sessions: async_sessionmaker[AsyncSession],
    staged: StagedModule,
    committed: bool | None,
) -> bool:
    if committed is None:
        committed = await _confirmed(sessions, staged)
    if not committed:
        await asyncio.to_thread(staged.finish, False)
        return False
    try:
        await asyncio.to_thread(staged.finish, True)
        async with sessions.begin() as cleanup:
            await cleanup.execute(delete(AppSetting).where(AppSetting.key == staged.marker))
    except (OSError, SQLAlchemyError):
        logger.exception("模块已提交，暂存目录或安装标记将在启动时清理：%s", staged.stage)
    return True


async def _finalize(
    db: AsyncSession,
    staged: StagedModule,
    publication: ScanPublication,
    *,
    failed: bool,
) -> None:
    sessions = async_sessionmaker(bind=db.bind)
    # A lost acknowledgement is ambiguous only after an actual COMMIT attempt.
    outcome = (
        None
        if publication.result is not None and not publication.committed
        else publication.committed
    )
    finish = partial(_finish_staged, sessions, staged, outcome)
    try:
        if failed:
            try:
                await db.rollback()
            except SQLAlchemyError:
                logger.exception("上传事务回滚失败，丢弃原连接后核对提交结果")
                await db.invalidate()
        publication.committed = await finish()
    except (DatabaseUnavailableError, OSError, SQLAlchemyError):
        # Keep both trees. A later scan, deletion or installation must resolve this first.
        directory_changes.defer_recovery(finish)
        raise


async def install_and_sync(
    db: AsyncSession,
    upload: UploadedArchive,
    requested_name: str | None,
    overwrite: bool,
    *,
    sync: Callable[..., Awaitable[SyncResult]],
    user_id: int,
    session_id: int,
) -> InstalledModule:
    archive = await finish_before_cancel(
        asyncio.to_thread(
            inspect_archive,
            upload.file,
            upload.filename or "module.zip",
            requested_name,
        )
    )
    target = await _resolve_target(db, archive.key)
    staged = StagedModule.create(target.directory)
    installed = target

    async def prepare(session: AsyncSession, result: SyncResult) -> None:
        nonlocal installed
        module = next((row for row in result.modules if row.key == target.key), None)
        target.validate(result, module)
        assert module is not None
        installed = UploadTarget(target.key, target.directory, (module.id, module.created_at))
        session.add(AppSetting(key=staged.marker, value=target.directory))
        await invalidate_all_sessions(session, user_id, exclude_session_id=session_id)

    publication = ScanPublication(prepare)
    started = False
    failure: Exception | asyncio.CancelledError | None = None
    try:
        await finish_before_cancel(asyncio.to_thread(staged.extract, upload.file, archive))
        guard = (module_operation_guard(target.identity[0], busy_message="模块正在执行，请稍后再覆盖")
                 if target.identity is not None else nullcontext())
        async with guard, directory_changes.mutation():
            started = True
            try:
                if await _resolve_target(db, archive.key) != target:
                    raise DirectoryConflictError("模块目录映射已变更，请刷新后重试上传")
                await finish_before_cancel(
                    asyncio.to_thread(staged.publish, archive.key, overwrite)
                )
                await sync(db, publication=publication)
            except (Exception, asyncio.CancelledError) as exc:
                failure = exc
            try:
                await finish_before_cancel(
                    _finalize(db, staged, publication, failed=failure is not None)
                )
            except asyncio.CancelledError as exc:
                failure = exc
    finally:
        if not started:
            await finish_before_cancel(asyncio.to_thread(staged.finish, False))

    if not publication.committed or publication.result is None:
        if failure is not None:
            raise failure
        raise ModuleUploadError("扫描未确认上传目标，已撤销安装")
    if failure is not None:
        publication.result.session_rebuilt = True
        if not isinstance(failure, asyncio.CancelledError):
            logger.warning("模块已提交，使用新会话完成安装：%s", target.key, exc_info=failure)
    cancelled = failure if isinstance(failure, asyncio.CancelledError) else None
    return InstalledModule(installed, publication.result, cancelled)


async def recover_module_uploads(db: AsyncSession) -> None:
    """Finish interrupted installs before a startup scan can adopt an uncommitted tree."""
    async with directory_changes.mutation():
        rows = await db.execute(
            select(AppSetting.key, AppSetting.value).where(
                AppSetting.key.startswith(UPLOAD_MARKER_PREFIX, autoescape=True),
            )
        )
        committed = {
            key: value
            for key, value in rows
            if UPLOAD_TOKEN.fullmatch(key.removeprefix(UPLOAD_MARKER_PREFIX))
        }
        await finish_before_cancel(asyncio.to_thread(recover_staged_directories, committed))
        if committed:
            await db.execute(delete(AppSetting).where(AppSetting.key.in_(list(committed))))
            await db.commit()
