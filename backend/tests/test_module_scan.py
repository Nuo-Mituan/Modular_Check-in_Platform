"""Real SQLite transactions and scheduler jobs for directory reconciliation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import module_loader as loader
from app.config import settings
from app.crypto import EncryptionContext, parameter_cipher
from app.models import Base, Module, ModuleRetry, ModuleSchedule, User
from app.routers import modules
from app.schemas import ToggleRequest
from app.services import scheduler, schedules
from app.timeutils import utcnow


@pytest.fixture
async def sessions(tmp_path, monkeypatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scan.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(settings, "modules_dir", tmp_path / "modules")
    for service in (scheduler, schedules, modules):
        monkeypatch.setattr(service, "SessionLocal", factory)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory.begin() as db:
        db.add(User(id=1, username="test", password_hash="unused"))
    instance = scheduler.SchedulerService()
    instance._scheduler = AsyncIOScheduler(timezone=settings.timezone_info)
    instance._scheduler.start(paused=True)
    monkeypatch.setattr(modules, "scheduler_service", instance)
    try:
        yield factory
    finally:
        instance.shutdown()
        await engine.dispose()


def write_module(directory: str, **fields: object) -> None:
    folder = settings.modules_dir / directory
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.json").write_text(json.dumps({"name": directory, **fields}), "utf-8")
    (folder / "main.py").write_text("async def run(params): return {'success': True}", "utf-8")


async def test_concurrent_create_only_rolls_back_its_own_insert(sessions, monkeypatch) -> None:
    """Both transactions miss, then the winner commits before the loser's INSERT."""
    config = loader.ModuleConfig(name="winner")
    checked = asyncio.Event()
    committed = asyncio.Event()

    async def competitor() -> int:
        async with sessions() as db:
            sibling = Module(key="sibling", name="pending")
            db.add(sibling)
            scalar = db.scalar

            async def observe_miss(*args, **kwargs):
                value = await scalar(*args, **kwargs)
                if not checked.is_set():
                    assert value is None
                    checked.set()
                    await committed.wait()
                return value

            monkeypatch.setattr(db, "scalar", observe_miss)
            result = await loader._create_or_get_module(db, "shared", config)
            assert db.is_active and db.in_transaction()
            assert await db.scalar(select(Module.id).where(Module.key == "sibling")) == sibling.id
            sibling.name = "committed"
            await db.commit()
            return result.id

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        loser = tasks.create_task(competitor())
        await checked.wait()
        async with sessions.begin() as db:
            winner = await loader._create_or_get_module(db, "shared", config)
        committed.set()
    assert loser.result() == winner.id
    async with sessions() as db:
        assert (await db.scalars(select(Module.id).where(Module.key == "shared"))).all() == [
            winner.id
        ]
        assert await db.scalar(select(Module.name).where(Module.key == "sibling")) == "committed"


async def test_first_successful_savepoint_still_belongs_to_outer_transaction(sessions) -> None:
    async with sessions() as db:
        await loader._create_or_get_module(db, "new", loader.ModuleConfig(name="new"))
        await db.rollback()
    async with sessions() as db:
        assert await db.scalar(select(Module.id)) is None


async def test_scan_releases_failed_writer_before_rebuilding_session(sessions, monkeypatch) -> None:
    from app import database

    for key in ("alpha", "beta"):
        await asyncio.to_thread(write_module, key)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    create = loader._create_or_get_module
    async with sessions() as original:

        async def fail_after_first_insert(db, key, config, **kwargs):
            if db is original and await db.scalar(select(Module.id)) is not None:
                monkeypatch.setattr(db, "execute", AsyncMock(side_effect=RuntimeError("offline")))
                raise loader.ModuleError("lookup failed")
            return await create(db, key, config, **kwargs)

        monkeypatch.setattr(loader, "_create_or_get_module", fail_after_first_insert)
        result = await loader.sync_modules(original)
        assert result.session_rebuilt and not original.in_transaction()
        assert (result.added, result.updated, result.invalid) == (2, 0, [])
    async with sessions() as db:
        assert sorted(await db.scalars(select(Module.key))) == ["alpha", "beta"]


