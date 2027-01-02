"""Targeted lifecycle, icon pool and scan-persistence tests."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app import module_loader as loader
from app.config import settings
from app.routers import modules


@pytest.fixture
async def icons(tmp_path, monkeypatch):
    await asyncio.to_thread(modules.shutdown_icon_decode_pool)
    monkeypatch.setenv("ICON_DECODE_POOL_SIZE", "2")
    monkeypatch.setenv("ICON_DECODE_TIMEOUT", "3")
    monkeypatch.setattr(settings, "modules_dir", tmp_path)
    monkeypatch.setattr(modules, "_ICON_RATE", {})
    paths = {}
    for key in ("aa", "bb", "cc"):
        directory = tmp_path / key
        directory.mkdir()
        paths[key] = directory / "icon.png"
        paths[key].write_bytes(key.encode())
    try:
        yield paths
    finally:
        await asyncio.to_thread(modules.shutdown_icon_decode_pool)


async def icon(key="aa", etag=None):
    headers = [] if etag is None else [(b"if-none-match", etag.encode())]
    request = Request({"type": "http", "headers": headers})
    db = AsyncMock()
    db.scalar.return_value = None
    return await modules.module_icon(request, key, "icon.png", db)


def load_file(path):
    return path.read_bytes(), "image/png", path.stat().st_mtime_ns


async def test_icon_restart_and_conditional_requests(icons, monkeypatch):
    monkeypatch.setattr(modules, "load_icon", load_file)
    original = await icon()
    assert original.body == b"aa"
    assert (await icon(etag=original.headers["etag"])).status_code == 304
    pool = modules._get_icon_decode_pool()
    await asyncio.to_thread(modules.shutdown_icon_decode_pool)
    await asyncio.to_thread(modules.shutdown_icon_decode_pool)
    assert (await icon("bb")).body == b"bb"
    assert modules._get_icon_decode_pool() is not pool
    icons["aa"].write_bytes(b"changed")
    assert (await icon(etag=original.headers["etag"])).body == b"changed"


async def test_two_parallel_icons_share_one_decode_per_key_and_survive_cancel(icons, monkeypatch):
    release, working = threading.Event(), threading.Event()
    active = maximum = 0
    names = []
    lock = threading.Lock()

    def pause(path):
        nonlocal active, maximum
        with lock:
            names.append(path.parent.name)
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                working.set()
        try:
            assert release.wait(4)
            return load_file(path)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(modules, "load_icon", pause)
    requests = [asyncio.create_task(icon(key)) for key in ("aa", "aa", "bb", "cc")]
    try:
        assert await asyncio.to_thread(working.wait, 2)
        requests[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await requests[0]
    finally:
        release.set()
        replies = await asyncio.gather(*requests, return_exceptions=True)
    assert [r.body for r in replies[1:]] == [b"aa", b"bb", b"cc"]
    assert maximum == 2 and sorted(names) == ["aa", "bb", "cc"]


async def test_icon_resolution_runs_in_worker_and_queue_deadline_is_bounded(icons, monkeypatch):
    main_thread = threading.get_ident()
    resolve = Path.resolve
    started, release = threading.Event(), threading.Event()
    monkeypatch.setenv("ICON_DECODE_POOL_SIZE", "1")

    def check_thread(path, *args, **kwargs):
        if path.is_relative_to(settings.modules_dir):
            assert threading.get_ident() != main_thread
        return resolve(path, *args, **kwargs)

    def pause(path):
        started.set()
        assert release.wait(4)
        return load_file(path)

    monkeypatch.setattr(Path, "resolve", check_thread)
    monkeypatch.setattr(modules, "load_icon", pause)
    first = asyncio.create_task(icon())
    try:
        assert await asyncio.to_thread(started.wait, 1)
        monkeypatch.setattr(modules, "_ICON_DECODE_TIMEOUT", 0.08)
        assert (await asyncio.wait_for(icon("cc"), 1)).status_code == 504
    finally:
        release.set()
        assert (await first).body == b"aa"


async def test_restore_metrics_before_scan_is_nonblocking_and_throttled(tmp_path, monkeypatch, caplog):
    state = tmp_path / "counter.json"
    state.write_text(json.dumps({"wait_counts": [3.5] * loader._LOCK_STRIPES,
                                 "last_decay_wall": time.time() - 10, "writable": True}))
    monkeypatch.setattr(loader, "_DECAY_STATE_FILE", state)
    monkeypatch.setattr(loader, "_STRIPE_WAIT_COUNTS", [0.0] * loader._LOCK_STRIPES)
    monkeypatch.setattr(loader, "_DECAY_STATE_LAST_SAVE", 0.0)
    monkeypatch.setattr(loader, "_STRIPE_LAST_DECAY", 0.0)
    monkeypatch.setattr(loader, "_DECAY_STATE_WRITABLE", True)
    monkeypatch.setattr(loader, "_atomic_write_json", lambda *_: pytest.fail("missing throttle"))
    before = time.monotonic()
    await loader.restore_decay_state()
    assert loader._STRIPE_WAIT_COUNTS[0] == 3.5 and loader._DECAY_STATE_LAST_SAVE >= before
    assert loader._STRIPE_LAST_DECAY < before - 8
    await asyncio.to_thread(loader._save_decay_state)
    state.write_text("broken")
    await loader.restore_decay_state()
    assert "decay state" in caplog.text.lower()
    assert loader._STRIPE_WAIT_COUNTS[0] == 3.5
    state.unlink()
    await loader.restore_decay_state()
    state.write_text(json.dumps({"wait_counts": [1] * loader._LOCK_STRIPES, "writable": True}))
    monkeypatch.setattr(Path, "mkdir", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("read only")))
    await loader.restore_decay_state()
    assert not loader._DECAY_STATE_WRITABLE


@pytest.fixture
async def lifecycle(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from types import SimpleNamespace
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app import main
    from app.models import Base
    from app.services.ring_log import RingLogStore

    path = tmp_path / "runtime.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    store = RingLogStore()
    store._path = path
    events = []
    loop_thread = threading.get_ident()

    async def init():
        await asyncio.to_thread(store.initialize)
        events.append("initialized")

    async def dispose():
        assert store._writer is None
        events.append("disposed")
        await engine.dispose()

    def release(name):
        def finish():
            assert threading.get_ident() != loop_thread
            time.sleep(0.03)
            events.append(name)
        return finish

    scheduler = Mock(scheduler=None, reconcile=AsyncMock(return_value=0), reconcile_groups=AsyncMock())
    scheduler.shutdown.side_effect = lambda: events.append("scheduler")
    monkeypatch.setattr(main, "scheduler_service", scheduler)
    monkeypatch.setattr(main, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(main, "ring_log", store)
    monkeypatch.setattr(main, "init_db", init)
    monkeypatch.setattr(main, "dispose_db", dispose)
    monkeypatch.setattr(main, "restore_decay_state", AsyncMock(side_effect=lambda: events.append("restored")))
    monkeypatch.setattr(main, "flush_decay_state_on_shutdown", release("flushed"))
    monkeypatch.setattr(main, "install_stdout_router", Mock())
    monkeypatch.setattr(main, "hub", Mock())
    main.hub.close_all.side_effect = lambda: events.append("streams")
    monkeypatch.setattr(main, "modules", SimpleNamespace(shutdown_icon_decode_pool=release("icons")))
    monkeypatch.setattr(main, "shutdown_background_tasks", AsyncMock(side_effect=lambda: events.append("workers")))
    for name in ("patch_schema", "wash_legacy_admin_credentials", "seed_admin", "mark_stale_running_logs",
                 "discard_interrupted_retries", "mark_stale_running_schedules", "purge_old_logs",
                 "drain_push_outbox", "refresh_after_schedule_change"):
        monkeypatch.setattr(main, name, AsyncMock(return_value=False))
    monkeypatch.setattr(main, "load_all_modules", AsyncMock(return_value=[]))
    monkeypatch.setattr(main, "initialize_modules", AsyncMock(
        side_effect=lambda: events.append("modules") or loader.SyncResult()))
    try:
        yield main, events, store
    finally:
        await asyncio.to_thread(store.close)
        await engine.dispose()


@pytest.mark.parametrize("fail", ["patch_schema", "seed_admin", "mark_stale_running_logs", "initialize_modules",
                                  "reconcile", "cancel", "init_db"])
async def test_startup_fails_after_writer_started(lifecycle, fail, monkeypatch):
    main, events, store = lifecycle
    cause = main.ModuleRecoveryError("module recovery") if fail == "initialize_modules" else RuntimeError(fail)
    if fail == "reconcile":
        main.scheduler_service.reconcile.side_effect = cause
    elif fail == "cancel":
        cause = asyncio.CancelledError()
        main.discard_interrupted_retries.side_effect = cause
    elif fail == "init_db":
        init = main.init_db

        async def interrupted():
            await init()
            raise cause

        monkeypatch.setattr(main, "init_db", interrupted)
    else:
        getattr(main, fail).side_effect = cause

    with pytest.raises(type(cause)) as raised:
        async with main.lifespan(main.app):
            pytest.fail("failed startup entered request loop")
    assert raised.value is cause
    assert events[-1] == "disposed" and store._writer is None
    assert ("scheduler" in events) == (fail == "reconcile")
    if "modules" in events:
        assert events.index("restored") < events.index("modules")


@pytest.mark.parametrize("fault", [False, True])
async def test_shutdown_drains_writer_after_workers_without_blocking(lifecycle, fault, caplog):
    main, events, store = lifecycle
    close = store.close
    slow = main.modules.shutdown_icon_decode_pool
    ticks = []

    def close_store():
        time.sleep(0.04)
        close()
        events.append("closed")

    def release_icons():
        slow()
        if fault:
            raise RuntimeError("injected icon cleanup failure")

    main.modules.shutdown_icon_decode_pool = release_icons
    store.close = close_store

    async def heartbeat():
        while "disposed" not in events:
            ticks.append(1)
            await asyncio.sleep(0.005)

    async with main.lifespan(main.app):
        assert events.index("restored") < events.index("modules")
        assert store.append_execution(module_key="m", log_id=1, text="last", block=False)
        task = asyncio.create_task(heartbeat())
    await asyncio.wait_for(task, 2)
    assert len(ticks) >= 6
    assert events[-7:] == ["scheduler", "workers", "streams", "icons", "flushed", "closed", "disposed"]
    if fault:
        assert "injected icon cleanup failure" in caplog.text
    assert store._writer is None
    assert (await asyncio.to_thread(store.read_execution, 1, 0))[0]["text"] == "last"


async def test_stop_scheduler_waits_for_real_job_cleanup(monkeypatch):
    from app import main
    from app.services.scheduler import SchedulerService
    from apscheduler.triggers.date import DateTrigger

    service = SchedulerService()
    monkeypatch.setattr(main, "scheduler_service", service)
    started, finished = asyncio.Event(), asyncio.Event()

    async def work():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.03)
            finished.set()

    service.start(paused=True)
    try:
        assert service.scheduler is not None
        service.scheduler.add_job(work, trigger=DateTrigger(), id="test:cleanup")
        service.scheduler.resume()
        await asyncio.wait_for(started.wait(), 2)
        await main._stop_scheduler()
        assert finished.is_set() and service.scheduler is None
    finally:
        service.shutdown()


async def test_executor_tracks_queued_submission_before_shutdown_and_releases_it(monkeypatch):
    from app import main
    from app.services.scheduler import SchedulerService
    from apscheduler.triggers.date import DateTrigger

    service = SchedulerService()
    monkeypatch.setattr(main, "scheduler_service", service)
    started = asyncio.Event()

    async def work():
        started.set()
        await asyncio.Event().wait()

    service.start(paused=True)
    try:
        assert service.scheduler is not None and service._executor is not None
        job = service.scheduler.add_job(
            work, trigger=DateTrigger(run_date=datetime.now(timezone.utc) + timedelta(minutes=1)),
            id="test:queued-cleanup", max_instances=1,
        )
        executor = service._executor
        executor.submit_job(job, [datetime.now(timezone.utc)])

        # create_task() has not entered the coroutine yet. Shutdown must still
        # snapshot this accepted submission before its first event-loop turn.
        (submitted,) = executor.pending()
        assert not started.is_set() and not submitted.done()
        pending = service.shutdown()

        assert pending == (submitted,)
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 2)
        await asyncio.sleep(0)
        assert submitted.done()
        assert executor.pending() == ()
    finally:
        service.shutdown()


async def test_executor_runs_sync_job_in_worker_and_releases_instance_slot():
    import threading
    from apscheduler.executors.base import MaxInstancesReachedError
    from apscheduler.triggers.date import DateTrigger
    from app.services.scheduler import SchedulerService

    service = SchedulerService()
    service.start(paused=True)
    try:
        assert service.scheduler is not None and service._executor is not None
        loop_thread = threading.get_ident()
        worker_threads = []

        def work():
            worker_threads.append(threading.get_ident())

        job = service.scheduler.add_job(
            work, trigger=DateTrigger(run_date=datetime.now(timezone.utc) + timedelta(minutes=1)),
            id="test:sync-slot", max_instances=1,
        )
        executor = service._executor
        executor.submit_job(job, [datetime.now(timezone.utc)])
        (first,) = executor.pending()
        with pytest.raises(MaxInstancesReachedError):
            executor.submit_job(job, [datetime.now(timezone.utc)])

        await first
        await asyncio.sleep(0)
        assert executor.pending() == ()
        assert len(worker_threads) == 1 and worker_threads[0] != loop_thread

        executor.submit_job(job, [datetime.now(timezone.utc)])
        (second,) = executor.pending()
        await second
        await asyncio.sleep(0)
        assert executor.pending() == () and len(worker_threads) == 2
    finally:
        service.shutdown()


async def test_repeated_cancel_during_startup_still_closes_writer(lifecycle):
    main, events, store = lifecycle
    blocked = asyncio.Event()

    async def pause():
        blocked.set()
        await asyncio.Event().wait()

    main.scheduler_service.reconcile_groups.side_effect = pause

    async def startup():
        async with main.lifespan(main.app):
            pytest.fail("cancelled startup entered request loop")

    task = asyncio.create_task(startup())
    await asyncio.wait_for(blocked.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert events[-1] == "disposed" and store._writer is None
