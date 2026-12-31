"""Exercise driver publication and async reads against a private registry."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.push_drivers.base import DriverLoadError
from app.push_drivers.registry import DriverRegistry
from app.routers import push as routes
from app.services import push


@pytest.fixture
def registry(tmp_path, monkeypatch):
    driver = DriverRegistry()
    driver._root = tmp_path
    monkeypatch.setattr(routes, "driver_registry", driver)
    monkeypatch.setattr(push, "driver_registry", driver)
    install(driver, "1")
    return driver


def install(driver, version):
    source = f'def send(config, title, body):\n    return {{"sent": True, "response": "{version}"}}'
    return driver.install(source.encode(), filename="test.py", key="example", name="test", version=version)


async def assert_active(registry, version):
    current = await asyncio.to_thread(registry.list_drivers)
    assert [item["version"] for item in current if item["key"] == "example"] == [version]
    assert (await registry.send("example", {}, "subject", "body"))["response"] == version
    if "example" in registry._records:
        assert registry._records["example"].version == version


@pytest.mark.parametrize("action", ["install", "rollback"])
@pytest.mark.parametrize("failure", ["write", "replace", "import"])
async def test_failed_publication_preserves_memory_files_and_restart(registry, monkeypatch, action, failure):
    if action == "rollback":
        await asyncio.to_thread(install, registry, "2")
    old = "1" if action == "install" else "2"
    root = registry._root / "example"
    original = await asyncio.to_thread((root / "active.json").read_bytes)
    write, replace = Path.write_text, os.replace

    def corrupt(path, text, *args, **kwargs):
        if path.parent == root and "active" in path.name:
            write(path, text[:4], *args, **kwargs)
            raise OSError("short write")
        return write(path, text, *args, **kwargs)

    def fail_replace(src, dest, *args, **kwargs):
        if Path(dest) == root / "active.json":
            assert Path(src).parent == root
            assert (root / "active.json").read_bytes() == original
            raise OSError("replace failed")
        return replace(src, dest, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "write":
            patch.setattr(Path, "write_text", corrupt)
        elif failure == "replace":
            patch.setattr(os, "replace", fail_replace)
        else:
            patch.setattr(registry, "_load_module", Mock(side_effect=DriverLoadError("bad driver")))
        with pytest.raises((OSError, DriverLoadError)):
            if action == "install":
                await asyncio.to_thread(install, registry, "2")
            else:
                await asyncio.to_thread(registry.rollback, "example", "1")
    assert await asyncio.to_thread((root / "active.json").read_bytes) == original
    assert await asyncio.to_thread(lambda: {p.name for p in root.iterdir()}) == (
        {"1", "active.json"} if action == "install" else {"1", "2", "active.json"}
    )
    await assert_active(registry, old)
    cold = await asyncio.to_thread(DriverRegistry)
    cold._root = registry._root
    await assert_active(cold, old)
    if action == "install":
        await asyncio.to_thread(install, registry, "2")
        await assert_active(registry, "2")
    else:
        await asyncio.to_thread(registry.rollback, "example", "1")
        await assert_active(registry, "1")


@pytest.mark.parametrize("operation", ["list", "delete", "send", "config"])
async def test_driver_lock_does_not_block_event_loop(registry, monkeypatch, operation):
    entered, release = threading.Event(), threading.Event()
    reads = Mock(wraps=registry.list_drivers)
    monkeypatch.setattr(registry, "list_drivers", reads)
    monkeypatch.setattr(routes, "load_push_config", AsyncMock(return_value={"channel": "example", "config": {}}))
    registry._modules.clear()

    def publish():
        with registry._lock:
            entered.set()
            released = release.wait(2)
            install(registry, "2")
            if operation == "send":
                registry._modules.clear()  # cold read must load the published version
            return released

    publisher = asyncio.create_task(asyncio.to_thread(publish))
    assert await asyncio.to_thread(entered.wait, 2)
    if operation == "list":
        request = routes.list_push_drivers()
    elif operation == "delete":
        request = routes.delete_push_driver("example", db=None)
    elif operation == "config":
        request = routes.get_push_config(db=None)
    else:
        request = registry.send("example", {}, "subject", "body")
    task = asyncio.create_task(request)
    try:
        await asyncio.sleep(0.02)
        responsive = not task.done()
    finally:
        release.set()
        released = await publisher
        response, = await asyncio.gather(task, return_exceptions=True)
    assert responsive and released
    if operation == "delete":
        assert isinstance(response, HTTPException) and response.status_code == 409
    elif operation == "list":
        assert [r["version"] for r in response if r["key"] == "example"] == ["2"]
    elif operation == "config":
        assert any(r["version"] == "2" for r in response.channels if r["channel"] == "example")
    else:
        assert response["response"] == "2"
    assert reads.call_count == int(operation != "send")
    await assert_active(registry, "2")


async def test_delete_checks_a_single_snapshot(registry, monkeypatch):
    reads = Mock(wraps=registry.list_drivers)
    monkeypatch.setattr(registry, "list_drivers", reads)
    monkeypatch.setattr(routes, "load_push_config", AsyncMock(return_value={"channel": "none"}))
    for key, status in [("bark", 400), ("absent", 404)]:
        with pytest.raises(HTTPException) as exc:
            await routes.delete_push_driver(key, db=None)
        assert exc.value.status_code == status
    await routes.delete_push_driver("example", db=None)
    assert reads.call_count == 3
    assert not await asyncio.to_thread((registry._root / "example").exists)


async def test_install_copy_failure_preserves_old_driver(registry, monkeypatch):
    import shutil

    def copy_partial(_source, target, **_kwargs):
        target.mkdir(exist_ok=True)
        (target / "manifest.json").write_text(json.dumps({"key": "example"}))
        raise OSError("copy aborted")

    monkeypatch.setattr(shutil, "copytree", copy_partial)
    with pytest.raises((DriverLoadError, OSError)):
        await asyncio.to_thread(install, registry, "2")
    assert not await asyncio.to_thread((registry._root / "example" / "2").exists)
    await assert_active(registry, "1")


async def test_config_save_and_mask_use_one_driver_snapshot(registry, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.models import Base, User
    from app.schemas import PushConfigUpdate

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as db:
            db.add(User(id=1, username="owner", password_hash="unused"))
        loop_thread = threading.get_ident()
        calls = []
        def read():
            calls.append(threading.get_ident())
            return [{"key": "example", "version": "1", "name": "Demo", "builtin": False,
                     "fields": [{"key": "value", "label": "field", "secret": True, "required": True}]}]
        monkeypatch.setattr(registry, "list_drivers", read)
        monkeypatch.setattr(routes, "invalidate_all_sessions", AsyncMock())
        context = SimpleNamespace(session=SimpleNamespace(id=3))
        async with factory() as db:
            for value in ("test-value", ""):
                response = await routes.update_push_config(
                    PushConfigUpdate(channel="example", config={"value": value}),
                    SimpleNamespace(id=1), context, db,
                )
                assert response.config == {"value": push.mask_secret("test-value")}
                assert (await push.load_push_config(db))["config"] == {"value": "test-value"}
        assert len(calls) == 2 and loop_thread not in calls
    finally:
        await engine.dispose()


@pytest.mark.parametrize("key", ["none", "bark", "dingtalk", "pushplus", "serverchan", "feishu"])
def test_reject_reserved_driver_names(registry, key):
    from app.push_drivers.base import DriverValidationError

    with pytest.raises(DriverValidationError, match="内置渠道"):
        registry.install(b"def send(*args): return {}", filename="demo.py", key=key)
    assert not (registry._root / key).exists()


@pytest.mark.parametrize("move", [False, True])
async def test_delete_reports_failed_move_or_cleanup(registry, monkeypatch, move):
    import shutil

    monkeypatch.setattr(routes, "load_push_config", AsyncMock(return_value={"channel": "none"}))
    with monkeypatch.context() as mp:
        if move:
            mp.setattr(os, "replace", Mock(side_effect=OSError("cannot move")))
            with pytest.raises(HTTPException) as exc:
                await routes.delete_push_driver("example", db=None)
            assert exc.value.status_code == 500
        else:
            mp.setattr(shutil, "rmtree", Mock(side_effect=OSError("cleanup failed")))
            response = await routes.delete_push_driver("example", db=None)
            assert "待清理" in response["message"]
    if move:
        await assert_active(registry, "1")
    else:
        assert "example" not in registry._modules
        assert not any(item["key"] == "example" for item in await registry.list_drivers_async())
        assert len(list(registry._root.glob(".removed-*"))) == 1


async def test_deleted_driver_cannot_be_saved_from_stale_snapshot(registry, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.models import Base, User

    engine = create_async_engine(f"sqlite+aiosqlite:///{registry._root / 'config.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as db:
            db.add(User(id=1, username="owner", password_hash="unused"))
        old = await asyncio.to_thread(push.channel_specs)
        entered, release = asyncio.Event(), asyncio.Event()
        load = routes.load_push_config

        async def paused(db):
            result = await load(db)
            entered.set()
            await release.wait()
            return result

        monkeypatch.setattr(routes, "load_push_config", paused)
        async with factory() as reader, factory() as writer, asyncio.timeout(4):
            remove = asyncio.create_task(routes.delete_push_driver("example", reader))
            await entered.wait()
            save = asyncio.create_task(push.save_push_config(writer, "example", {}, "t", "b", specs=old))
            await asyncio.sleep(0)
            assert not save.done()
            release.set()
            await remove
            with pytest.raises(push.PushConfigError, match="不支持"):
                await save
            assert (await load(writer))["channel"] == "none"
    finally:
        await engine.dispose()
