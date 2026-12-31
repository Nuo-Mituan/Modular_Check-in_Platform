"""Regression cases for module ownership, history and delayed callbacks."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app import module_loader
from app.config import settings
from app.crypto import parameter_cipher
from app.models import (
    AppSetting,
    Base,
    ExecutionLog,
    Module,
    ModuleRetry,
    ModuleSchedule,
    RingLog,
    RingState,
    User,
)
from app.routers import logs, modules, system
from app.schemas import ChromeSettingsUpdate, ChromeSyncUpdate, ModuleUpdateRequest
from app.services import (
    capture,
    chrome_sync,
    execution,
    maintenance,
    module_groups,
    module_retries,
    ring_log,
    scheduler,
    schedules,
)
from app.services.hub import ExecutionHub
from app.services.lock_registry import KeyLockRegistry
from app.timeutils import utcnow


@pytest.fixture
async def sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Use a dedicated SQLite file, including a real ring writer on a second connection."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "modules_dir", tmp_path / "modules")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    store = ring_log.RingLogStore()
    await asyncio.to_thread(store.initialize)
    for service in (
        execution,
        scheduler,
        module_groups,
        module_retries,
        schedules,
        maintenance,
        logs,
        modules,
    ):
        monkeypatch.setattr(service, "SessionLocal", factory)
    for service in (logs, maintenance, module_retries, capture, ring_log):
        monkeypatch.setattr(service, "ring_log", store)
    monkeypatch.setattr(modules, "reconcile_unified_after_module_delete", AsyncMock())
    monkeypatch.setattr(execution, "hub", ExecutionHub())
    monkeypatch.setattr(logs, "hub", execution.hub)
    monkeypatch.setattr(execution, "_module_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(schedules, "_schedule_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(execution, "_background_tasks", set())
    monkeypatch.setattr(module_groups, "_group_locks", KeyLockRegistry[int]())
    write_lock = asyncio.Lock()
    for service in (modules, system, chrome_sync):
        monkeypatch.setattr(service, "chrome_sync_lock", write_lock)
    monkeypatch.setattr(chrome_sync, "_SUPPORT_CACHE", chrome_sync._SUPPORT_CACHE.copy())
    async with factory() as db:
        db.add(User(username="test", password_hash="unused"))
        await db.commit()
    try:
        yield factory
    finally:
        await asyncio.to_thread(store.close)
        await engine.dispose()


async def create_module(sessions: async_sessionmaker[AsyncSession], key: str = "example", *, forced_id: int | None = None) -> Module:
    schema = [
        {"key": "chrome_version", "label": "Chrome", "type": "number"},
        {"key": "color", "label": "Color", "type": "text"},
    ]

    def write_files() -> None:
        folder = settings.modules_dir / key
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(
            json.dumps({"name": key, "params": schema}), encoding="utf-8"
        )
        (folder / "main.py").write_text(
            "async def run(params): return {'success': True}", encoding="utf-8"
        )

    await asyncio.to_thread(write_files)
    async with sessions() as db:
        module = Module(id=forced_id, key=key, name=key, param_schema=schema, enabled=True)
        db.add(module)
        await db.commit()
        return module


async def add_log(db: AsyncSession, module: Module, status: str = "success") -> int:
    log = ExecutionLog(
        module_id=module.id, module_key=module.key, module_name=module.name, status=status
    )
    db.add(log)
    await db.commit()
    assert ring_log.ring_log.append_execution(
        module_key=module.key, log_id=log.id, text=module.key, block=False
    )
    return log.id


@pytest.mark.asyncio
async def test_saturated_registry_preserves_borrowers_and_waiters() -> None:
    registry = KeyLockRegistry[int](256)
    for key in range(256):
        await registry.get(key).acquire()
    lock = registry.get(256)
    await lock.acquire()
    assert registry.get(256) is lock
    waiter = asyncio.create_task(registry.get(256).acquire())
    await asyncio.sleep(0)
    assert not waiter.done()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    lock.release()
    for key in range(256):
        registry.get(key).release()
    with pytest.raises(ValueError):
        async with registry.get(256):
            raise ValueError("stop")
    async with registry.get(256):
        assert registry.get(256) is lock
    borrowed = registry.get(300)
    for key in range(301, 800):
        registry.get(key)
    assert registry.get(300) is borrowed


@pytest.mark.asyncio
async def test_clear_rollback_preserves_body_and_metadata(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    async with sessions() as db:
        log_id = await add_log(db, module)
        await ring_log.ring_log.flush_async()
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            await logs.clear_logs(module.id, db)
        await db.rollback()
    async with sessions() as db:
        assert (await logs.get_log(log_id, db)).output == module.key


@pytest.mark.asyncio
async def test_clear_only_removes_initial_snapshot(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    async with sessions() as db:
        completed = await add_log(db, module)
        running = await add_log(db, module, "running")
        await ring_log.ring_log.flush_async()
        original = db.execute
        changed = False

        async def finish_between_select_and_delete(stmt, *args, **kwargs):
            nonlocal changed
            result = await original(stmt, *args, **kwargs)
            if not changed and stmt.is_select:
                changed = True
                async with sessions() as other:
                    row = await other.get(ExecutionLog, running)
                    row.status = "success"
                    await other.commit()
            return result

        monkeypatch.setattr(db, "execute", finish_between_select_and_delete)
        await logs.clear_logs(module.id, db)
        assert changed
    async with sessions() as db:
        assert await db.get(ExecutionLog, completed) is None
        assert (await logs.get_log(running, db)).output == module.key
        assert list(await db.scalars(select(RingLog.ref_id))) == [running]


async def test_history_batch_failure_rolls_back_all_batches(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    monkeypatch.setattr(maintenance, "_BATCH", 2)
    store = ring_log.ring_log
    remove = store.delete_execution_bodies
    batches = []

    async def fail_second_batch(db, batch):
        batches.append(batch)
        await remove(db, batch)
        if len(batches) == 2:
            raise RuntimeError("second batch failed")

    monkeypatch.setattr(store, "delete_execution_bodies", fail_second_batch)
    async with sessions() as db:
        ids = [await add_log(db, module) for _ in range(4)]
        with pytest.raises(RuntimeError, match="second batch failed"):
            await logs.clear_logs(None, db)
        await db.rollback()
    async with sessions() as db:
        assert set(await db.scalars(select(ExecutionLog.id))) == set(ids)
        assert set(await db.scalars(select(RingLog.ref_id))) == set(ids)


async def test_scan_cannot_recreate_a_deleted_module(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    scan = module_loader.scan_modules
    loop = asyncio.get_running_loop()
    paused, resume = asyncio.Event(), threading.Event()

    def hold_snapshot():
        items = scan()
        if not resume.is_set():
            loop.call_soon_threadsafe(paused.set)
            assert resume.wait(5)
        return items

    monkeypatch.setattr(module_loader, "scan_modules", hold_snapshot)
    async with sessions() as scanner, sessions() as deleter:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(module_loader.sync_modules(scanner))
            try:
                await paused.wait()
                assert not scanner.in_transaction()
                await modules.delete_module(module.key, True, deleter)
            finally:
                resume.set()
        assert pending.result().total == 0
    assert not (settings.modules_dir / module.key).exists()
    async with sessions() as db:
        assert await db.scalar(select(Module.id)) is None


@pytest.mark.parametrize("mapping", [None, "", "physical"])
async def test_conflicting_directory_allows_only_record_deletion(sessions, mapping) -> None:
    survivor = await create_module(sessions, "physical")
    async with sessions.begin() as db:
        (await db.get(Module, survivor.id)).directory_name = mapping
        duplicate = Module(key="oldAPI", directory_name=survivor.key, name="duplicate")
        db.add(duplicate)
    async with sessions() as db:
        log_id = await add_log(db, duplicate)
        with pytest.raises(HTTPException) as caught:
            await modules.delete_module(duplicate.key, True, db)
        assert caught.value.status_code == 409 and "delete_files=false" in caught.value.detail
        assert set(await db.scalars(select(Module.key))) == {duplicate.key, survivor.key}
        assert await db.get(ExecutionLog, log_id) is not None
        await modules.delete_module(duplicate.key, False, db)
    async with sessions() as db:
        assert (await db.scalars(select(Module.key))).all() == [survivor.key]
        assert await db.get(ExecutionLog, log_id) is None
        assert not (await module_loader.sync_modules(db)).invalid
    assert (settings.modules_dir / survivor.key / "main.py").is_file()


@pytest.mark.asyncio
async def test_module_delete_clears_history_and_never_reuses_log_id(sessions) -> None:
    module = await create_module(sessions)
    async with sessions() as db:
        old = await add_log(db, module)
        await modules.delete_module(str(module.id), True, db)
    replacement = await create_module(sessions, "replacement")
    assert replacement.id > module.id
    async with sessions() as db:
        new = await add_log(db, replacement)
        assert (await logs.get_log(new, db)).output == replacement.key
        assert new > old
        assert await db.get(ExecutionLog, old) is None
        assert await db.scalar(select(RingLog.seq).where(RingLog.ref_id == old)) is None
    snapshot = await logs._load_snapshot(new)
    assert snapshot is not None
    frames = [
        frame async for frame in logs._event_stream(new, Request({"type": "http"}), snapshot, 0)
    ]
    assert len(frames) == 2 and "event: done" in frames[-1]
    assert json.loads(frames[0].split("data: ")[1])["text"] == replacement.key


@pytest.mark.asyncio
async def test_old_cleanup_cannot_finish_replacement_stream(monkeypatch) -> None:
    hub = ExecutionHub()
    hub.bind_loop()
    hub.begin(81)
    loop = asyncio.get_running_loop()
    scheduled = []
    call_later = loop.call_later

    def remember(delay, callback, *args, **kwargs):
        handle = call_later(delay, callback, *args, **kwargs)
        scheduled.append((callback, args, handle))
        return handle

    monkeypatch.setattr(loop, "call_later", remember)
    hub.finish(81, "success", None, 20)
    callback, args, handle = scheduled[-1]
    hub.begin(81)
    subscription = hub.subscribe(81)
    callback(*args)  # Already dispatched before cancellation.
    hub.publish(81, "fresh", 2)
    await asyncio.sleep(0)
    assert subscription.queue is not None
    assert subscription.queue.get_nowait() == ("chunk", {"text": "fresh", "seq": 2})
    assert handle.cancelled()
    assert hub.active_streams() == 1
    hub.unsubscribe(81, subscription.queue)


@pytest.mark.asyncio
async def test_delete_excludes_all_execution_starts(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    deleting = asyncio.Event()
    resume = asyncio.Event()
    reset = module_groups.reset_execution_stats_for_module

    async def pause_delete(db, module_id):
        deleting.set()
        await resume.wait()
        await reset(db, module_id)

    monkeypatch.setattr(module_groups, "reset_execution_stats_for_module", pause_delete)
    monkeypatch.setattr(
        execution, "_perform", AsyncMock(return_value=execution.ExecutionOutcome("success", "old"))
    )
    monkeypatch.setattr(execution, "developer_mode_enabled", AsyncMock(return_value=True))
    async with sessions() as db:
        task = asyncio.create_task(modules.delete_module(str(module.id), False, db))
        try:
            await asyncio.wait_for(deleting.wait(), 2)
            with pytest.raises(execution.ExecutionBusyError):
                await execution.launch_manual_execution(module.id)
            with pytest.raises(execution.ExecutionBusyError):
                await execution.launch_test_execution(module.id, 1)
            assert await execution.run_scheduled(module.id) is None
            assert await execution.run_scheduled(module.id, timeout_retry=True) is None
        finally:
            if execution._background_tasks:
                await asyncio.gather(*list(execution._background_tasks))
            resume.set()
            await task
    assert not execution.is_module_running(module.id)
    async with sessions() as db:
        assert await db.get(Module, module.id) is None
        assert await db.scalar(select(ExecutionLog.id)) is None


@pytest.mark.parametrize("developer", [False, True])
async def test_request_cannot_launch_a_replacement_module(sessions, monkeypatch, developer) -> None:
    module = await create_module(sessions)
    lookup = modules._get_module_or_404

    async def replace_after_lookup(db, module_id, **kwargs):
        selected = await lookup(db, module_id, **kwargs)
        if kwargs.get("for_update"):
            return selected
        async with sessions() as remover:
            await modules.delete_module(str(module.id), False, remover)
        assert (await create_module(sessions, "replacement", forced_id=module.id)).id == module.id
        return selected

    monkeypatch.setattr(modules, "_get_module_or_404", replace_after_lookup)
    monkeypatch.setattr(execution, "developer_mode_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(execution, "_send_execution_notification", AsyncMock())
    async with sessions() as db:
        user = await db.get(User, 1)
        try:
            with pytest.raises(HTTPException) as error:
                if developer:
                    await modules.test_module_now(module.id, user, db)
                else:
                    await modules.run_module_now(module.id, db)
            assert error.value.status_code == 409
        finally:
            await asyncio.gather(*execution._background_tasks)
        assert await db.scalar(select(ExecutionLog.id)) is None


@pytest.mark.parametrize("initial_group", [None, 42])
async def test_retry_rechecks_group_before_claim(sessions, monkeypatch, initial_group) -> None:
    module = await create_module(sessions)
    lookup = AsyncMock(side_effect=[initial_group, 43])
    claim = AsyncMock(return_value=None)
    monkeypatch.setattr(module_groups, "execution_group_for_module", lookup)
    monkeypatch.setattr(execution, "claim_retry", claim)
    assert await execution.run_scheduled(module.id, timeout_retry=True) is None
    claim.assert_not_awaited()
    assert not execution.is_module_running(module.id)
    assert not any(lock.locked() for lock in module_groups._group_locks.values())


async def test_running_task_rejects_deletion_and_releases_original_lock(
    sessions, monkeypatch
) -> None:
    module = await create_module(sessions)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def perform(*_args):
        entered.set()
        await resume.wait()
        return execution.ExecutionOutcome("success", "done")

    monkeypatch.setattr(execution, "_perform", perform)
    monkeypatch.setattr(execution, "_send_execution_notification", AsyncMock())
    log_id = await execution.launch_manual_execution(module.id)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for index in range(1000, 1400):
            execution.is_module_running(index)
        async with sessions() as db:
            with pytest.raises(HTTPException) as exc:
                await modules.delete_module(module.key, True, db)
            assert exc.value.status_code == 409
            assert (settings.modules_dir / module.key).exists()
    finally:
        resume.set()
        await asyncio.gather(*list(execution._background_tasks))
    assert not execution.is_module_running(module.id)
    async with sessions() as db:
        assert (await db.get(ExecutionLog, log_id)).status == "success"


async def test_immediate_background_cancellation_closes_attempt(sessions) -> None:
    module = await create_module(sessions)
    log_id = await execution.launch_manual_execution(module.id)
    (task,) = execution._background_tasks
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not execution.is_module_running(module.id)
    assert execution.active_task_count() == 0
    async with sessions() as db:
        assert (await db.get(ExecutionLog, log_id)).status == "failed"
        assert (await db.get(Module, module.id)).last_status == "failed"
    assert execution.hub.subscribe(log_id).finished


async def test_delete_rechecks_group_under_module_lock(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    lookup = AsyncMock(side_effect=[None, 23])
    monkeypatch.setattr(module_groups, "execution_group_for_module", lookup)
    async with sessions() as db:
        with pytest.raises(HTTPException) as exc:
            await modules.delete_module(module.key, True, db)
        assert exc.value.status_code == 409
        assert await db.get(Module, module.id) is not None
        assert (settings.modules_dir / module.key).exists()
    assert not execution.is_module_running(module.id)


async def test_pending_delete_rejects_recreated_module(sessions, monkeypatch) -> None:
    original = await create_module(sessions)
    lookup = module_groups.execution_group_for_module

    async def replace_before_lock(db, module_id):
        async with sessions() as other:
            await other.delete(await other.get(Module, module_id))
            await other.commit()
        replacement = await create_module(sessions, original.key, forced_id=module_id)
        assert replacement.id == module_id
        return await lookup(db, module_id)

    monkeypatch.setattr(module_groups, "execution_group_for_module", replace_before_lock)
    async with sessions() as db:
        with pytest.raises(HTTPException) as exc:
            await modules.delete_module(original.key, True, db)
        assert exc.value.status_code == 409
        assert (await db.get(Module, original.id)).created_at != original.created_at
        assert (settings.modules_dir / original.key).exists()


@pytest.mark.asyncio
async def test_stale_finalize_cannot_update_replacement(sessions) -> None:
    original = await create_module(sessions)
    async with sessions() as db:
        log_id = await add_log(db, original, "running")
        await modules.delete_module(str(original.id), False, db)
    replacement = await create_module(sessions, "replacement", forced_id=original.id)
    assert replacement.id == original.id
    await execution._finalize(log_id, original.id, "success", "old result", "", utcnow(), 1)
    async with sessions() as db:
        fresh = await db.get(Module, replacement.id)
        assert fresh.last_message is None and fresh.last_status is None


async def test_old_attempt_cannot_finalize_reused_module_with_same_key(sessions) -> None:
    old = await create_module(sessions)
    async with sessions() as db:
        log_id = await add_log(db, old, "running")
        started = (await db.get(ExecutionLog, log_id)).started_at
        # Simulate a pre-upgrade orphan, without going through the new deletion guard.
        await db.delete(await db.get(Module, old.id))
        await db.commit()
    new = await create_module(sessions, old.key, forced_id=old.id)
    assert new.id == old.id
    with pytest.raises(execution.ExecutionRejectedError):
        await execution._finalize(
            log_id,
            old.id,
            "success",
            "stale",
            "",
            utcnow(),
            10,
            expected_key=old.key,
            expected_start=started,
        )
    async with sessions() as db:
        assert (await db.get(Module, new.id)).last_status is None
        assert (await db.get(ExecutionLog, log_id)).status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("global_update", [False, True])
async def test_chrome_sync_preserves_concurrent_config(sessions, global_update) -> None:
    module = await create_module(sessions)
    async with sessions() as db:
        await modules.update_module(module.id, ModuleUpdateRequest(params={"color": "red"}), db)
        if global_update:
            await modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), db)
    async with sessions() as stale, sessions() as writer:
        snapshot = await stale.get(Module, module.id)
        await modules.update_module(
            module.id, ModuleUpdateRequest(params={"color": "blue"}), writer
        )
        if global_update:
            await system.update_chrome_settings(
                ChromeSettingsUpdate(chrome_major_version=161), Response(), stale
            )
        else:
            await modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), stale)
        assert snapshot is not None  # Keep a strong reference in the identity map.
    async with sessions() as db:
        detail = await modules.get_module(module.id, db)
        assert detail.params["color"] == "blue"
        assert detail.params["chrome_version"] == (
            161 if global_update else chrome_sync.DEFAULT_CHROME_VERSION
        )


@pytest.mark.parametrize("include_stale_version", [False, True])
async def test_config_save_respects_sync_until_disabled(sessions, include_stale_version) -> None:
    module = await create_module(sessions)
    async with sessions() as editor, sessions() as writer:
        await modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), editor)
        snapshot = await editor.get(Module, module.id)
        await system.update_chrome_settings(
            ChromeSettingsUpdate(chrome_major_version=161), Response(), writer
        )
        params: dict[str, object] = {"color": "blue"}
        if include_stale_version:
            params["chrome_version"] = 155
        detail = await modules.update_module(module.id, ModuleUpdateRequest(params=params), editor)
        assert snapshot is not None
        assert detail.params == {"color": "blue", "chrome_version": 161}
        await modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=False), writer)
        detail = await modules.update_module(
            module.id,
            ModuleUpdateRequest(params={"color": "green", "chrome_version": 158}),
            editor,
        )
        assert detail.params == {"color": "green", "chrome_version": 158}


async def test_save_and_sync_are_serialized_through_commit(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    started, resume = asyncio.Event(), asyncio.Event()
    async with sessions() as editor, sessions() as sync:
        await modules.update_module(module.id, ModuleUpdateRequest(params={"color": "red"}), editor)
        commit = editor.commit

        async def pause_commit() -> None:
            started.set()
            await resume.wait()
            await commit()

        monkeypatch.setattr(editor, "commit", pause_commit)
        saving = asyncio.create_task(
            modules.update_module(
                module.id,
                ModuleUpdateRequest(params={"color": "blue"}),
                editor,
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        syncing = asyncio.create_task(
            modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), sync)
        )
        try:
            await asyncio.sleep(0)
            assert modules.chrome_sync_lock.locked()
            assert not syncing.done()
        finally:
            resume.set()
            await asyncio.gather(saving, syncing)
    async with sessions() as db:
        assert (await modules.get_module(module.id, db)).params == {
            "color": "blue",
            "chrome_version": chrome_sync.DEFAULT_CHROME_VERSION,
        }


async def test_lazy_cipher_upgrade_preserves_a_later_save(sessions) -> None:
    module = await create_module(sessions)
    async with sessions() as reader, sessions() as writer:
        stale = await reader.get(Module, module.id)
        stale.params_encrypted = parameter_cipher._fernet.encrypt(b'{"color":"red"}').decode()
        await reader.commit()
        await modules.update_module(
            module.id, ModuleUpdateRequest(params={"color": "blue"}), writer
        )
        await modules.get_module(module.id, reader)
    async with sessions() as db:
        assert (await modules.get_module(module.id, db)).params["color"] == "blue"


@pytest.mark.asyncio
async def test_first_chrome_sync_and_retoggles_match_fresh_read(sessions) -> None:
    module = await create_module(sessions)
    async with sessions() as db:
        assert await db.get(AppSetting, f"chrome_sync:{module.id}") is None
        assert not (await modules.get_chrome_sync(module.id, db)).enabled

    for enabled, version in ((True, 160), (False, 160), (True, 161)):
        if enabled:
            async with sessions() as db:
                await system.update_chrome_settings(
                    ChromeSettingsUpdate(chrome_major_version=version), Response(), db
                )
        async with sessions() as writer:
            response = await modules.update_chrome_sync(
                module.id, ChromeSyncUpdate(enabled=enabled), writer
            )
            assert response.enabled is enabled
            assert response.supported and response.chrome_version == version
        async with sessions() as reader:
            assert response == await modules.get_chrome_sync(module.id, reader)


@pytest.mark.asyncio
async def test_delete_removes_chrome_state_and_cache(sessions) -> None:
    module = await create_module(sessions)
    async with sessions() as db:
        await modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), db)
        await modules.delete_module(module.key, True, db)
    replacement = await create_module(sessions, "replacement", forced_id=module.id)
    assert replacement.id == module.id
    async with sessions() as db:
        assert not (await modules.get_chrome_sync(replacement.id, db)).enabled
        assert await db.get(AppSetting, f"chrome_sync:{module.id}") is None
    assert all(key[0] != module.key for key in chrome_sync._SUPPORT_CACHE)


async def test_sync_waiting_for_delete_cannot_restore_setting(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    entered, resume = asyncio.Event(), asyncio.Event()
    async with sessions() as writer, sessions() as deleter:
        old = await writer.get(Module, module.id)
        commit = deleter.commit

        async def pause_before_commit() -> None:
            entered.set()
            await resume.wait()
            await commit()

        monkeypatch.setattr(deleter, "commit", pause_before_commit)
        deletion = asyncio.create_task(modules.delete_module(module.key, False, deleter))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            saving = asyncio.create_task(
                modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), writer)
            )
            await asyncio.sleep(0)
            assert not saving.done()
        finally:
            resume.set()
            await deletion
        with pytest.raises(HTTPException) as error:
            await saving
        assert error.value.status_code == 404 and old is not None
    async with sessions() as db:
        assert await db.get(AppSetting, f"chrome_sync:{module.id}") is None


@pytest.mark.parametrize("committed", [False, True])
async def test_cancel_deletion_finishes_in_flight_operation(
    sessions, monkeypatch, committed
) -> None:
    module = await create_module(sessions)
    folder = settings.modules_dir / module.key
    entered, resume = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    rename = Path.rename
    async with sessions() as db:
        await modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), db)
        log_id = await add_log(db, module)
        commit = db.commit

        def pause_rename(path, target):
            moved = rename(path, target)
            if path == folder:
                loop.call_soon_threadsafe(entered.set)
                assert resume.wait(3)
            return moved

        async def pause_commit() -> None:
            await commit()
            entered.set()
            assert await asyncio.to_thread(resume.wait, 3)

        if committed:
            monkeypatch.setattr(db, "commit", pause_commit)
        else:
            monkeypatch.setattr(Path, "rename", pause_rename)
        task = asyncio.create_task(modules.delete_module(module.key, True, db))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not execution.is_module_running(module.id)
    assert folder.exists() is not committed
    assert not list(folder.parent.glob(".trash-*"))
    async with sessions() as db:
        assert (await db.get(Module, module.id) is None) is committed
        assert (await db.get(ExecutionLog, log_id) is None) is committed
        assert await chrome_sync.module_sync_enabled(db, module.id) is not committed
        assert any(key[0] == module.key for key in chrome_sync._SUPPORT_CACHE) is not committed


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rename", "commit", None])
async def test_delete_updates_scheduler_only_after_commit(sessions, monkeypatch, failure) -> None:
    module = await create_module(sessions)
    folder = settings.modules_dir / module.key
    service = scheduler.SchedulerService()
    jobs = AsyncIOScheduler(timezone=settings.timezone_info)
    jobs.start(paused=True)
    service._scheduler = jobs
    monkeypatch.setattr(modules, "scheduler_service", service)
    monkeypatch.setattr(scheduler, "scheduler_service", service)
    monkeypatch.setattr(execution, "_send_execution_notification", AsyncMock())
    due = utcnow() + timedelta(hours=1)
    ids = [*service._module_job_ids(module.id), service._retry_id(module.id)]
    try:
        async with sessions() as db:
            await modules.update_chrome_sync(module.id, ChromeSyncUpdate(enabled=True), db)
            log_id = await add_log(db, module)
            before = (await db.get(Module, module.id)).params_encrypted
            schedule = ModuleSchedule(
                module_id=module.id, period_start=due.astimezone(settings.timezone_info).date(),
                scheduled_at=due,
            )
            db.add(schedule)
            db.add(
                ModuleRetry(
                    module_id=module.id,
                    cycle_id=due.date().isoformat(),
                    retry_at=due,
                    accounts=[],
                    notify=True,
                )
            )
            await db.commit()
            schedule_id = schedule.id
            for job_id in ids:
                callback = (
                    service._make_execution_job(schedules.ScheduleIdentity.of(schedule))
                    if job_id == service._exec_id(module.id)
                    else lambda: None
                )
                jobs.add_job(callback, "date", run_date=due, id=job_id)
            if failure == "rename":

                def fail_rename(*_args):
                    raise OSError("rename failed")

                monkeypatch.setattr(Path, "rename", fail_rename)
            if failure == "commit":
                monkeypatch.setattr(
                    db, "commit", AsyncMock(side_effect=RuntimeError("commit failed"))
                )
            if failure:
                with pytest.raises(HTTPException) as exc:
                    await modules.delete_module(str(module.id), True, db)
                assert exc.value.status_code == 500
            else:
                await modules.delete_module(str(module.id), True, db)
        async with sessions() as db:
            if failure:
                assert all(jobs.get_job(job_id).next_run_time == due for job_id in ids)
                assert (folder / "main.py").exists()
                current = await db.get(Module, module.id)
                assert current.enabled and current.params_encrypted == before
                assert await db.scalar(select(ModuleSchedule.scheduled_at)) == due
                assert (await db.get(ModuleRetry, module.id)).retry_at == due
                assert (await logs.get_log(log_id, db)).output == module.key
                assert await chrome_sync.module_sync_enabled(db, module.id)
                assert any(key[0] == module.key for key in chrome_sync._SUPPORT_CACHE)
            else:
                assert not any(jobs.get_job(job_id) for job_id in ids)
                assert not folder.exists()
                assert await db.scalar(select(ModuleSchedule.id)) is None
                assert await db.get(ModuleRetry, module.id) is None
            assert not list(folder.parent.glob(".trash-*"))
            assert not execution.is_module_running(module.id)
        if failure:
            # Invoke the retained callback and verify that its original plan
            # can still be claimed and completed after either rollback.
            monkeypatch.setattr(schedules, "utcnow", lambda: due)
            await jobs.get_job(service._exec_id(module.id)).func()
            async with sessions() as db:
                assert (await db.get(ModuleSchedule, schedule_id)).status == "executed"
                assert (await db.get(Module, module.id)).last_status == "success"
    finally:
        service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [True, False])
async def test_existing_database_reserves_historical_log_ids(tmp_path, empty):
    from app.migrations import _run_sqlite_td19

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'upgrade.db'}")
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE modules (id INTEGER PRIMARY KEY)")
            await conn.exec_driver_sql("INSERT INTO modules VALUES (1)")
            await conn.run_sync(RingLog.__table__.create)
            await conn.exec_driver_sql("""CREATE TABLE execution_logs (
                id INTEGER NOT NULL PRIMARY KEY, module_id INTEGER NOT NULL,
                module_key TEXT, module_name TEXT, trigger_type TEXT, status TEXT,
                message TEXT, started_at DATETIME, finished_at DATETIME,
                duration_ms INTEGER, retry_group_id VARCHAR(32),
                FOREIGN KEY(module_id) REFERENCES modules(id) ON DELETE CASCADE)""")
            await conn.exec_driver_sql(
                "CREATE INDEX custom_history ON execution_logs(retry_group_id)"
            )
            await conn.exec_driver_sql(
                "CREATE TRIGGER custom_history_insert AFTER INSERT ON execution_logs BEGIN SELECT 1; END"
            )
            if not empty:
                await conn.exec_driver_sql("""INSERT INTO execution_logs VALUES
                    (5,1,'first','First','retry','failed','old','2026-12-01',NULL,9,'chain')""")
            await conn.execute(
                RingLog.__table__.insert(),
                [
                    dict(
                        seq=1,
                        scope_type="module",
                        scope_key="first",
                        ref_type="execution",
                        ref_id=5,
                    ),
                    dict(
                        seq=2, scope_type="module", scope_key="old", ref_type="execution", ref_id=90
                    ),
                ],
            )
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await _run_sqlite_td19(conn)
            await _run_sqlite_td19(conn)
            if not empty:
                assert (
                    await conn.exec_driver_sql(
                        "SELECT id, retry_group_id, message FROM execution_logs"
                    )
                ).one() == (5, "chain", "old")
            assert (await conn.exec_driver_sql("SELECT COUNT(*) FROM ring_logs")).scalar_one() == 2
            assert not (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all()
            indexes = (await conn.exec_driver_sql("PRAGMA index_list(execution_logs)")).all()
            assert {"custom_history", "ix_execution_logs_module_started"} <= {
                row[1] for row in indexes
            }
            assert (
                await conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name='custom_history_insert'"
                )
            ).scalar_one() == 1
        async with AsyncSession(engine, expire_on_commit=False) as db:
            first = ExecutionLog(module_id=1, module_key="first", module_name="First")
            db.add(first)
            await db.commit()
            assert first.id > 90
            await db.delete(first)
            await db.commit()
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await _run_sqlite_td19(conn)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            second = ExecutionLog(module_id=1, module_key="first", module_name="First")
            db.add(second)
            await db.commit()
            assert second.id > first.id
    finally:
        await engine.dispose()


@pytest.mark.parametrize("unknown_column", [True, False])
async def test_upgrade_preserves_prior_sequence_or_rolls_back(tmp_path, unknown_column) -> None:
    from app.migrations import _run_sqlite_td19

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE modules (id INTEGER PRIMARY KEY)")
            await conn.exec_driver_sql("INSERT INTO modules VALUES (1)")
            for table in (ExecutionLog.__table__, RingLog.__table__, RingState.__table__):
                await conn.run_sync(table.create)
            await conn.exec_driver_sql("ALTER TABLE execution_logs ADD COLUMN output TEXT")
            if unknown_column:
                await conn.exec_driver_sql(
                    "ALTER TABLE execution_logs ADD COLUMN extra TEXT DEFAULT 'local'"
                )
            await conn.exec_driver_sql("""INSERT INTO execution_logs
                (id, module_id, module_key, module_name, trigger_type, status, started_at, output)
                VALUES (3, 1, 'entry', 'Entry', 'manual', 'success', '2026-04-11', 'old output')""")
            await conn.exec_driver_sql(
                "UPDATE sqlite_sequence SET seq=200 WHERE name='execution_logs'"
            )
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            if unknown_column:
                with pytest.raises(RuntimeError, match="unknown execution_logs columns"):
                    await _run_sqlite_td19(conn)
                assert (
                    await conn.exec_driver_sql("SELECT extra, output FROM execution_logs")
                ).one() == ("local", "old output")
                assert not (await conn.exec_driver_sql("SELECT * FROM ring_logs")).all()
            else:
                await _run_sqlite_td19(conn)
                assert (await conn.exec_driver_sql("SELECT ref_id, text FROM ring_logs")).one() == (
                    3,
                    "old output",
                )
            assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one() == 1
            assert (
                await conn.exec_driver_sql(
                    "SELECT seq FROM sqlite_sequence WHERE name='execution_logs'"
                )
            ).scalar_one() == 200
    finally:
        await engine.dispose()


@pytest.mark.parametrize("same_key", [False, True])
async def test_delete_rechecks_browser_identity(sessions, same_key) -> None:
    old = await create_module(sessions)
    async with sessions() as db:
        await modules.delete_module(str(old.id), True, db)
    current = await create_module(sessions, old.key if same_key else "new", forced_id=old.id)
    async with sessions() as db:
        with pytest.raises(HTTPException) as exc:
            await modules.delete_module(str(old.id), True, db, old.key, old.created_at)
        assert exc.value.status_code == 409
        assert (settings.modules_dir / current.key / "main.py").exists()
        assert (await db.get(Module, current.id)).created_at == current.created_at
        await modules.delete_module(str(current.id), True, db, current.key, current.created_at)


async def test_delete_waits_for_plan_writer(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    entered, resume = asyncio.Event(), asyncio.Event()
    original = schedules._create_schedule_for_period

    async def paused(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(schedules, "_create_schedule_for_period", paused)
    now = utcnow().astimezone(settings.timezone_info).replace(hour=6)
    planning = asyncio.create_task(schedules.ensure_current_schedule(module.id, now=now))
    async with sessions() as db:
        await asyncio.wait_for(entered.wait(), 2)
        removal = asyncio.create_task(modules.delete_module(module.key, True, db))
        try:
            async with asyncio.timeout(2):
                while not execution.is_module_running(module.id):
                    await asyncio.sleep(0)
            assert not removal.done()
        finally:
            resume.set()
        await asyncio.wait_for(asyncio.gather(planning, removal), 4)
    async with sessions() as db:
        assert await db.get(Module, module.id) is None
        assert await db.scalar(select(ModuleSchedule.id)) is None


async def test_delete_lost_commit_ack_does_not_restore_removed_files(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    async with sessions() as db:
        commit = db.commit

        async def lost_ack():
            await commit()
            raise RuntimeError("lost commit acknowledgement")

        monkeypatch.setattr(db, "commit", lost_ack)
        await modules.delete_module(module.key, True, db)
    async with sessions() as db:
        assert await db.get(Module, module.id) is None
        assert not (settings.modules_dir / module.key).exists()
        assert not list(settings.modules_dir.glob(".trash-*"))
        assert not list(await db.scalars(select(AppSetting.key).where(
            AppSetting.key.startswith("module-delete:")
        )))


async def test_owner_ids_upgrade_keeps_references_and_sequence(tmp_path) -> None:
    from app.migrations import _migrate_owner_ids

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            for ddl in (
                "CREATE TABLE modules(id INTEGER NOT NULL, name TEXT, PRIMARY KEY (id))",
                "CREATE UNIQUE INDEX by_name ON modules(name)",
                "CREATE TABLE module_groups(id INTEGER PRIMARY KEY, owner INTEGER REFERENCES modules(id))",
                "CREATE TABLE module_schedules(module_id INTEGER REFERENCES modules(id))",
                "CREATE TABLE push_records(module_id INTEGER, supplement_group_id INTEGER)",
                "INSERT INTO modules VALUES(1,'old')",
                "INSERT INTO module_groups VALUES(1,1)",
                "INSERT INTO module_schedules VALUES(1), (2)",
                "INSERT INTO push_records VALUES(12,17)",
            ):
                await conn.exec_driver_sql(ddl)
            await _migrate_owner_ids(conn)
            await _migrate_owner_ids(conn)
            assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one() == 1
            assert (await conn.exec_driver_sql("SELECT module_id FROM module_schedules")).all() == [(1,)]
            assert (await conn.exec_driver_sql("PRAGMA index_list(modules)")).first()[1] == "by_name"
            assert (await conn.exec_driver_sql("SELECT owner FROM module_groups")).scalar_one() == 1
            assert (await conn.exec_driver_sql("INSERT INTO modules(name) VALUES('new') RETURNING id")).scalar_one() > 12
            assert (await conn.exec_driver_sql("INSERT INTO module_groups DEFAULT VALUES RETURNING id")).scalar_one() > 17
            assert not (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all()
    finally:
        await engine.dispose()


async def test_every_app_connection_checks_foreign_keys() -> None:
    from app.database import engine

    if engine.dialect.name == "sqlite":
        async with engine.connect() as first, engine.connect() as second:
            for conn in (first, second):
                assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one() == 1


@pytest.mark.parametrize("initial", [True, False])
async def test_toggle_and_save_follow_commit_order(sessions, monkeypatch, initial) -> None:
    from app.schemas import ToggleRequest
    from unittest.mock import Mock

    module = await create_module(sessions)
    async with sessions.begin() as db:
        (await db.get(Module, module.id)).enabled = initial
    entered, release = asyncio.Event(), asyncio.Event()
    jobs = Mock(refresh_module=AsyncMock())
    monkeypatch.setattr(modules, "scheduler_service", jobs)
    monkeypatch.setattr(modules, "refresh_after_schedule_change", AsyncMock())
    async with sessions() as editor, sessions() as switch:
        original = editor.commit

        async def pause():
            entered.set()
            await release.wait()
            await original()

        monkeypatch.setattr(editor, "commit", pause)
        async with asyncio.timeout(4), asyncio.TaskGroup() as group:
            group.create_task(modules.update_module(
                module.id, ModuleUpdateRequest(execution_timeout_seconds=160), editor
            ))
            await entered.wait()
            change = group.create_task(modules.toggle_module(
                module.id, ToggleRequest(enabled=not initial), switch
            ))
            await asyncio.sleep(0)
            assert not change.done()
            release.set()
    async with sessions() as db:
        row = await db.get(Module, module.id)
        assert row.enabled is not initial and row.execution_timeout_seconds == 160
        assert jobs.method_calls[-1][0] == ("unschedule_module" if initial else "refresh_module")


async def test_running_count_does_not_count_management_or_delivery(sessions, monkeypatch) -> None:
    module = await create_module(sessions)
    async with execution.module_deletion_guard(module.id):
        assert execution.running_module_count() == 0
    seen = []

    async def perform(*args, **kwargs):
        seen.append(execution.running_module_count())
        return execution.ExecutionOutcome("success", "ok")

    async def deliver(*args, **kwargs):
        seen.append(execution.running_module_count())

    monkeypatch.setattr(execution, "_perform", perform)
    monkeypatch.setattr(execution, "_send_execution_notification", deliver)
    await execution.run_scheduled(module.id)
    assert seen == [1, 0]
    assert execution.running_module_count() == 0


async def test_full_owner_schema_upgrade_preserves_links_and_triggers(tmp_path, monkeypatch):
    from sqlalchemy import MetaData
    from sqlalchemy.exc import IntegrityError
    from app import migrations
    from app.models import ModuleGroup, ModuleGroupMember, PushPool, PushRecord, SQLITE_EXECUTION_OWNER_GUARDS

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'owners.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(migrations, "engine", engine)
    # Reproduce the previous SQLAlchemy PK declarations while retaining every
    # normal column, index and referencing table.
    metadata = MetaData()
    for table in Base.metadata.sorted_tables:
        prior = table.to_metadata(metadata)
        if prior.name in {"modules", "module_groups"}:
            prior.dialect_options["sqlite"]["autoincrement"] = False
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            for guard in SQLITE_EXECUTION_OWNER_GUARDS:
                await conn.exec_driver_sql(guard)
            await conn.exec_driver_sql("ALTER TABLE modules ADD COLUMN site_extension TEXT DEFAULT 'preserved'")
            before = set((await conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL"
            )).scalars())
        async with sessions.begin() as db:
            db.add(Module(id=7, key="sample", name="Sample", directory_name="disk", enabled=True))
            db.add(ModuleGroup(id=9, name="Group", type="execution", icon_module_id=7))
            await db.flush()
            db.add(ModuleGroupMember(group_id=9, module_id=7, position=0))
            db.add(ModuleSchedule(module_id=7, scheduled_at=utcnow(), period_start=utcnow().date()))
            db.add(PushPool(module_id=7, group_id=9, cycle_id="2026-05-07", module_key="group:9", module_name="Group"))
            db.add(PushRecord(kind="supplement", channel="fake", status="pending", module_id=41,
                              cycle_id="2026-05-06", idempotency_key="keep-this"))
        for _ in range(2):
            await migrations.migrate_schema()
        async with engine.begin() as conn:
            assert not (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all()
            after = set((await conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL"
            )).scalars())
            assert before <= after
            assert (await conn.exec_driver_sql("SELECT site_extension FROM modules WHERE id=7")).scalar_one() == "preserved"
        async with sessions.begin() as db:
            assert (await db.get(ModuleGroup, 9)).icon_module_id == 7
            assert (await db.get(Module, 7)).directory_name == "disk"
            assert await db.scalar(select(ModuleSchedule.module_id)) == 7
            assert await db.scalar(select(PushPool.group_id)) == 9
            assert await db.scalar(select(PushRecord.idempotency_key)) == "keep-this"
            owner = Module(key="later", name="Next")
            other = ModuleGroup(name="Other", type="execution")
            db.add_all([owner, other])
            await db.flush()
            assert owner.id > 41 and other.id > 9
        with pytest.raises(IntegrityError, match="execution"):
            async with sessions.begin() as db:
                db.add(ModuleGroupMember(group_id=other.id, module_id=7, position=0))
    finally:
        await engine.dispose()
