"""Invariants for scan identity, availability and exclusive group membership."""

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import module_loader as loader
from app.config import settings as config
from app.models import Module, ModuleGroup, ModuleGroupMember, ModuleSchedule
from app.services import module_groups, schedules
from app.services.module_directories import (
    DirectoryConflictError,
    owns_directory,
    require_exclusive_directory,
)
from app.services.module_upload import StagedModule, recover_staged_directories


@settings(max_examples=30, deadline=None)
@given(
    bindings=st.lists(st.sampled_from([None, "", "a", "b", "physical"]), min_size=1, max_size=3),
    directory=st.sampled_from(["a", "b", "physical"]),
    key=st.sampled_from(["a", "b", "new"]),
)
@pytest.mark.property
def test_ownership_matches_effective_directory(bindings, directory, key) -> None:
    """ADR-INVARIANT: module-directory-ownership"""

    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Module.__table__.create)
            async with AsyncSession(engine) as db:
                rows = [Module(key=k, name=k, directory_name=d) for k, d in zip("abc", bindings)]
                db.add_all(rows)
                await db.flush()
                owners = {row.key for row in rows if (row.directory_name or row.key) == directory}
                assert set(await db.scalars(select(Module.key).where(owns_directory(directory)))) == owners
                if owners - {key}:
                    with pytest.raises(DirectoryConflictError):
                        await require_exclusive_directory(db, key, directory)
                else:
                    await require_exclusive_directory(db, key, directory)
        finally:
            await engine.dispose()

    asyncio.run(check())


@settings(max_examples=40, deadline=None)
@given(
    existing=st.booleans(),
    phase=st.sampled_from(["ready", "moved", "published", "committed", "undo", "restored"]),
    restarts=st.integers(1, 4),
)
@pytest.mark.property
def test_recovery_uses_only_committed_installation(existing, phase, restarts) -> None:
    """ADR-INVARIANT: module-upload-commit"""
    with TemporaryDirectory() as root, patch.object(config, "modules_dir", Path(root)):
        staged = StagedModule.create("physical")
        target = staged.target
        new, old = staged.stage / "new", staged.stage / "old"
        if existing:
            target.mkdir()
            (target / "main.py").write_text("original")
        new.mkdir(parents=True)
        (new / "main.py").write_text("updated")
        if phase == "moved":
            if existing:
                os.replace(target, old)
            else:
                (staged.stage / "creating").touch()
        elif phase != "ready":
            staged.publish("physical", overwrite=True)
            if phase in {"undo", "restored"}:
                os.replace(target, new)
            if phase == "restored" and existing:
                os.replace(old, target)

        committed = phase == "committed"
        for _ in range(restarts):
            recover_staged_directories({staged.marker: target.name} if committed else {})
            assert target.exists() == (existing or committed)
            if target.exists():
                assert (target / "main.py").read_text() == ("updated" if committed else "original")
            assert not list(Path(root).glob(".upload-*"))


@settings(max_examples=16, deadline=None)
@given(
    initial=st.sampled_from([None, "", "old", "mapped"]),
    enabled=st.booleans(),
    scans=st.lists(st.sampled_from([None, "缺少 main.py", "config.json 校验失败"]), max_size=6),
)
@pytest.mark.property
def test_scan_preserves_original_identity_and_enabled_intent(initial, enabled, scans) -> None:
    """ADR-INVARIANT: module-scan-identity"""

    async def check(root: Path) -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Module.__table__.create)
            async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as db:
                db.add(
                    Module(
                        id=7,
                        key="old",
                        name="before",
                        enabled=enabled,
                        directory_name=initial,
                        start_time="11:45",
                        end_time="12:00",
                    )
                )
                await db.commit()
                for error in [None, *scans, None]:
                    manifest = loader.ModuleConfig(
                        name="new", directory_name="mapped", legacy_key="old"
                    )
                    item = loader.ScannedModule(
                        "mapped", root / "mapped", None if error else manifest, error
                    )
                    with patch.object(loader, "scan_modules", return_value=[item]):
                        result = await loader.sync_modules(db)
                    assert result.invalid == ([("old", error)] if error else [])
                    assert result.total == 1
                    db.expire_all()
                    row = (await db.scalars(select(Module))).one()
                    assert (row.id, row.key, row.directory_name) == (7, "old", "mapped")
                    assert (row.start_time, row.end_time) == ("11:45", "12:00")
                    assert row.enabled is enabled and row.load_error == error
        finally:
            await engine.dispose()

    with TemporaryDirectory() as directory, patch.object(config, "modules_dir", Path(directory)):
        asyncio.run(check(Path(directory)))


@settings(deadline=None)
@given(
    enabled=st.booleans(),
    error=st.sampled_from([None, "缺少 main.py", "配置无效"]),
    status=st.sampled_from(["pending", "fallback", "cancelled", "running", "executed", "missed"]),
)
@pytest.mark.property
def test_dispatched_job_cannot_consume_a_suspended_plan(enabled, error, status) -> None:
    """ADR-INVARIANT: module-scan-availability"""

    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(timezone.utc)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Module.__table__.create)
                await conn.run_sync(ModuleSchedule.__table__.create)
                await conn.run_sync(ModuleGroup.__table__.create)
                await conn.run_sync(ModuleGroupMember.__table__.create)
            async with factory.begin() as db:
                db.add(Module(id=1, key="m", name="m", enabled=enabled, load_error=error))
                row = ModuleSchedule(
                    id=2, module_id=1, period_start=now.astimezone(config.timezone_info).date(),
                    scheduled_at=now, status=status,
                )
                db.add(row)
            expected = enabled and not error and status in {"pending", "fallback"}
            with patch.object(schedules, "SessionLocal", factory):
                plan = schedules.ScheduleIdentity.of(row)
                assert await schedules.claim_schedule_for_execution(plan, now=now) is expected
            async with factory() as db:
                assert await db.scalar(select(ModuleSchedule.status)) == (
                    "running" if expected else status
                )
        finally:
            await engine.dispose()

    asyncio.run(check())


@settings(max_examples=18, deadline=None)
@given(operations=st.lists(st.tuples(st.integers(1, 4), st.booleans()), max_size=12))
@pytest.mark.property
def test_database_enforces_one_execution_owner(operations) -> None:
    """ADR-INVARIANT: module-execution-group-owner"""

    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                for model in (Module, ModuleGroup, ModuleGroupMember):
                    await conn.run_sync(model.__table__.create)
            async with AsyncSession(engine, expire_on_commit=False) as db:
                db.add(Module(id=1, key="example", name="example"))
                for i in range(1, 5):
                    db.add(ModuleGroup(id=i, name=str(i), type="execution" if i <= 2 else "normal"))
                await db.commit()
                expected: set[int] = set()
                for group_id, add in [(1, True), (2, True), *operations]:
                    if add:
                        db.add(ModuleGroupMember(group_id=group_id, module_id=1))
                        if group_id in expected or (group_id <= 2 and expected & {1, 2}):
                            with pytest.raises(IntegrityError):
                                await db.flush()
                            await db.rollback()
                        else:
                            expected.add(group_id)
                    else:
                        await db.execute(
                            delete(ModuleGroupMember).where(ModuleGroupMember.group_id == group_id)
                        )
                        expected.discard(group_id)
                    await db.commit()
                    assert set(await db.scalars(select(ModuleGroupMember.group_id))) == expected
                    assert await module_groups.execution_group_for_module(db, 1) == next(
                        iter(expected & {1, 2}), None
                    )
        finally:
            await engine.dispose()

    asyncio.run(check())
