"""Exercise group and module locks, including writes that bypass the service."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import migrations
from app.models import Base, Module, ModuleGroup, ModuleGroupMember, User
from app.routers import groups as routes
from app.schemas import GroupModuleAdd
from app.services import execution, module_groups as groups
from app.services.lock_registry import KeyLockRegistry


@pytest.fixture
async def sessions(tmp_path, monkeypatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'groups.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    for service in (groups, execution, migrations):
        monkeypatch.setattr(service, "SessionLocal", factory)
    monkeypatch.setattr(migrations, "engine", engine)
    monkeypatch.setattr(execution, "_module_locks", KeyLockRegistry[int]())
    monkeypatch.setattr(routes, "reconcile_group_after_update", AsyncMock())
    monkeypatch.setattr(routes.scheduler_service, "refresh_group", AsyncMock())
    monkeypatch.setattr(routes.scheduler_service, "refresh_module", AsyncMock())
    async with factory.begin() as db:
        db.add(User(id=1, username="test", password_hash="unused"))
        db.add_all(Module(id=i, key=f"m{i}", name=f"module{i}") for i in (1, 2))
        for i in range(1, 5):
            db.add(ModuleGroup(id=i, name=f"g{i}", type="execution" if i < 3 else "normal"))
    try:
        yield factory
    finally:
        await engine.dispose()


def member(group_id: int, module_id: int = 1) -> ModuleGroupMember:
    return ModuleGroupMember(group_id=group_id, module_id=module_id, position=0)


async def owners(db: AsyncSession) -> set[int]:
    return set(
        await db.scalars(select(ModuleGroupMember.group_id).where(ModuleGroupMember.module_id == 1))
    )


async def test_group_lock_cache_releases_deleted_groups_and_preserves_waiters(sessions) -> None:
    registry = groups._group_locks
    assert isinstance(registry, KeyLockRegistry)
    lock = groups._group_lock(1)
    await lock.acquire()
    waiter = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    try:
        async with sessions() as db:
            for group_id in range(5, 30):
                db.add(ModuleGroup(id=group_id, type="normal", name=f"disposable-{group_id}"))
            await db.commit()
            for group_id in range(5, 30):
                await groups.delete_group(db, group_id)
        for key in range(1000, 1500):
            groups._group_lock(key)
        assert groups._group_lock(1) is lock
        with pytest.raises(groups.GroupExecutionBusyError):
            async with groups.group_operation_guard(1):
                pytest.fail("busy group admitted a write")
        lock.release()
        for key in range(2000, 2500):
            groups._group_lock(key)
        assert groups._group_lock(1) is lock
        await asyncio.wait_for(waiter, 1)
        assert lock.locked()
    finally:
        if not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        if lock.locked():
            lock.release()
    del lock, waiter
    for key in range(3000, 3500):
        groups._group_lock(key)
    assert registry.size() <= 256


async def test_two_sessions_contend_for_one_module_then_reassign(sessions, monkeypatch) -> None:
    first_at_commit = asyncio.Event()
    finish = asyncio.Event()

    async def first_request() -> None:
        async with sessions() as db:
            commit = db.commit

            async def hold_commit() -> None:
                first_at_commit.set()
                await finish.wait()
                await commit()

            monkeypatch.setattr(db, "commit", hold_commit)
            await routes.add_group_module(1, GroupModuleAdd(module_id=1), db)

    async with asyncio.timeout(10):
        request = asyncio.create_task(first_request())
        try:
            await first_at_commit.wait()
            async with sessions() as db:
                with pytest.raises(HTTPException) as busy:
                    await routes.add_group_module(2, GroupModuleAdd(module_id=1), db)
                assert busy.value.status_code == 409
        finally:
            finish.set()
            await request
    async with sessions() as db:
        assert await owners(db) == {1}
        with pytest.raises(HTTPException) as duplicate:
            await routes.add_group_module(2, GroupModuleAdd(module_id=1), db)
        assert duplicate.value.status_code == 400 and "其他执行分组" in duplicate.value.detail
        for group_id in (1, 3, 4):
            await groups.add_module(db, group_id, 1)
        assert await owners(db) == {1, 3, 4}
        await groups.remove_module(db, 1, 1)
        await groups.add_module(db, 2, 1)
        assert await owners(db) == {2, 3, 4}
        await routes.delete_group(2, db)
        await groups.add_module(db, 1, 1)
        assert await owners(db) == {1, 3, 4}


@pytest.mark.parametrize("operation", ["add", "remove", "delete"])
async def test_member_operations_reject_a_busy_module_and_release_locks(
    sessions, operation
) -> None:
    async with sessions() as db:
        if operation != "add":
            await groups.add_module(db, 1, 1)
            await groups.add_module(db, 1, 2)
        async with execution.module_deletion_guard(2):
            with pytest.raises(HTTPException) as error:
                if operation == "add":
                    await routes.add_group_module(1, GroupModuleAdd(module_id=2), db)
                elif operation == "remove":
                    await routes.remove_group_module(1, 2, db)
                else:
                    await routes.delete_group(1, db)
            assert error.value.status_code == 409
        assert not groups._group_lock(1).locked()
        assert not any(lock.locked() for lock in execution._module_locks.values())
        group = await groups.get_group(db, 1)
        assert len(group.members) == (0 if operation == "add" else 2)


async def test_database_accepts_one_of_two_simultaneous_writers(sessions) -> None:
    barrier = asyncio.Barrier(2)

    async def insert(group_id: int) -> bool:
        async with sessions() as db:
            db.add(member(group_id))
            await barrier.wait()
            try:
                await db.commit()
                return True
            except IntegrityError as exc:
                assert "uq_module_execution_group" in str(exc.orig)
                await db.rollback()
                return False

    async with asyncio.timeout(10):
        results = await asyncio.gather(insert(1), insert(2))
    assert sum(results) == 1
    async with sessions() as db:
        assert await owners(db) == {1 if results[0] else 2}


async def test_database_rejects_retarget_and_group_type_change(sessions) -> None:
    async with sessions.begin() as db:
        db.add_all([member(1), member(2, 2), member(3), member(4)])
    for change in (
        update(ModuleGroupMember).where(ModuleGroupMember.group_id == 2).values(module_id=1),
        update(ModuleGroupMember).where(ModuleGroupMember.group_id == 3).values(group_id=2),
        update(ModuleGroup).where(ModuleGroup.id == 3).values(type="execution"),
    ):
        async with sessions() as db:
            with pytest.raises(IntegrityError, match="uq_module_execution_group"):
                await db.execute(change)
            await db.rollback()
            assert await owners(db) == {1, 3, 4}
    async with sessions.begin() as db:
        await db.execute(update(ModuleGroup).where(ModuleGroup.id == 1).values(type="normal"))
        await db.execute(update(ModuleGroup).where(ModuleGroup.id == 3).values(type="execution"))
        assert await groups.execution_group_for_module(db, 1) == 3


async def test_integrity_conflict_after_precheck_rolls_back_and_uses_existing_400(
    sessions, monkeypatch
) -> None:
    async with sessions() as db:
        commit = db.commit

        async def compete() -> None:
            async with sessions.begin() as winner:
                winner.add(member(1))
            await commit()

        monkeypatch.setattr(db, "commit", compete)
        with pytest.raises(HTTPException) as error:
            await routes.add_group_module(2, GroupModuleAdd(module_id=1), db)
        assert error.value.status_code == 400 and "其他执行分组" in error.value.detail
        assert db.is_active and await owners(db) == {1}
        assert isinstance(routes.scheduler_service.refresh_group, AsyncMock)
        routes.scheduler_service.refresh_group.assert_not_awaited()
        routes.reconcile_group_after_update.assert_not_awaited()


@pytest.mark.parametrize("conflict", [False, True])
async def test_upgrade_is_idempotent_and_never_resolves_ambiguous_owners(
    sessions, conflict
) -> None:
    async with migrations.engine.begin() as conn:
        # Simulate the old schema by removing only the new ownership guards.
        guards = (
            (
                await conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN "
                    "('module_groups','module_group_members')"
                )
            )
            .scalars()
            .all()
        )
        for guard in guards:
            await conn.exec_driver_sql(f'DROP TRIGGER "{guard}"')
    async with sessions.begin() as db:
        db.add_all([member(1), member(3), member(4)])
        if conflict:
            db.add(member(2))
    if conflict:
        with pytest.raises(RuntimeError, match=r"module_id=1.*1,2"):
            await migrations.migrate_schema()
        async with sessions() as db:
            assert await owners(db) == {1, 2, 3, 4}
            # A human has explicitly chosen group 1. Only now may migration resume.
            await groups.remove_module(db, 2, 1)
    await migrations.migrate_schema()
    await migrations.migrate_schema()
    async with sessions() as db:
        assert await owners(db) == {1, 3, 4}
        db.add(member(2))
        with pytest.raises(IntegrityError, match="uq_module_execution_group"):
            await db.commit()
        await db.rollback()
        assert await owners(db) == {1, 3, 4}
    async with migrations.engine.connect() as conn:
        assert (await conn.exec_driver_sql("PRAGMA integrity_check")).scalar() == "ok"
        assert (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all() == []


async def test_same_membership_committed_during_precheck_remains_idempotent(
    sessions, monkeypatch
) -> None:
    async with sessions() as db:
        commit = db.commit

        async def compete() -> None:
            async with sessions.begin() as winner:
                winner.add(member(1))
            await commit()

        monkeypatch.setattr(db, "commit", compete)
        detail = await routes.add_group_module(1, GroupModuleAdd(module_id=1), db)
        assert db.is_active and detail.module_ids == [1]
        assert await owners(db) == {1}


async def test_unrelated_integrity_error_is_not_misreported_as_a_conflict(
    sessions, monkeypatch
) -> None:
    async with sessions() as db:
        fault = IntegrityError("INSERT", {}, RuntimeError("unrelated failure"))
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=fault))
        with pytest.raises(IntegrityError, match="unrelated failure"):
            await routes.add_group_module(1, GroupModuleAdd(module_id=1), db)
        assert not await owners(db)
        assert not groups._group_lock(1).locked() and not execution._lock_for(1).locked()


@pytest.mark.parametrize("rename", [False, True])
async def test_group_name_conflict_after_precheck(sessions, monkeypatch, rename) -> None:
    from app.schemas import ModuleGroupCreate, ModuleGroupUpdate

    async with sessions() as db:
        commit = db.commit

        async def compete():
            async with sessions.begin() as winner:
                (await winner.get(ModuleGroup, 3)).name = "winner"
            await commit()

        monkeypatch.setattr(db, "commit", compete)
        with pytest.raises(HTTPException) as exc:
            if rename:
                await routes.update_group(4, ModuleGroupUpdate(name="winner"), db)
            else:
                await routes.create_group(ModuleGroupCreate(name="winner"), db)
        assert exc.value.status_code == 400 and exc.value.detail == "分组名称已存在"
        assert db.is_active
        assert list(await db.scalars(select(ModuleGroup.id).where(ModuleGroup.name == "winner"))) == [3]
