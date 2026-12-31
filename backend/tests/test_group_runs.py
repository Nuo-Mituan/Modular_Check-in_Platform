"""Manual group execution returns immediately and is recoverable by run ID."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import get_db
from app.deps import get_current_user
from app.models import Base, ExecutionLog, Module, ModuleGroup, ModuleGroupMember, User
from app.routers import groups as routes
from app.services import execution, module_groups as groups


@pytest.fixture
async def api(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions.begin() as db:
        db.add(User(username="owner", password_hash="unused"))
        db.add_all([ModuleGroup(id=1, name="run", type="execution"),
                    ModuleGroup(id=2, name="other", type="execution"),
                    ModuleGroup(id=3, name="folder", type="normal")])
        for i in (1, 2, 3):
            db.add(Module(id=i, key=f"m{i}", name=f"member{i}", enabled=True))
            db.add(ModuleGroupMember(group_id=1, module_id=i, position=i))
    monkeypatch.setattr(groups, "SessionLocal", sessions)
    monkeypatch.setattr(groups, "_finished_runs", OrderedDict())
    monkeypatch.setattr(groups, "_active_runs", {})
    monkeypatch.setattr(execution, "_background_tasks", set())
    monkeypatch.setattr(routes.scheduler_service, "refresh_group", AsyncMock())
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: True

    async def request_session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = request_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, sessions, engine
    finally:
        await execution.shutdown_background_tasks()
        await engine.dispose()


async def test_start_resume_and_poll_while_members_run_without_request_session(api, monkeypatch):
    client, sessions, engine = api
    checked_out: set[int] = set()
    event.listen(engine.sync_engine, "checkout", lambda conn, *_: checked_out.add(id(conn)))
    event.listen(engine.sync_engine, "checkin", lambda conn, *_: checked_out.discard(id(conn)))
    waiting, release = asyncio.Event(), asyncio.Event()
    order = []

    async def member(module_id, **options):
        assert options == {"suppress_push": True, "trigger": "manual", "cycle_id": None}
        order.append(module_id)
        if module_id == 2:
            waiting.set()
            await release.wait()
        async with sessions.begin() as db:
            log = ExecutionLog(module_id=module_id, module_key=f"m{module_id}", module_name="n",
                               trigger="manual", status="success" if module_id == 1 else "failed")
            db.add(log)
        return execution.CommittedExecution(log.id, log.status)

    monkeypatch.setattr(execution, "run_scheduled_result", member)
    url = "/groups/1/run?background=true"
    first = await asyncio.wait_for(client.post(url), 2)
    assert first.status_code == 202
    run_id = first.json()["run_id"]
    await asyncio.wait_for(waiting.wait(), 2)
    assert not checked_out
    progress = (await client.get("/groups/1/run", params={"run_id": run_id})).json()
    assert progress == {"group_id": 1, "run_id": run_id, "status": "running",
                        "success": 1, "failed": 0, "total": 3}
    assert (await client.get("/groups/1")).json()["active_run"] == progress
    assert (await client.post(url)).json()["run_id"] == run_id
    assert (await client.post("/groups/1/run")).status_code == 409
    assert (await client.delete("/groups/1")).status_code == 409
    assert (await client.get("/groups/2/run", params={"run_id": run_id})).status_code == 404
    assert not checked_out and order == [1, 2]
    release.set()
    await asyncio.gather(*execution._background_tasks)
    result = (await client.get("/groups/1/run", params={"run_id": run_id})).json()
    assert result == {**progress, "status": "completed", "failed": 2}
    detail = (await client.get("/groups/1")).json()
    assert detail["active_run"] is None
    assert (detail["success_count"], detail["failed_count"]) == (1, 2)
    assert not groups.is_group_executing(1) and not groups._group_lock(1).locked()
    assert order == [1, 2]
    assert (await client.post("/groups/1/run")).json() == {"ok": True, "success": 1, "failed": 2}
    assert order == [1, 2, 1, 2]


async def test_invalid_targets_and_failed_worker_do_not_publish_success(api, monkeypatch):
    client, sessions, _ = api
    for group_id, status in [(3, 400), (999, 404)]:
        response = await client.post(f"/groups/{group_id}/run?background=true")
        assert response.status_code == status
    monkeypatch.setattr(execution, "run_scheduled_result", AsyncMock(side_effect=RuntimeError("internal")))
    start = await client.post("/groups/1/run?background=true")
    assert start.status_code == 202
    await asyncio.gather(*execution._background_tasks, return_exceptions=True)
    params = {"run_id": start.json()["run_id"]}
    result = await client.get("/groups/1/run", params=params)
    assert result.json()["status"] == "failed" and "internal" not in result.text
    assert not groups._group_lock(1).locked()
    assert (await client.get("/groups/1")).json()["last_run_at"] is None
    async with sessions.begin() as db:
        await db.delete(await db.get(ModuleGroup, 1))
    async with sessions.begin() as db:
        db.add(ModuleGroup(id=1, name="replacement", type="execution"))
    assert (await client.get("/groups/1/run", params=params)).status_code == 404


async def test_refresh_cancellation_preserves_committed_result(api, monkeypatch):
    client, _, _ = api
    refreshing = asyncio.Event()

    async def refresh(group_id):
        refreshing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(execution, "run_scheduled_result", AsyncMock(return_value=None))
    monkeypatch.setattr(routes.scheduler_service, "refresh_group", refresh)
    response = await client.post("/groups/1/run?background=true")
    await asyncio.wait_for(refreshing.wait(), 2)
    await execution.shutdown_background_tasks()
    status = await client.get("/groups/1/run", params={"run_id": response.json()["run_id"]})
    assert status.json()["status"] == "completed" and status.json()["failed"] == 3
    assert (await client.get("/groups/1")).json()["failed_count"] == 3
    assert not groups._group_lock(1).locked()


async def test_detail_read_overlapping_completion_is_not_stale(api, monkeypatch):
    client, _, _ = api
    release = asyncio.Event()
    entered = asyncio.Event()
    read = groups.get_group

    async def member(*args, **kwargs):
        entered.set()
        await release.wait()
        return None

    async def read_before_commit(db, group_id):
        group = await read(db, group_id)
        release.set()
        await asyncio.gather(*execution._background_tasks)
        return group

    monkeypatch.setattr(execution, "run_scheduled_result", member)
    start = await client.post("/groups/1/run?background=true")
    assert start.status_code == 202
    await asyncio.wait_for(entered.wait(), 2)
    monkeypatch.setattr(groups, "get_group", read_before_commit)
    page = (await client.get("/groups/1")).json()
    assert page["active_run"] is None and page["failed_count"] == 3


async def test_concurrent_posts_share_worker_and_finished_history_is_bounded(api, monkeypatch):
    client, _, _ = api
    monkeypatch.setattr(groups, "_FINISHED_RUN_LIMIT", 1)
    release = asyncio.Event()

    async def member(*args, **kwargs):
        await release.wait()
        return None

    run = AsyncMock(side_effect=member)
    monkeypatch.setattr(execution, "run_scheduled_result", run)
    url = "/groups/1/run?background=true"
    requests = await asyncio.gather(*(client.post(url) for _ in range(4)))
    assert all(response.status_code == 202 for response in requests)
    (first_id,) = {r.json()["run_id"] for r in requests}
    release.set()
    await asyncio.gather(*execution._background_tasks)
    run.assert_awaited_once()
    next_id = (await client.post(url)).json()["run_id"]
    await asyncio.gather(*execution._background_tasks)
    assert next_id != first_id
    assert (await client.get("/groups/1/run", params={"run_id": first_id})).status_code == 404
    assert (await client.get("/groups/1/run", params={"run_id": next_id})).status_code == 200
