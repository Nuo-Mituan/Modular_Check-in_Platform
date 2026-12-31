"""Async database engine, session factory and bootstrap helpers."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from .config import settings
from .models import Base

logger = logging.getLogger(__name__)

_connect_args: dict[str, object] = {}
if settings.sqlalchemy_url.startswith("sqlite"):
    _connect_args = {"timeout": 30}

_pool_kwargs: dict[str, object] = {}
if settings.sqlalchemy_url.startswith("sqlite"):
    # SQLAlchemy 2.1 changed the async SQLite default from NullPool to
    # AsyncAdaptedQueuePool. Keep one connection per checkout for SQLite so
    # WAL writes do not inherit a persistent multi-connection pool.
    _pool_kwargs["poolclass"] = NullPool

engine = create_async_engine(
    settings.sqlalchemy_url,
    echo=False,
    pool_pre_ping=True,
    connect_args=_connect_args,
    **_pool_kwargs,
)

if engine.dialect.name == "sqlite":
    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(connection, _record) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()


SessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def begin_sqlite_write(db: AsyncSession) -> None:
    """Start a real outer transaction in sqlite3 legacy transaction mode."""
    if not isinstance(db, AsyncSession) or db.get_bind().dialect.name != "sqlite":
        return
    connection = await db.connection()
    raw = await connection.get_raw_connection()
    if not raw.driver_connection.in_transaction:
        await connection.exec_driver_sql("BEGIN IMMEDIATE")


def _enable_sqlite_wal() -> None:
    """WAL greatly improves read/write concurrency for this small SQLite app."""
    if not settings.sqlalchemy_url.startswith("sqlite"):
        return
    db_file = settings.sqlite_file_path
    if db_file is None:
        return
    try:
        connection = sqlite3.connect(db_file, timeout=10)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
        finally:
            connection.close()
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        logger.warning("启用 SQLite WAL 失败：%s", exc)


async def init_db() -> None:
    await asyncio.to_thread(_enable_sqlite_wal)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    # Local import avoids a database <-> migration import cycle.
    from .migrations import migrate_schema

    await migrate_schema()
    await asyncio.to_thread(_secure_sqlite_files)
    # Ring tables/counter are part of the schema; initialization is idempotent
    # and also loads the Web-configured retention override.
    from .services.ring_log import ring_log

    from .async_utils import finish_before_cancel

    await finish_before_cancel(asyncio.to_thread(ring_log.initialize))


def _secure_sqlite_files() -> None:
    """SQLite stores passwords/cookies-adjacent data; keep it owner-only."""
    if not settings.sqlalchemy_url.startswith("sqlite"):
        return
    db_file = settings.sqlite_file_path
    if db_file is None:
        return
    for path in (db_file, db_file.with_name(db_file.name + "-wal"), db_file.with_name(db_file.name + "-shm")):
        try:
            if path.exists():
                path.chmod(0o600)
        except OSError:  # pragma: no cover
            pass


async def get_db() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def dispose_db() -> None:
    await engine.dispose()