async def test_scan_rechecks_directory_in_a_session_that_already_loaded_the_module(
    sessions,
) -> None:
    await asyncio.to_thread(write_module, "new", directory_name="new", legacy_key="old")
    async with sessions.begin() as db:
        db.add(Module(id=1, key="old", name="old", directory_name="old", enabled=True))
    async with sessions() as uploader:
        cached = await uploader.get(Module, 1)
        assert cached.directory_name == "old"
        async with sessions() as scanner:
            assert not (await loader.sync_modules(scanner)).invalid
        # An upload may have looked up a directory before the competing scan.
        # Its session should retain unrelated changes but pick up the new mapping.
        cached.start_time = "07:10"
        result = await loader.sync_modules(uploader)
        assert not result.invalid and result.updated == 1
        assert cached.directory_name == "new" and not cached.load_error
    async with sessions() as db:
        row = (await db.scalars(select(Module))).one()
        assert (row.key, row.start_time, row.enabled, row.load_error) == (
            "old",
            "07:10",
            True,
            None,
        )


@pytest.mark.parametrize("previous", [None, "", "original"])
async def test_renamed_directory_keeps_user_data_across_scans(sessions, previous) -> None:
    await asyncio.to_thread(write_module, "new", directory_name="new", legacy_key="original")
    context = EncryptionContext(user_id=1, module_key="original", account_index=-1)
    ciphertext = parameter_cipher.encrypt({"color": "blue"}, context)
    async with sessions.begin() as db:
        row = Module(
            key="original",
            name="old",
            enabled=True,
            directory_name=previous,
            params_encrypted=ciphertext,
            start_time="12:15",
            end_time="14:30",
        )
        db.add(row)
        await db.flush()
        plan = ModuleSchedule(
            module_id=row.id,
            period_start=utcnow().date(),
            scheduled_at=utcnow() + timedelta(hours=1),
        )
        db.add(plan)
    for _ in range(3):
        async with sessions() as db:
            result = await loader.sync_modules(db)
            assert not result.invalid
            assert (result.added, result.updated, result.total) == (0, 1, 1)
            saved = (await db.scalars(select(Module))).one()
            assert (saved.id, saved.key, saved.directory_name) == (row.id, "original", "new")
            assert saved.enabled and saved.load_error is None
            assert parameter_cipher.decrypt(saved.params_encrypted, context) == {"color": "blue"}
            assert (saved.start_time, saved.end_time) == ("12:15", "14:30")
            saved_plan = (await db.scalars(select(ModuleSchedule))).one()
            assert (saved_plan.id, saved_plan.scheduled_at) == (plan.id, plan.scheduled_at)


@pytest.mark.parametrize("other_directory", [None, "shared"])
async def test_duplicate_effective_directory_stops_both_owners(sessions, other_directory) -> None:
    await asyncio.to_thread(write_module, "shared")
    async with sessions.begin() as db:
        db.add_all(
            [
                Module(key="old", name="first", enabled=True, directory_name="shared"),
                Module(key="shared", name="second", enabled=True, directory_name=other_directory),
            ]
        )
    async with sessions() as db:
        result = await loader.sync_modules(db)
        assert result.added == result.updated == 0
        assert {key for key, _ in result.invalid} == {"old", "shared"}
        rows = (await db.scalars(select(Module).order_by(Module.id))).all()
        assert [row.name for row in rows] == ["first", "second"]
        assert all(row.enabled and "冲突" in row.load_error for row in rows)


async def test_live_legacy_directory_is_not_reassigned(sessions) -> None:
    await asyncio.to_thread(write_module, "z_old")
    await asyncio.to_thread(write_module, "a_new", directory_name="a_new", legacy_key="z_old")
    async with sessions.begin() as db:
        db.add(Module(key="z_old", name="old", enabled=True))
    async with sessions() as db:
        result = await loader.sync_modules(db)
        saved = await db.scalar(select(Module).where(Module.key == "z_old"))
        assert saved.directory_name == "z_old" and saved.name == "z_old" and saved.enabled
        assert saved.load_error is None
        assert any(key == "a_new" for key, _ in result.invalid)


async def test_bound_api_key_cannot_be_reused_by_a_stray_directory(sessions) -> None:
    for folder in ("old", "mapped"):
        await asyncio.to_thread(write_module, folder)
    async with sessions.begin() as db:
        db.add(Module(key="old", name="before", directory_name="mapped", enabled=True))
    async with sessions() as db:
        result = await loader.sync_modules(db)
        row = (await db.scalars(select(Module))).one()
        assert row.name == row.directory_name == "mapped" and row.load_error is None
        assert any(key == "old" for key, _ in result.invalid)


