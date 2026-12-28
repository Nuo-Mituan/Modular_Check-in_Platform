"""Catalog queries must agree on module identity, schedules and group ordering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import ceil

import pytest
from fastapi import HTTPException
from freezegun import freeze_time
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models import (
    Base, Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule, ModuleSchedule, User,
)
from app.routers import groups, modules
from app.scheduling import period_start_for


@pytest.fixture
async def catalog(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'catalog.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions.begin() as db:
        db.add(User(username="owner", password_hash="unused"))
    monkeypatch.setattr(settings, "modules_dir", tmp_path)
    queries: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def count(conn, cursor, statement, params, context, multiple):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement)

    try:
        with freeze_time("2026-03-01 00:01:00+08:00", real_asyncio=True):
            yield sessions, queries
    finally:
        await engine.dispose()


async def test_shared_module_fields_order_and_ownership(catalog):
    sessions, queries = catalog
    now = datetime.now(timezone.utc)
    today = now.astimezone(settings.timezone_info).date()
    cycles = [("daily", ""), ("weekly", "2"), ("monthly_15", ""),
              ("monthly", "28"), ("yearly", "2-29")]
    async with sessions.begin() as db:
        db.add_all([
            ModuleGroup(id=1, name="folder", icon_module_id=4),
            ModuleGroup(id=2, name="serial", type="execution", last_success_count=1),
            ModuleGroup(id=3, name="empty"),
        ])
        for i, (cycle, sub) in enumerate(cycles, 1):
            period = period_start_for(cycle, today, sub)
            db.add(Module(id=i, key=f"m{i}", name=f"M{i}", directory_name=f"m{i}", icon="i.png",
                          icon_source="local", repeat_cycle=cycle, repeat_sub_value=sub,
                          load_error="invalid" if i in (2, 3) else None,
                          last_status="success" if i < 3 else "failed"))
            db.add(ModuleGroupMember(id=i, group_id=1, module_id=i, position=5 - i))
            db.add(ModuleSchedule(module_id=i, period_start=period, scheduled_at=now,
                                  status={2: "fallback", 3: "executed"}.get(i, "pending"),
                                  source="manual", note=f"p{i}"))
            db.add(ModuleSchedule(module_id=i, period_start=period + timedelta(days=1),
                                  scheduled_at=now + timedelta(days=1), status="pending", note="wrong"))
        db.add(ModuleGroupMember(group_id=2, module_id=4, position=0))
        for days, status in [(0, "executed"), (2, "pending"), (1, "pending")]:
            db.add(ModuleGroupSchedule(group_id=2, period_start=today + timedelta(days=days),
                                       scheduled_at=now + timedelta(days=days), status=status))
    async with sessions() as db:
        listed = {item.id: item for item in await modules.list_modules(db)}
        summaries = {item.id: item for item in await groups.list_groups(db)}
        queries.clear()
        folder = await groups.get_group(1, db)
        detail_queries = list(queries)
        serial = await groups.get_group(2, db)
        empty = await groups.get_group(3, db)
        single = await modules.get_module(4, db)
        for endpoint in (modules.get_module, groups.get_group):
            with pytest.raises(HTTPException) as exc:
                await endpoint(9999, db)
            assert exc.value.status_code == 404
    assert empty.modules == [] and empty.module_count == 0
    assert folder.module_ids == [5, 4, 3, 2, 1]
    assert (folder.success_count, folder.failed_count) == (2, 3)
    assert folder.icon_module.id == 4 and folder.icon_module.icon == "i.png"
    assert serial.next_scheduled_at == now + timedelta(days=1)
    assert serial.module_ids == [4] and serial.success_count == 1
    for group in (folder, serial, empty):
        assert group.model_dump(exclude={"modules", "active_run"}) == summaries[group.id].model_dump()
        assert group.modules == [listed[i] for i in group.module_ids]
    assert single.model_dump(include=set(listed[4].model_dump())) == listed[4].model_dump()
    assert listed[4].execution_group_id == 2 and listed[4].execution_group_name == "serial"
    assert listed[2].current_schedule_at is None and listed[2].schedule_status == "none"
    assert listed[3].schedule_status == "executed"
    for i in (1, 3, 4, 5):
        assert listed[i].schedule_note == f"p{i}"
    assert sum("FROM module_group_members" in sql and "JOIN" not in sql for sql in detail_queries) == 1
    assert sum("FROM modules " in sql for sql in detail_queries) == 1


@pytest.mark.parametrize("size", [25, 125, 502])
async def test_catalog_selects_scale_only_by_batch(catalog, size):
    sessions, queries = catalog
    now = datetime.now(timezone.utc)
    day = now.astimezone(settings.timezone_info).date()
    async with sessions.begin() as db:
        for i in range(1, size + 1):
            created = now + timedelta(seconds=i)
            db.add(Module(id=i, key=f"m{i}", name=f"M{i}", enabled=i % 2 == 0, created_at=created))
            db.add(ModuleSchedule(module_id=i, period_start=day, scheduled_at=created, note=str(i)))
            if i == size:
                continue
            db.add(ModuleGroup(id=i, name=f"G{i}", created_at=created, icon_module_id=i))
            db.add(ModuleGroupMember(group_id=i, module_id=i, position=0))
            db.add(ModuleGroupSchedule(group_id=i, period_start=day, scheduled_at=created))
    queries.clear()
    async with sessions() as db:
        listed = await modules.list_modules(db)
    module_queries = len(queries)
    queries.clear()
    async with sessions() as db:
        summaries = await groups.list_groups(db)
    group_queries = len(queries)
    print(f"modules={size} SELECT={module_queries}, groups={size - 1} SELECT={group_queries}")
    assert [row.id for row in listed] == sorted(range(1, size + 1), key=lambda i: (i % 2, i))
    assert [row.id for row in summaries] == list(range(1, size))
    assert all(row.schedule_note == str(row.id) for row in listed)
    for row in summaries:
        assert row.module_ids == [row.id] and row.icon_module.id == row.id
        assert row.next_scheduled_at == now + timedelta(seconds=row.id)
    assert module_queries <= 3 + ceil(size / 400)
    assert group_queries <= 1 + ceil((size - 1) / 500) + 2 * ceil((size - 1) / 400)
