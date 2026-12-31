"""Concurrency and rollback contracts for the module lifecycle."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models import AppSetting, ExecutionLog, Module, RingLog
from app.module_loader import ModuleConfig, ModuleParam
from app.services import chrome_sync, execution, maintenance
from app.services.hub import ExecutionHub
from app.services.lock_registry import KeyLockRegistry


@settings(max_examples=25, deadline=None)
@given(capacity=st.integers(16, 32), overflow=st.integers(1, 12), cancel=st.booleans())
@pytest.mark.property
def test_lock_identity(capacity: int, overflow: int, cancel: bool) -> None:
    """ADR-INVARIANT: module-operation-lock-identity"""

    async def check() -> None:
        registry = KeyLockRegistry[int](capacity)
        locks = []
        for key in range(capacity + overflow):
            lock = registry.get(key)
            await lock.acquire()
            locks.append(lock)
        try:
            for key, lock in enumerate(locks):
                assert registry.get(key) is lock
            waiter = asyncio.create_task(locks[0].acquire())
            await asyncio.sleep(0)
            if cancel:
                waiter.cancel()
            locks[0].release()
            # The first lock is temporarily unlocked while its waiter resumes.
            for key in range(100, 100 + 2 * capacity):
                registry.get(key)
            assert registry.get(0) is locks[0]
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await waiter
            else:
                await asyncio.wait_for(waiter, 1)
        finally:
            for lock in locks:
                if lock.locked():
                    lock.release()
        async with registry.get(0):
            assert registry.get(0).locked()

    asyncio.run(check())


@settings(max_examples=18, deadline=None)
@given(
    history=st.lists(st.tuples(st.integers(1, 2), st.booleans()), max_size=10),
    rollback=st.booleans(),
)
@pytest.mark.property
def test_history_delete(history: list[tuple[int, bool]], rollback: bool) -> None:
    """ADR-INVARIANT: execution-history-atomic-delete"""

    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(ExecutionLog.__table__.create)
                await conn.run_sync(RingLog.__table__.create)
            async with AsyncSession(engine, expire_on_commit=False) as db:
                expected = set()
                items = [*history, (1, False)]
                for i, (module_id, running) in enumerate(items, 1):
                    db.add(
                        ExecutionLog(
                            id=i,
                            module_id=module_id,
                            module_key=str(module_id),
                            module_name="test",
                            status="running" if running else "success",
                        )
                    )
                    db.add(
                        RingLog(
                            seq=i,
                            scope_type="module",
                            scope_key=str(module_id),
                            ref_type="execution",
                            ref_id=i,
                        )
                    )
                    if rollback or running or module_id != 1:
                        expected.add(i)
                await db.commit()
                await maintenance.delete_execution_history(db, module_id=1)
                if rollback:
                    await db.rollback()
                else:
                    await db.commit()
                assert set(await db.scalars(select(ExecutionLog.id))) == expected
                assert set(await db.scalars(select(RingLog.ref_id))) == expected
                new = ExecutionLog(module_id=1, module_key="1", module_name="test")
                db.add(new)
                await db.commit()
                assert new.id > len(items)
        finally:
            await engine.dispose()

    asyncio.run(check())


@given(
    changed=st.sets(
        st.sampled_from(
            [
                "missing_log",
                "missing_module",
                "log_owner",
                "log_key",
                "module_key",
                "module_id",
                "log_start",
                "last_run",
                "finished",
            ]
        )
    )
)
@pytest.mark.property
def test_only_current_attempt_can_finish(changed: set[str]) -> None:
    """ADR-INVARIANT: module-attempt-ownership"""
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    later = now + timedelta(microseconds=1)
    module = Module(
        id=2 if "module_id" in changed else 1,
        key="new" if "module_key" in changed else "original",
        last_run_at=later if "last_run" in changed else now,
    )
    log = ExecutionLog(
        module_id=2 if "log_owner" in changed else 1,
        module_key="new" if "log_key" in changed else "original",
        started_at=later if "log_start" in changed else now,
        status="success" if "finished" in changed else "running",
    )
    allowed = execution._matches_attempt(
        None if "missing_log" in changed else log,
        None if "missing_module" in changed else module,
        1,
        "original",
        now,
    )
    assert allowed is (not changed)


@settings(max_examples=20, deadline=None)
@given(
    enabled=st.booleans(),
    supported=st.booleans(),
    multi=st.booleans(),
    version=st.integers(1, 999),
    form_version=st.one_of(st.none(), st.integers(1, 999)),
    color=st.text(max_size=32),
)
@pytest.mark.property
def test_sync_owns_only_supported_version(
    enabled, supported, multi, version, form_version, color
) -> None:
    """ADR-INVARIANT: chrome-synced-parameter"""

    async def check() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(AppSetting.__table__.create)
            async with AsyncSession(engine, autoflush=False) as db:
                db.add(AppSetting(key=chrome_sync.GLOBAL_KEY, value=str(version)))
                db.add(AppSetting(key="chrome_sync:7", value="1" if enabled else "0"))
                await db.commit()
                chrome = ModuleParam(key="chrome_version", type="number", label="Chrome")
                config = ModuleConfig(
                    name="test", multi_account=multi, params=[chrome] if supported else []
                )
                params: dict[str, object] = {"color": color}
                if form_version is not None:
                    params["chrome_version"] = form_version
                expected = dict(params)
                if enabled and supported and not multi:
                    expected["chrome_version"] = version
                assert await chrome_sync.apply_synced_version(db, 7, config, params) == expected
        finally:
            await engine.dispose()

    asyncio.run(check())


@given(replacements=st.integers(1, 12), log_id=st.integers(1, 100000))
@pytest.mark.property
def test_cleanup_only_removes_its_own_stream(replacements: int, log_id: int) -> None:
    """ADR-INVARIANT: execution-stream-cleanup"""

    async def check() -> None:
        hub = ExecutionHub()
        hub.begin(log_id)
        old = []
        for _ in range(replacements):
            hub.finish(log_id, "success", None, 1)
            old.append(hub._states[log_id])
            hub.begin(log_id)
        subscription = hub.subscribe(log_id)
        for state in reversed(old):
            assert state.cleanup_handle is not None and state.cleanup_handle.cancelled()
            hub._cleanup(log_id, state)
        hub.publish(log_id, "current", 1)
        await asyncio.sleep(0)
        assert subscription.queue is not None
        assert subscription.queue.get_nowait() == ("chunk", {"text": "current", "seq": 1})
        assert subscription.queue.empty()
        hub.unsubscribe(log_id, subscription.queue)
        hub.finish(log_id, "success", None, 1)
        hub._cleanup(log_id, hub._states[log_id])
        assert log_id not in hub._states

    asyncio.run(check())


@settings(max_examples=10, deadline=None)
@given(committed=st.booleans(), directory=st.from_regex(r"[a-z][a-z0-9_-]{1,16}", fullmatch=True))
@pytest.mark.property
def test_deletion_recovery_is_idempotent(committed: bool, directory: str) -> None:
    """ADR-INVARIANT: module-deletion-recovery"""
    from tempfile import TemporaryDirectory
    from pathlib import Path
    from unittest.mock import patch
    from app.config import settings as config
    from app.services import module_deletion as deletion
    from app.models import Base

    async def check(root: Path) -> None:
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with AsyncSession(engine, expire_on_commit=False) as db:
                owner = Module(key="example", name="sample", directory_name=directory)
                db.add(owner)
                await db.commit()
                token = "c" * 32
                path = root / directory
                path.mkdir()
                (path / "main.py").write_text("original")
                stage = deletion._stage_path(owner, path, token)
                path.rename(stage)
                if committed:
                    await db.delete(owner)
                    db.add(AppSetting(key="module-delete:" + token, value=stage.name))
                    await db.commit()
                for _ in range(2):
                    await deletion.recover_module_deletions(db)
                    assert not stage.exists()
                    assert path.exists() is not committed
                    if not committed:
                        assert (path / "main.py").read_text() == "original"
        finally:
            await engine.dispose()

    with TemporaryDirectory() as folder, patch.object(config, "modules_dir", Path(folder)):
        asyncio.run(check(Path(folder)))