async def seed_jobs(sessions) -> int:
    await asyncio.to_thread(write_module, "physical")
    now = utcnow()
    async with sessions.begin() as db:
        module = Module(key="public", directory_name="physical", name="saved", enabled=True)
        db.add(module)
        await db.flush()
        due = now + timedelta(minutes=30)
        db.add(
            ModuleSchedule(
                module_id=module.id,
                period_start=now.astimezone(settings.timezone_info).date(),
                scheduled_at=due,
            )
        )
        db.add(
            ModuleRetry(
                module_id=module.id,
                retry_at=due,
                cycle_id=now.date().isoformat(),
                accounts=[],
                notify=False,
            )
        )
    service = modules.scheduler_service
    await service.refresh_module(module.id)
    await service.recover_retries()
    assert {"plan", "exec", "retry"} <= job_kinds(module.id)
    return module.id


def job_kinds(module_id: int) -> set[str]:
    active = modules.scheduler_service.scheduler
    assert active is not None
    return {
        job.id.split(":")[-1]
        for job in active.get_jobs()
        if job.id.startswith(f"module:{module_id}:")
    }


@pytest.mark.parametrize("failure", ["main.py", "config.json", "malformed"])
async def test_failed_scan_suspends_jobs_until_repaired(sessions, failure) -> None:
    module_id = await seed_jobs(sessions)
    directory = settings.modules_dir / "physical"
    if failure == "malformed":
        await asyncio.to_thread((directory / "config.json").write_text, "{", "utf-8")
    else:
        await asyncio.to_thread((directory / failure).unlink)
    async with sessions() as db:
        response = await modules.scan_modules(db)
    async with sessions() as db:
        [listed] = await modules.list_modules(db)
        [error] = response.invalid
        assert (error.key, error.error) == (listed.key, listed.load_error)
        assert (
            listed.enabled and ("config.json" if failure == "malformed" else failure) in error.error
        )
        assert listed.schedule_status != "pending" and listed.current_schedule_at is None
        assert (await db.get(ModuleRetry, module_id)).retry_at is not None
    assert not job_kinds(module_id)
    await modules.scheduler_service.recover_retries()
    assert not job_kinds(module_id)
    await asyncio.to_thread(write_module, "physical")
    async with sessions() as db:
        assert not (await modules.scan_modules(db)).invalid
        [listed] = await modules.list_modules(db)
        assert listed.enabled and not listed.load_error and listed.schedule_status == "pending"
    assert {"exec", "plan", "retry"} <= job_kinds(module_id)


@pytest.mark.parametrize("scanned", [True, False])
async def test_pause_without_reading_bad_config_cancels_jobs_and_retry(
    sessions, monkeypatch, scanned
) -> None:
    module_id = await seed_jobs(sessions)
    config = settings.modules_dir / "physical" / "config.json"
    await asyncio.to_thread(config.write_text, "{", "utf-8")
    if scanned:
        async with sessions() as db:
            await modules.scan_modules(db)
    async with sessions() as db:
        with monkeypatch.context() as mp:
            read = AsyncMock(side_effect=AssertionError("pause must not read the live config"))
            mp.setattr("app.services.module_update._live_config", read)
            paused = await modules.toggle_module(module_id, ToggleRequest(enabled=False), db)
            read.assert_not_awaited()
        assert not paused.enabled and not job_kinds(module_id)
    async with sessions() as db:
        assert not (await db.get(Module, module_id)).enabled
        assert await db.get(ModuleRetry, module_id) is None
        assert (await db.scalars(select(ModuleSchedule.status))).one() == "cancelled"
        with pytest.raises(HTTPException) as exc:
            await modules.toggle_module(module_id, ToggleRequest(enabled=True), db)
        assert exc.value.status_code == 409
    await asyncio.to_thread(write_module, "physical")
    async with sessions() as db:
        await modules.scan_modules(db)
        assert not job_kinds(module_id)
        assert (await modules.toggle_module(module_id, ToggleRequest(enabled=True), db)).enabled
    assert "plan" in job_kinds(module_id)


