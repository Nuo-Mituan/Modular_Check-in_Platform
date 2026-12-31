"""Push settings share a singleton row across independent transactions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.crypto import mask_secret, parameter_cipher
from app.models import Base, PushConfig, User
from app.services import push


@pytest.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'push.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as db:
            db.add(User(id=1, username="tester", password_hash="unused"))
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def legacy(sessions) -> str:
    token = parameter_cipher._fernet.encrypt(b'{"key":"old-value"}').decode()
    async with sessions.begin() as db:
        db.add(PushConfig(id=1, channel="bark", config_encrypted=token))
    return token


@pytest.mark.parametrize("channel", ["bark", "pushplus", "deleted"])
async def test_legacy_reader_reloads_concurrent_save(sessions, legacy, monkeypatch, channel) -> None:
    paused, resume = asyncio.Event(), asyncio.Event()
    owner = push.owner_user_id
    async with sessions() as reader, sessions() as writer:
        cached = await reader.get(PushConfig, 1)
        assert cached.config_encrypted == legacy

        async def wait_after_read(db: AsyncSession) -> int:
            if db is reader:
                paused.set()
                await resume.wait()
            return await owner(db)

        monkeypatch.setattr(push, "owner_user_id", wait_after_read)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            read_task = group.create_task(push.load_push_config(reader))
            await paused.wait()
            if channel == "deleted":
                await writer.execute(delete(PushConfig))
                await writer.commit()
                expected = await push.load_push_config(writer)
            else:
                fields: dict[str, object] = {"key" if channel == "bark" else "token": "new-value"}
                expected = await push.save_push_config(writer, channel, fields, "title", "body")
            resume.set()
        assert read_task.result() == expected
        if channel == "deleted":
            assert await reader.get(PushConfig, 1) is None
        else:
            assert cached.channel == channel and cached.title_template == "title"
            assert parameter_cipher.is_v2(cached.config_encrypted)
    async with sessions() as check:
        assert await push.load_push_config(check) == expected


@pytest.mark.parametrize("flushed", [False, True])
async def test_legacy_upgrade_does_not_commit_caller(sessions, legacy, flushed) -> None:
    async with sessions(autoflush=True) as db:
        user = await db.get(User, 1)
        user.username = "uncommitted"
        if flushed:
            await db.flush()
        async with asyncio.timeout(3):
            assert (await push.load_push_config(db))["config"] == {"key": "old-value"}
        assert user.username == "uncommitted"
        if not flushed:
            assert user in db.dirty
        await db.rollback()
    async with sessions() as check:
        assert (await check.get(User, 1)).username == "tester"
        if not flushed:
            assert parameter_cipher.is_v2((await check.get(PushConfig, 1)).config_encrypted)
        assert (await push.load_push_config(check))["config"] == {"key": "old-value"}
    async with sessions() as check:
        assert parameter_cipher.is_v2((await check.get(PushConfig, 1)).config_encrypted)


@pytest.mark.parametrize("channel_first", [False, True])
async def test_concurrent_first_saves_preserve_both_settings(sessions, channel_first) -> None:
    async def save_channel(db: AsyncSession) -> dict[str, object]:
        return await push.save_push_config(db, "bark", {"key": "new-value"}, "title", "body")

    async def save_timeout(db: AsyncSession) -> dict[str, object]:
        return await push.save_unified_settings(db, timeout_enabled=True, timeout_time="20:10")

    first, second = (save_channel, save_timeout) if channel_first else (save_timeout, save_channel)
    paused, resume = asyncio.Event(), asyncio.Event()

    async def wait_for_commit(_driver) -> None:
        paused.set()
        await resume.wait()

    async with sessions() as early, sessions() as late:
        # Pause the second writer just before SQLite executes its first INSERT.
        connection = await late.connection()

        @event.listens_for(connection.sync_connection, "before_cursor_execute")
        def delay_insert(conn, _cursor, _statement, _parameters, context, _many) -> None:
            if context.isinsert:
                conn.connection.dbapi_connection.run_async(wait_for_commit)

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            delayed = group.create_task(second(late))
            await paused.wait()
            saved = await first(early)
            resume.set()
        channel, timeout = (saved, delayed.result()) if channel_first else (delayed.result(), saved)
        assert channel["config"] == {"key": "new-value"}
        assert timeout == {"timeout_enabled": True, "timeout_time": "20:10"}
    async with sessions() as check:
        assert list(await check.scalars(select(PushConfig.id))) == [1]
        config = await push.load_push_config(check)
        assert config["channel"] == "bark" and config["config"] == channel["config"]
        assert (config["title_template"], config["body_template"]) == ("title", "body")
        assert await push.load_unified_settings(check) == timeout


async def test_settings_updates_refresh_cached_row_and_preserve_masked_secret(sessions) -> None:
    async with sessions() as db:
        saved = await push.save_push_config(db, "bark", {"key": "new-value"}, "title", "body")
        public = push.public_push_config(saved)
        assert public["config"] == {"key": mask_secret("new-value")}
        cached = await db.get(PushConfig, 1)
        token = cached.config_encrypted
        assert parameter_cipher.is_v2(token)
        assert saved["updated_at"] == cached.updated_at
        await push.save_unified_settings(db, timeout_enabled=True, timeout_time="20:10")
        assert cached.unified_timeout_time == "20:10" and cached.config_encrypted == token
        await push.save_push_config(db, "bark", {"key": mask_secret("new-value")}, "changed", "body")
        assert cached.title_template == "changed" and cached.unified_timeout_enabled
    async with sessions() as check:
        assert (await push.load_push_config(check))["config"] == {"key": "new-value"}
        assert (await push.load_unified_settings(check))["timeout_time"] == "20:10"


async def test_timeout_save_keeps_pending_template_change(sessions, legacy) -> None:
    async with sessions() as db:
        row = await db.get(PushConfig, 1)
        row.title_template = "pending title"
        assert (await push.load_push_config(db))["title_template"] == "pending title"
        await push.save_unified_settings(db, timeout_enabled=True, timeout_time="21:30")
    async with sessions() as check:
        stored = await check.get(PushConfig, 1)
        assert stored.title_template == "pending title"
        assert stored.config_encrypted == legacy
        assert stored.unified_timeout_time == "21:30"


async def test_optional_plain_field_clears_while_masked_secret_survives(sessions, monkeypatch):
    specs = [{"channel": "example", "fields": [
        {"key": "label", "secret": False, "required": False},
        {"key": "token", "secret": True, "required": True, "label": "token"},
    ]}]
    monkeypatch.setattr(push, "channel_specs", lambda: specs)
    async with sessions() as db:
        config = {"label": "old", "token": "example-value"}
        await push.save_push_config(db, "example", config, "t", "b")
        same = await push.save_push_config(db, "example", {}, "t", "b")
        assert same["config"] == config
        await push.save_push_config(db, "example", {
            "label": "", "token": mask_secret(config["token"])
        }, "t", "b")
    async with sessions() as db:
        assert (await push.load_push_config(db))["config"] == {"token": "example-value"}
