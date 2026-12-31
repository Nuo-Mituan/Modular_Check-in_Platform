"""Directory ownership, transaction outcome and interrupted ZIP installs."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import threading
import zipfile
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database, module_loader as loader
from app.config import settings
from app.models import AppSetting, AuthSession, Base, Module, User
from app.routers import modules
from app.services import bootstrap, module_upload
from app.timeutils import utcnow


@pytest.fixture
async def sessions(tmp_path, monkeypatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'upload.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(settings, "modules_dir", tmp_path / "modules")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    for service in (database, modules, bootstrap):
        monkeypatch.setattr(service, "SessionLocal", factory)
    monkeypatch.setattr(modules, "scheduler_service", SimpleNamespace(reconcile=AsyncMock()))
    monkeypatch.setattr(modules, "refresh_after_schedule_change", AsyncMock())
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as db:
            db.add(User(id=1, username="test", password_hash="unused"))
        yield factory
    finally:
        await engine.dispose()


def _reconcile_mock() -> AsyncMock:
    mock = modules.scheduler_service.reconcile
    assert isinstance(mock, AsyncMock)
    return mock


def archive(filename: str = "physical.zip", prefix: str = "", **config) -> UploadFile:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as out:
        out.writestr(prefix + "config.json", json.dumps({"name": "updated", **config}))
        out.writestr(prefix + "main.py", "async def run(params): return 'updated'")
    data.seek(0)
    return UploadFile(data, filename=filename)


async def install(db, upload: UploadFile, name: str | None = None, overwrite: bool = True):
    return await modules.upload_module(
        upload,
        name,
        overwrite,
        SimpleNamespace(id=1),
        SimpleNamespace(session=SimpleNamespace(id=7)),
        db,
    )


async def existing(sessions, key: str = "physical") -> Module:
    def write() -> None:
        folder = settings.modules_dir / "physical"
        folder.mkdir(parents=True)
        (folder / "config.json").write_text('{"name":"original"}')
        (folder / "main.py").write_text("async def run(params): return 'original'")

    await asyncio.to_thread(write)
    async with sessions.begin() as db:
        row = Module(
            key=key,
            name="original",
            directory_name="physical",
            enabled=True,
            start_time="07:30",
            end_time="09:25",
        )
        db.add(row)
    return row


async def assert_installation(sessions, expected: str | None) -> None:
    folder = settings.modules_dir / "physical"
    async with sessions() as db:
        rows = list(await db.scalars(select(Module)))
        assert not any(
            key.startswith("module_upload:") for key in await db.scalars(select(AppSetting.key))
        )
        if expected is None:
            assert not rows and not folder.exists()
        else:
            assert [row.name for row in rows] == [expected]
            assert rows[0].load_error is None
            runner = await loader.load_runner_async(rows[0].key, rows[0].directory_name)
            try:
                assert await runner.run({}) == expected
            finally:
                loader.unload_runner(runner)
    assert not list(settings.modules_dir.glob(".upload-*"))
    assert not list(settings.modules_dir.glob(".backup-*"))
    assert not list(settings.data_dir.glob("module-upload-*.zip"))


@pytest.mark.parametrize("rebuild,prefix", [(False, ""), (True, "physical/")])
async def test_first_install_publishes_once(sessions, monkeypatch, rebuild, prefix) -> None:
    scan = loader._sync_modules_locked
    publish = module_upload.StagedModule.publish
    published = []

    def record_publish(staged, *args):
        published.append(staged.target.name)
        publish(staged, *args)

    async with sessions() as original:

        async def first_attempt(db, **kwargs):
            if rebuild and db is original:
                await db.invalidate()
                raise loader.ModuleSessionError("rebuild")
            return await scan(db, **kwargs)

        monkeypatch.setattr(loader, "_sync_modules_locked", first_attempt)
        monkeypatch.setattr(module_upload.StagedModule, "publish", record_publish)
        upload = archive("ignored.zip" if prefix else "physical.zip", prefix)
        response = await install(original, upload, overwrite=False)
        assert response.module.key == response.module.physical_directory == "physical"
        assert not response.module.enabled
    assert published == ["physical"]
    _reconcile_mock().assert_awaited_once()
    await assert_installation(sessions, "updated")


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("phase", ["extracted", "moved", "published", "committed", "undo"])
async def test_startup_recovers_before_first_scan(sessions, overwrite, phase) -> None:
    owner = await existing(sessions, "oldAPI") if overwrite else None
    staged = module_upload.StagedModule.create("physical")

    def interrupt() -> None:
        upload = archive()
        with upload.file as stream:
            contents = module_upload.inspect_archive(stream, "physical.zip", None)
            staged.extract(stream, contents)
        if phase == "moved":
            if overwrite:
                os.replace(staged.target, staged.stage / "old")
            else:
                (staged.stage / "creating").touch()
        elif phase != "extracted":
            staged.publish(owner.key if owner else "physical", overwrite)
            if phase == "undo":
                os.replace(staged.target, staged.stage / "new")

    await asyncio.to_thread(interrupt)
    async with sessions.begin() as db:
        db.add(AppSetting(key="other_setting", value="untouched"))
        if phase == "committed":
            db.add(AppSetting(key=staged.marker, value=staged.target.name))
            if owner:
                (await db.get(Module, owner.id)).name = "updated"
            else:
                db.add(Module(key="physical", directory_name="physical", name="updated"))
    for _ in range(2):
        result = await bootstrap.initialize_modules()
        assert not result.invalid and result.added == 0
        if owner:
            assert [(row.id, row.key, row.start_time) for row in result.modules] == [
                (owner.id, owner.key, owner.start_time),
            ]
        await assert_installation(
            sessions, "updated" if phase == "committed" else "original" if owner else None
        )
    async with sessions() as db:
        assert (await db.get(AppSetting, "other_setting")).value == "untouched"


async def test_startup_retries_cleanup_after_commit(sessions, monkeypatch) -> None:
    await existing(sessions)
    remove = shutil.rmtree

    def fail_cleanup(path, *args, **kwargs):
        if Path(path).name.startswith(".upload-clean-"):
            raise OSError("temporarily busy")
        return remove(path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(shutil, "rmtree", fail_cleanup)
        async with sessions() as db:
            response = await install(db, archive())
            assert response.module.name == "updated"
    assert len(list(settings.modules_dir.glob(".upload-clean-*"))) == 1
    await bootstrap.initialize_modules()
    await assert_installation(sessions, "updated")


async def test_startup_stops_before_scheduling_an_unresolved_install(sessions, monkeypatch) -> None:
    from app import main

    await existing(sessions)
    staged = module_upload.StagedModule.create("physical")
    await asyncio.to_thread(staged.stage.mkdir)
    await asyncio.to_thread(os.replace, staged.target, staged.stage / "old")
    replace = os.replace

    def fail_restore(source, target):
        if Path(source) == staged.stage / "old":
            raise OSError("restore blocked")
        return replace(source, target)

    with monkeypatch.context() as context:
        context.setattr(os, "replace", fail_restore)
        context.setattr(main, "SessionLocal", sessions)
        for name in (
            "init_db",
            "patch_schema",
            "seed_admin",
            "wash_legacy_admin_credentials",
            "mark_stale_running_logs",
            "discard_interrupted_retries",
            "mark_stale_running_schedules",
            "purge_old_logs",
            "drain_push_outbox",
            "refresh_after_schedule_change",
            "dispose_db",
            "shutdown_background_tasks",
        ):
            context.setattr(main, name, AsyncMock())
        for name in (
            "install_redaction",
            "install_stdout_router",
            "hub",
            "ring_log",
            "modules",
            "flush_decay_state_on_shutdown",
        ):
            context.setattr(main, name, Mock())
        scheduler = Mock(scheduler=None, reconcile=AsyncMock(), reconcile_groups=AsyncMock())
        context.setattr(main, "scheduler_service", scheduler)
        with pytest.raises(RuntimeError, match="恢复模块安装"):
            async with main.lifespan(main.app):
                pytest.fail("unresolved installation reached the request loop")
        scheduler.start.assert_not_called()
        assert (staged.stage / "old" / "main.py").is_file()
    await bootstrap.initialize_modules()
    await assert_installation(sessions, "original")


async def test_startup_preserves_unrelated_files_and_settings(sessions) -> None:
    root = settings.modules_dir
    foreign = root / ".upload-manual"
    linked = root / (".upload-" + "a" * 32 + "-physical")
    await asyncio.to_thread(foreign.mkdir, parents=True)
    await asyncio.to_thread(linked.symlink_to, foreign, target_is_directory=True)
    async with sessions.begin() as db:
        db.add(AppSetting(key="module_upload:limit", value="10"))
        db.add(AppSetting(key="module_upload:" + "b" * 32, value="physical"))
    await bootstrap.initialize_modules()
    assert foreign.is_dir() and linked.is_symlink()
    async with sessions() as db:
        assert list(await db.scalars(select(AppSetting.key))) == ["module_upload:limit"]


@pytest.mark.parametrize("name,prefix", [(None, ""), (None, "physical/"), ("physical", "")])
async def test_all_upload_names_check_physical_owner(sessions, name, prefix) -> None:
    await existing(sessions, "oldAPI")
    upload = archive("ignored.zip" if prefix else "physical.zip", prefix)
    async with sessions() as db:
        with pytest.raises(HTTPException) as caught:
            await install(db, upload, name)
        assert caught.value.status_code == 409
        assert "oldAPI" in caught.value.detail
    assert upload.file.closed
    await assert_installation(sessions, "original")


async def test_mapped_owner_can_update_even_with_unrelated_scan_error(sessions) -> None:
    owner = await existing(sessions, "oldAPI")
    broken = settings.modules_dir / "broken"
    await asyncio.to_thread(broken.mkdir)
    await asyncio.to_thread((broken / "config.json").write_text, "{")
    async with sessions() as db:
        response = await install(db, archive(directory_name="physical"), "oldAPI")
        assert (response.module.id, response.module.key) == (owner.id, owner.key)
        assert response.module.physical_directory == "physical"
        assert response.module.enabled and response.module.start_time == "07:30"
        assert "默认禁用" not in response.message
    await assert_installation(sessions, "updated")


@pytest.mark.parametrize("missing", [True, False])
async def test_other_api_key_matching_target_directory_is_not_a_target_error(
    sessions, missing
) -> None:
    owner = await existing(sessions, "oldAPI")
    async with sessions.begin() as db:
        db.add(Module(key="physical", name="elsewhere", directory_name="elsewhere"))
    if not missing:
        broken = settings.modules_dir / "elsewhere"
        await asyncio.to_thread(broken.mkdir)
        await asyncio.to_thread((broken / "config.json").write_text, "{")
    async with sessions() as db:
        response = await install(db, archive(), "oldAPI")
        assert (response.module.id, response.module.name) == (owner.id, "updated")
        assert await db.scalar(select(Module.load_error).where(Module.key == "physical"))
    assert not list(settings.modules_dir.glob(".upload-*"))


async def test_upload_rejects_manifest_for_another_directory(sessions) -> None:
    await existing(sessions)
    async with sessions() as db:
        with pytest.raises(HTTPException) as caught:
            await install(db, archive(directory_name="other"))
        assert caught.value.status_code == 400 and "directory_name" in caught.value.detail
    await assert_installation(sessions, "original")


async def test_upload_must_not_commit_an_implicit_legacy_rename(sessions) -> None:
    async with sessions.begin() as db:
        db.add(Module(key="oldAPI", name="original", directory_name="oldAPI", enabled=True))
    async with sessions() as db:
        with pytest.raises(HTTPException) as caught:
            await install(db, archive(directory_name="physical", legacy_key="oldAPI"))
        assert caught.value.status_code == 400
    async with sessions() as db:
        row = (await db.scalars(select(Module))).one()
        assert (row.key, row.directory_name, row.name) == ("oldAPI", "oldAPI", "original")
    assert not (settings.modules_dir / "physical").exists()
    assert not list(settings.modules_dir.glob(".upload-*"))


@pytest.mark.parametrize("rebuild", [False, True])
async def test_target_scan_errors_abort_before_commit(sessions, monkeypatch, rebuild) -> None:
    await existing(sessions, "oldAPI")
    scan = loader._sync_modules_locked
    async with sessions() as original:

        async def maybe_rebuild(db, **kwargs):
            if rebuild and db is original:
                await db.invalidate()
                raise loader.ModuleSessionError("rebuild")
            return await scan(db, **kwargs)

        def invalid_target(row, config):
            row.load_error = "invalid upload target"
            return row.load_error

        monkeypatch.setattr(loader, "_sync_modules_locked", maybe_rebuild)
        monkeypatch.setattr(loader, "_update_module_from_config", invalid_target)
        with pytest.raises(HTTPException) as caught:
            await install(original, archive(), "oldAPI")
        assert caught.value.status_code == 400 and "invalid upload target" in caught.value.detail
    _reconcile_mock().assert_not_awaited()
    await assert_installation(sessions, "original")


@pytest.mark.parametrize("overwrite", [True, False])
async def test_failed_scan_commit_restores_files(sessions, monkeypatch, overwrite) -> None:
    if overwrite:
        await existing(sessions)
    async with sessions.begin() as db:
        for sid in (7, 8):
            db.add(
                AuthSession(
                    id=sid,
                    user_id=1,
                    session_hash=str(sid),
                    expires_at=utcnow() + timedelta(days=1),
                )
            )
    async with sessions() as db:
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            await install(db, archive(), overwrite=overwrite)
    await assert_installation(sessions, "original" if overwrite else None)
    async with sessions() as db:
        assert set(await db.scalars(select(AuthSession.id))) == {7, 8}


@pytest.mark.parametrize(
    "issue", ["physical_error", "load_error", "wrong_key", "wrong_directory", "new_identity"]
)
async def test_validation_checks_target_before_any_commit(sessions, monkeypatch, issue) -> None:
    await existing(sessions, "oldAPI")
    mark_missing = loader._mark_missing_modules

    def change_result(index, seen, result):
        mark_missing(index, seen, result)
        (target,) = result.modules
        if issue == "physical_error":
            result.invalid.append(("physical", "physical directory failed"))
        elif issue == "load_error":
            target.load_error = "loading failed"
        elif issue == "wrong_key":
            target.key = "different"
        elif issue == "wrong_directory":
            target.directory_name = "elsewhere"
        else:
            target.created_at += timedelta(seconds=1)

    monkeypatch.setattr(loader, "_mark_missing_modules", change_result)
    async with sessions() as db:
        commit = AsyncMock(wraps=db.commit)
        monkeypatch.setattr(db, "commit", commit)
        with pytest.raises(HTTPException) as caught:
            await install(db, archive(), "oldAPI")
        assert caught.value.status_code == (409 if issue == "new_identity" else 400)
        commit.assert_not_called()
    _reconcile_mock().assert_not_called()
    await assert_installation(sessions, "original")


async def test_scan_discards_files_seen_during_rollback(sessions, monkeypatch) -> None:
    await existing(sessions)
    loop = asyncio.get_running_loop()
    committing, observed = asyncio.Event(), asyncio.Event()
    scan = loader.scan_modules

    def record_snapshot():
        items = scan()
        if committing.is_set() and items[0].config.name == "updated":
            loop.call_soon_threadsafe(observed.set)
        return items

    async def rollback():
        committing.set()
        await observed.wait()
        raise RuntimeError("commit failed")

    async with sessions() as reader, sessions() as writer:
        monkeypatch.setattr(loader, "scan_modules", record_snapshot)
        monkeypatch.setattr(writer, "commit", rollback)
        async with asyncio.timeout(5):
            task = asyncio.create_task(install(writer, archive()))
            await committing.wait()
            result = await loader.sync_modules(reader)
            with pytest.raises(RuntimeError, match="commit failed"):
                await task
        assert [row.name for row in result.modules] == ["original"]
    await assert_installation(sessions, "original")


@pytest.mark.parametrize("failure", ["commit_ack", "refresh", "reconcile"])
async def test_post_commit_failure_retries_without_republishing(
    sessions, monkeypatch, failure
) -> None:
    await existing(sessions)
    target = settings.modules_dir / "physical"
    replacements = []
    replace = os.replace

    def count(source, destination):
        if Path(destination) == target:
            replacements.append(source)
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", count)
    async with sessions() as db:
        commit = db.commit

        async def lost_ack():
            await commit()
            raise RuntimeError("lost acknowledgement")

        if failure == "commit_ack":
            monkeypatch.setattr(db, "commit", lost_ack)
        elif failure == "refresh":
            monkeypatch.setattr(
                db, "refresh", AsyncMock(side_effect=RuntimeError("refresh failed"))
            )
        else:
            _reconcile_mock().side_effect = [
                RuntimeError("reconcile failed"),
                None,
            ]
        response = await install(db, archive())
        assert response.module.name == "updated"
    assert len(replacements) == 1
    assert isinstance(modules.refresh_after_schedule_change, AsyncMock)
    modules.refresh_after_schedule_change.assert_awaited_once()
    await assert_installation(sessions, "updated")


async def test_scan_cannot_overwrite_completed_install(sessions, monkeypatch) -> None:
    await existing(sessions)
    loop = asyncio.get_running_loop()
    paused, resume = asyncio.Event(), threading.Event()
    scan = loader.scan_modules

    def pause_first_scan():
        items = scan()
        if not paused.is_set():
            loop.call_soon_threadsafe(paused.set)
            assert resume.wait(5)
        return items

    monkeypatch.setattr(loader, "scan_modules", pause_first_scan)
    async with sessions() as reader, sessions() as writer:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(loader.sync_modules(reader))
            try:
                await paused.wait()
                await install(writer, archive())
            finally:
                resume.set()
    await assert_installation(sessions, "updated")


@pytest.mark.parametrize(
    "stage", ["extracted", "replaced", "committing", "committed", "failed", "lost_ack"]
)
async def test_cancel_waits_for_inflight_worker_or_commit(sessions, monkeypatch, stage) -> None:
    await existing(sessions)
    loop = asyncio.get_running_loop()
    paused, resume = asyncio.Event(), threading.Event()
    validate = module_upload._validate_extracted_module
    replace = os.replace

    def pause():
        loop.call_soon_threadsafe(paused.set)
        assert resume.wait(5)

    def after_extract(folder):
        config = validate(folder)
        pause()
        return config

    def after_replace(source, destination):
        result = replace(source, destination)
        if Path(destination) == settings.modules_dir / "physical":
            pause()
        return result

    async with sessions() as db:
        commit = db.commit

        async def during_commit():
            if stage == "committing":
                await asyncio.to_thread(pause)
            if stage == "failed":
                await asyncio.to_thread(pause)
                raise RuntimeError("commit failed")
            await commit()
            if stage in {"committed", "lost_ack"}:
                await asyncio.to_thread(pause)
            if stage == "lost_ack":
                raise RuntimeError("commit acknowledgement lost")

        if stage == "extracted":
            monkeypatch.setattr(module_upload, "_validate_extracted_module", after_extract)
        elif stage == "replaced":
            monkeypatch.setattr(os, "replace", after_replace)
        else:
            monkeypatch.setattr(db, "commit", during_commit)
        task = asyncio.create_task(install(db, archive()))
        try:
            await asyncio.wait_for(paused.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    committed = stage in {"committing", "committed", "lost_ack"}
    assert _reconcile_mock().await_count == int(committed)
    await assert_installation(sessions, "updated" if committed else "original")


@pytest.mark.parametrize("committed", [False, True])
async def test_unknown_commit_resolved_before_next_scan(sessions, monkeypatch, committed) -> None:
    await existing(sessions)
    get = AsyncSession.get

    async def unavailable(db, model, key, **kwargs):
        if model is AppSetting and key.startswith("module_upload:"):
            raise SQLAlchemyError("marker read failed")
        return await get(db, model, key, **kwargs)

    async with sessions() as db:
        commit = db.commit

        async def uncertain_commit():
            if committed:
                await commit()
            raise RuntimeError("commit outcome unknown")

        with monkeypatch.context() as context:
            context.setattr(db, "commit", uncertain_commit)
            context.setattr(AsyncSession, "get", unavailable)
            with pytest.raises(loader.DatabaseUnavailableError):
                await install(db, archive())
            async with sessions() as reader:
                with pytest.raises(loader.DatabaseUnavailableError):
                    await loader.sync_modules(reader)
            assert len(list(settings.modules_dir.glob(".upload-*/old"))) == 1
    async with sessions() as reader:
        result = await loader.sync_modules(reader)
        assert [row.name for row in result.modules] == ["updated" if committed else "original"]
    await assert_installation(sessions, "updated" if committed else "original")


async def test_transient_confirmation_failure_retries_before_reply(sessions, monkeypatch) -> None:
    await existing(sessions)
    get = AsyncSession.get
    attempts = 0

    async def temporary_error(db, model, key, **kwargs):
        nonlocal attempts
        if model is AppSetting and key.startswith("module_upload:"):
            attempts += 1
            if attempts == 1:
                raise SQLAlchemyError("temporary")
        return await get(db, model, key, **kwargs)

    async with sessions() as db:
        commit = db.commit

        async def lose_ack():
            await commit()
            raise RuntimeError("acknowledgement lost")

        monkeypatch.setattr(db, "commit", lose_ack)
        monkeypatch.setattr(AsyncSession, "get", temporary_error)
        assert (await install(db, archive())).module.name == "updated"
    assert attempts == 2
    await assert_installation(sessions, "updated")


@pytest.mark.parametrize("change", ["remap", "delete", "recreate"])
async def test_recheck_mapping_after_extraction(sessions, monkeypatch, change) -> None:
    owner = await existing(sessions, "oldAPI")
    loop = asyncio.get_running_loop()
    paused, resume = asyncio.Event(), threading.Event()
    validate = module_upload._validate_extracted_module

    def after_extract(folder):
        config = validate(folder)
        loop.call_soon_threadsafe(paused.set)
        assert resume.wait(5)
        return config

    monkeypatch.setattr(module_upload, "_validate_extracted_module", after_extract)
    monkeypatch.setattr(modules, "reconcile_unified_after_module_delete", AsyncMock())
    monkeypatch.setattr(modules.scheduler_service, "unschedule_module", Mock(), raising=False)
    async with sessions() as db:
        task = asyncio.create_task(install(db, archive(), owner.key))
        try:
            await asyncio.wait_for(paused.wait(), 3)
            async with sessions() as writer:
                if change == "remap":
                    (await writer.get(Module, owner.id)).directory_name = "remapped"
                    await writer.commit()
                else:
                    await modules.delete_module(owner.key, change == "delete", writer)
                    if change == "recreate":
                        writer.add(
                            Module(
                                id=owner.id,
                                key=owner.key,
                                directory_name="physical",
                                name="other",
                                created_at=owner.created_at + timedelta(seconds=1),
                            )
                        )
                        await writer.commit()
        finally:
            resume.set()
        with pytest.raises(HTTPException) as caught:
            await task
        assert caught.value.status_code == 409
    assert not list(settings.modules_dir.glob(".upload-*"))
    assert not (settings.modules_dir / "remapped").exists()
    if change == "delete":
        await assert_installation(sessions, None)
    else:
        assert (settings.modules_dir / "physical" / "main.py").read_text().endswith("'original'")


async def test_filesystem_only_upload_cancellation_restores_previous_tree(
    sessions, monkeypatch
) -> None:
    await existing(sessions)
    loop = asyncio.get_running_loop()
    paused, resume = asyncio.Event(), threading.Event()
    publish = module_upload.StagedModule.publish

    def hold_publication(staged, *args):
        publish(staged, *args)
        loop.call_soon_threadsafe(paused.set)
        assert resume.wait(5)

    monkeypatch.setattr(module_upload.StagedModule, "publish", hold_publication)
    upload = archive()
    try:
        task = asyncio.create_task(module_upload.install_module_upload(upload, None, True))
        try:
            await asyncio.wait_for(paused.wait(), 3)
            task.cancel()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    finally:
        await upload.close()
    await assert_installation(sessions, "original")


async def test_overwrite_rejected_during_execution(sessions) -> None:
    from app.services import execution

    owner = await existing(sessions)
    async with execution.module_operation_guard(owner.id, busy_message="running"):
        async with sessions() as db:
            with pytest.raises(HTTPException) as exc:
                await install(db, archive())
            assert exc.value.status_code == 409
        await assert_installation(sessions, "original")
    async with sessions() as db:
        await install(db, archive())
    await assert_installation(sessions, "updated")