@pytest.mark.parametrize("operation", ["pause", "scan", "add"])
async def test_inflight_refresh_cannot_restore_withdrawn_jobs(
    sessions, monkeypatch, operation
) -> None:
    from app.models import ModuleGroup
    from app.routers import groups as group_routes
    from app.schemas import GroupModuleAdd

    module_id = await seed_jobs(sessions)
    service = modules.scheduler_service
    ready = asyncio.Event()
    resume = asyncio.Event()
    ensure = scheduler.ensure_current_schedule

    async def delay_result(target: int):
        plan = await ensure(target)
        ready.set()
        await resume.wait()
        return plan

    monkeypatch.setattr(scheduler, "ensure_current_schedule", delay_result)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.refresh_module(module_id))
        await ready.wait()
        async with sessions() as db:
            if operation == "scan":
                await asyncio.to_thread((settings.modules_dir / "physical" / "main.py").unlink)
                await modules.scan_modules(db)
            elif operation == "pause":
                await modules.toggle_module(module_id, ToggleRequest(enabled=False), db)
            else:
                db.add(ModuleGroup(id=1, name="serial", type="execution"))
                await db.commit()
                monkeypatch.setattr(group_routes, "scheduler_service", service)
                monkeypatch.setattr(group_routes, "reconcile_group_after_update", AsyncMock())
                await group_routes.add_group_module(1, GroupModuleAdd(module_id=module_id), db)
        resume.set()
    assert job_kinds(module_id) == ({"retry"} if operation == "add" else set())


async def test_failed_pause_preserves_jobs_and_pending_rows(sessions, monkeypatch) -> None:
    module_id = await seed_jobs(sessions)
    before = job_kinds(module_id)
    async with sessions() as db:
        monkeypatch.setattr(
            db, "commit", AsyncMock(side_effect=RuntimeError("pause commit failed"))
        )
        with pytest.raises(RuntimeError, match="pause commit failed"):
            await modules.toggle_module(module_id, ToggleRequest(enabled=False), db)
        await db.rollback()
    async with sessions() as db:
        assert (await db.get(Module, module_id)).enabled
        assert await db.get(ModuleRetry, module_id) is not None
        assert await db.scalar(select(ModuleSchedule.status)) == "pending"
    assert job_kinds(module_id) == before


@pytest.mark.parametrize("method", ["toggle", "save"])
async def test_cannot_enable_without_entry_even_before_scan(sessions, method) -> None:
    from app.schemas import ModuleUpdateRequest

    module_id = await seed_jobs(sessions)
    async with sessions() as db:
        await modules.toggle_module(module_id, ToggleRequest(enabled=False), db)
        await asyncio.to_thread((settings.modules_dir / "physical" / "main.py").unlink)
        with pytest.raises(HTTPException) as error:
            if method == "toggle":
                await modules.toggle_module(module_id, ToggleRequest(enabled=True), db)
            else:
                await modules.update_module(module_id, ModuleUpdateRequest(enabled=True), db)
        assert error.value.status_code == 409 and "main.py" in error.value.detail
    async with sessions() as db:
        assert not (await db.get(Module, module_id)).enabled and not job_kinds(module_id)


async def test_dispatched_retry_does_not_destroy_suspended_retry(sessions, monkeypatch) -> None:
    from app.services import execution

    module_id = await seed_jobs(sessions)
    monkeypatch.setattr(execution, "SessionLocal", sessions)
    await asyncio.to_thread((settings.modules_dir / "physical" / "main.py").unlink)
    async with sessions() as db:
        await modules.scan_modules(db)
    assert await modules.scheduler_service._run_timeout_retry(module_id) is None
    async with sessions() as db:
        assert await db.get(ModuleRetry, module_id) is not None
        assert not job_kinds(module_id)


async def test_pause_serializes_with_new_plan_generation(sessions, monkeypatch) -> None:
    """A planner which already read enabled=True must commit before cancellation."""
    await asyncio.to_thread(write_module, "planner")
    async with sessions.begin() as db:
        db.add(Module(id=1, key="planner", name="planner", enabled=True))
    entered = asyncio.Event()
    now = utcnow()
    lock = schedules._lock_for(1)
    acquire = lock.acquire

    async def observe_acquire():
        entered.set()
        return await acquire()

    async def pause() -> None:
        async with sessions() as db:
            await modules.toggle_module(1, ToggleRequest(enabled=False), db)
            entered.set()

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with lock:
            monkeypatch.setattr(lock, "acquire", observe_acquire)
            tasks.create_task(pause())
            await entered.wait()
            # Pause is waiting on this planner, or has already incorrectly
            # committed before the in-flight planner could write its result.
            async with sessions.begin() as db:
                db.add(
                    ModuleSchedule(
                        module_id=1, scheduled_at=now + timedelta(hours=1), period_start=now.date()
                    )
                )
    async with sessions() as db:
        assert not (await db.get(Module, 1)).enabled
        assert await db.scalar(select(ModuleSchedule.status)) == "cancelled"


