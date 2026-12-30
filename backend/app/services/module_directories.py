"""Coordinate the catalog snapshot with module directory changes in this process."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from ..config import settings
from ..models import Module
from .lock_registry import KeyLockRegistry


class DirectoryConflictError(RuntimeError):
    """A different module already owns the requested installation directory."""


class DirectoryChanges:
    def __init__(self) -> None:
        self.generation = 0
        self._locks = KeyLockRegistry[Path]()
        self._pending: dict[Path, Callable[[], Coroutine[Any, Any, bool]]] = {}

    def defer_recovery(self, recover: Callable[[], Coroutine[Any, Any, bool]]) -> None:
        # Only the current lock owner may defer work. Later writers must resolve it first.
        self._pending[settings.modules_dir] = recover

    @asynccontextmanager
    async def lock(self) -> AsyncIterator[None]:
        root = settings.modules_dir
        async with self._locks.get(root):
            if recover := self._pending.get(root):
                try:
                    await finish_before_cancel(recover())
                    del self._pending[root]
                finally:
                    self.generation += 1
            yield

    @asynccontextmanager
    async def mutation(self) -> AsyncIterator[None]:
        async with self.lock():
            try:
                yield
            finally:
                # A scanner may also have observed an intermediate rename that rolled back.
                self.generation += 1


directory_changes = DirectoryChanges()


async def finish_before_cancel[T](operation: Coroutine[Any, Any, T]) -> T:
    """Never race rollback or file cleanup against an in-flight worker or COMMIT."""
    task = asyncio.create_task(operation)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            # Read the result below so a concurrent cancellation is not lost.
            break
    if cancelled is not None:
        raise cancelled from (None if task.cancelled() else task.exception())
    return task.result()


def owns_directory(directory: str) -> ColumnElement[bool]:
    """SQL equivalent of (module.directory_name or module.key) == directory."""
    fallback = Module.directory_name.is_(None) | (Module.directory_name == "")
    return (Module.directory_name == directory) | (fallback & (Module.key == directory))


async def require_exclusive_directory(db: AsyncSession, key: str, directory: str) -> None:
    other = await db.scalar(
        select(Module.key).where(owns_directory(directory), Module.key != key).limit(1)
    )
    if other is not None:
        raise DirectoryConflictError(f"物理目录 {directory} 已被模块 {other} 占用")