async def test_multiple_legacy_claimants_leave_original_unassigned(sessions) -> None:
    for name in ("first", "second"):
        await asyncio.to_thread(write_module, name, directory_name=name, legacy_key="original")
    async with sessions.begin() as db:
        db.add(Module(key="original", name="original", enabled=True))
    async with sessions() as db:
        result = await loader.sync_modules(db)
        assert result.added == result.updated == 0
        row = (await db.scalars(select(Module))).one()
        assert row.key == row.name == "original" and row.directory_name is None
        assert row.enabled and "冲突" in row.load_error
        assert "first" in row.load_error and "second" in row.load_error


async def test_bad_directory_declaration_does_not_rebind_a_valid_owner(sessions) -> None:
    await asyncio.to_thread(write_module, "physical", directory_name="elsewhere", legacy_key="old")
    async with sessions.begin() as db:
        db.add(Module(key="old", name="still here", directory_name="physical", enabled=True))
    async with sessions() as db:
        result = await loader.sync_modules(db)
        row = (await db.scalars(select(Module))).one()
        assert row.directory_name == "physical" and row.name == "still here"
        assert result.invalid == [(row.key, row.load_error)] and "不一致" in row.load_error


async def test_concurrent_scans_sharing_a_stripe_do_not_block_the_sqlite_writer(
    sessions, monkeypatch
) -> None:
    import threading

    for name in ("alpha", "beta"):
        await asyncio.to_thread(write_module, name)
    barrier = threading.Barrier(2, timeout=5)
    scan = loader.scan_modules

    def simultaneous_scan():
        result = scan()
        barrier.wait()
        return result

    monkeypatch.setattr(loader, "scan_modules", simultaneous_scan)
    monkeypatch.setattr(loader, "_KEY_LOCKS", [asyncio.Lock()] * loader._LOCK_STRIPES)

    async def run_scan():
        async with sessions() as db:
            connection = await db.connection()
            await connection.exec_driver_sql("PRAGMA busy_timeout=1000")
            return await loader.sync_modules(db)

    async with asyncio.timeout(10):
        results = await asyncio.gather(run_scan(), run_scan(), return_exceptions=True)
    counts = []
    for result in results:
        assert isinstance(result, loader.SyncResult), results
        counts.append((result.added, result.updated))
    assert sorted(counts) == [(0, 2), (2, 0)]
    async with sessions() as db:
        assert set(await db.scalars(select(Module.key))) == {"alpha", "beta"}


async def test_retry_recovery_that_started_before_pause_cannot_restore_a_job(
    sessions, monkeypatch
) -> None:
    module_id = await seed_jobs(sessions)
    service = modules.scheduler_service
    service.unschedule_retry(module_id)
    read = asyncio.Event()
    resume = asyncio.Event()

    class DelayedRead(AsyncSession):
        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            read.set()
            await resume.wait()
            return result

    monkeypatch.setattr(
        scheduler, "SessionLocal", async_sessionmaker(sessions.kw["bind"], class_=DelayedRead)
    )
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.recover_retries())
        await read.wait()
        async with sessions() as db:
            await modules.toggle_module(module_id, ToggleRequest(enabled=False), db)
        resume.set()
    assert not job_kinds(module_id)


@pytest.mark.parametrize("count", [1, 24, 96])
async def test_scan_select_count_is_batched(sessions, count):
    from sqlalchemy import event

    scanned = [loader.ScannedModule(key=f"m{i}", path=settings.modules_dir / f"m{i}",
                                    config=loader.ModuleConfig(name=f"m{i}")) for i in range(count)]
    engine = sessions.kw["bind"].sync_engine
    statements = []

    def record(_conn, _cursor, sql, *_):
        if sql.lstrip().upper().startswith("SELECT"):
            statements.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    try:
        counts = []
        for fresh in [True, False]:
            statements.clear()
            async with sessions() as db:
                result = await loader._apply_scan(db, scanned, None)
                assert result.added == (count if fresh else 0)
                assert result.updated == (0 if fresh else count)
                assert [row.key for row in result.modules] == [f"m{i}" for i in range(count)]
            counts.append(len(statements))
        assert counts == [2, 2], (count, counts)
    finally:
        event.remove(engine, "before_cursor_execute", record)
