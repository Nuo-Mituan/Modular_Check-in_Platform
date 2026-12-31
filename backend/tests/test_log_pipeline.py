"""Exercise the log HTTP API and retention against a dedicated WAL database."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.config import settings
from app.models import Base, ExecutionLog, Module, RingLog
from app.routers import logs, system
from app.services import maintenance, push_outbox
from app.services.hub import ExecutionHub
from app.services.ring_log import RingLogStore
from app.timeutils import utcnow


@pytest.fixture
async def sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'logs.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "logs_dir", tmp_path / "logs")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory.begin() as db:
        db.add(Module(id=1, key="m", name="test"))
    store = RingLogStore()
    await asyncio.to_thread(store.initialize)
    for service in (logs, maintenance, push_outbox):
        monkeypatch.setattr(service, "SessionLocal", factory)
    for service in (logs, system, maintenance, push_outbox):
        monkeypatch.setattr(service, "ring_log", store)
    monkeypatch.setattr(logs, "hub", ExecutionHub())
    try:
        yield factory
    finally:
        await asyncio.to_thread(store.close)
        await engine.dispose()


@pytest.fixture
async def client(sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncClient]:
    async def get_db() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(logs.router, prefix="/api")
    app.include_router(system.settings_router, prefix="/api")
    app.dependency_overrides[logs.get_db] = get_db
    app.dependency_overrides[logs.get_current_user] = lambda: object()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def _log(log_id: int, trigger: str = "manual", status: str = "success") -> ExecutionLog:
    return ExecutionLog(
        id=log_id,
        module_id=1,
        module_key="m",
        module_name="test",
        trigger=trigger,
        status=status,
    )


def _payloads(text: str) -> list[dict]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


async def test_detail_and_stream_distinguish_failed_read_from_empty(
    sessions: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sessions.begin() as db:
        db.add_all([_log(1), _log(2)])
    store = logs.ring_log
    assert store.append_execution(module_key="m", log_id=1, text="first", block=False) == 1
    await store.flush_async()
    with monkeypatch.context() as fault:
        fault.setattr(store, "_connect", Mock(side_effect=sqlite3.OperationalError("read error")))
        assert (await client.get("/api/logs/99")).status_code == 404
        detail = await client.get("/api/logs/1")
        assert detail.status_code == 503
        assert detail.json() == {"detail": "执行日志暂时无法读取，请稍后重试"}
        interrupted = await client.get("/api/logs/1/stream")
        assert interrupted.status_code == 200 and interrupted.text == ""
    body = (await client.get("/api/logs/1")).json()
    assert (body["output"], body["last_seq"]) == ("first", 1)
    resumed = await client.get("/api/logs/1/stream")
    assert _payloads(resumed.text)[0] == {"seq": 1, "text": "first"}
    assert resumed.text.count("event: chunk") == resumed.text.count("event: done") == 1
    empty = (await client.get("/api/logs/2")).json()
    assert (empty["output"], empty["last_seq"]) == ("", 0)
    terminal = await client.get("/api/logs/2/stream")
    assert terminal.text.count("event: done") == 1 and "event: chunk" not in terminal.text
    assert _payloads(terminal.text)[0]["last_seq"] == 0


@pytest.mark.parametrize("failure", ["terminal", "overflow"])
async def test_read_error_resumes_only_after_last_delivered_chunk(
    sessions: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    async with sessions.begin() as db:
        db.add(_log(1))
    monkeypatch.setattr(settings, "sse_queue_max", 1)
    store = logs.ring_log
    logs.hub.begin(1)
    assert store.append_execution(module_key="m", log_id=1, text="first", block=False) == 1
    live = logs._event_stream(
        1,
        Request({"type": "http"}),
        logs._LogSnapshot("running", None, None, ""),
        0,
    )
    first = await anext(live)
    assert _payloads(first) == [{"seq": 1, "text": "first"}]
    assert store.append_execution(module_key="m", log_id=1, text="tail", block=False) == 2
    await store.flush_async()
    with monkeypatch.context() as fault:
        fault.setattr(store, "_connect", Mock(side_effect=sqlite3.OperationalError("read error")))
        if failure == "terminal":
            logs.hub.finish(1, "success", "ok", 15)
        else:
            logs.hub.publish(1, "first", 1)
            logs.hub.publish(1, "tail", 2)
        await asyncio.sleep(0)
        async with asyncio.timeout(2):
            assert [frame async for frame in live] == []
    assert logs.hub.active_streams() == 0
    resumed = await client.get("/api/logs/1/stream?last_seq=0", headers={"Last-Event-ID": "1"})
    combined = _payloads(first + resumed.text)
    assert combined[:-1] == [{"seq": 1, "text": "first"}, {"seq": 2, "text": "tail"}]
    assert combined[-1]["last_seq"] == 2 and resumed.text.count("event: done") == 1


async def test_trigger_filter(
    sessions: async_sessionmaker[AsyncSession],
    client: AsyncClient,
) -> None:
    triggers = ("test", "manual", "schedule", "retry")
    async with sessions.begin() as db:
        db.add_all(_log(i, trigger) for i, trigger in enumerate(triggers, 1))
    assert (await client.get("/api/logs")).json()["total"] == len(triggers)
    for i, trigger in enumerate(triggers, 1):
        result = await client.get("/api/logs", params={"trigger": trigger})
        assert result.status_code == 200
        page = result.json()
        assert page["total"] == page["pages"] == 1
        assert [(row["id"], row["trigger"]) for row in page["items"]] == [(i, trigger)]
    assert (await client.get("/api/logs?trigger=unknown")).status_code == 422


async def _seed_retention(sessions: async_sessionmaker[AsyncSession]) -> None:
    now = utcnow()
    old = now - timedelta(days=1, minutes=1)
    recent = now - timedelta(hours=23)
    expired, running, fresh = _log(1), _log(2, status="running"), _log(3)
    expired.started_at = running.started_at = old
    expired.finished_at = fresh.started_at = recent
    async with sessions.begin() as db:
        db.add_all([expired, running, fresh])
    store = logs.ring_log
    for log_id, when, body in (
        (1, old, "start"),
        (1, recent, "end"),
        (2, old, "running"),
        (3, recent, "fresh"),
        (90, old, "orphan"),
    ):
        assert (
            store.append_execution(
                module_key="m",
                log_id=log_id,
                text=body,
                created_at=when,
                block=False,
            )
            > 0
        )
    assert store.append_push("push", ref_id=1, block=False) > 0
    assert (
        store.append(
            scope_type="system", scope_key="system", text="old", created_at=old, block=False
        )
        > 0
    )
    await store.flush_async()


@pytest.mark.parametrize("entry", ["scheduled", "settings"])
async def test_retention_pairs_bodies_with_expired_executions(
    sessions: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    entry: str,
) -> None:
    await _seed_retention(sessions)
    if entry == "settings":
        result = await client.put("/api/settings/logs", json={"retention_days": 1})
        assert result.status_code == 200
        stats = result.json()
        assert stats["retention_days"] == stats["removed_history"] == 1
        assert stats["removed_ring"] == 4 and stats["total_rows"] == 3
    else:
        assert await maintenance.purge_old_logs(1) == (1, 0)
    async with sessions() as db:
        assert set(await db.scalars(select(ExecutionLog.id))) == {2, 3}
        assert set(await db.scalars(select(RingLog.text))) == {"running", "fresh", "push"}


@pytest.mark.parametrize("entry", ["scheduled", "settings"])
async def test_retention_rollback_preserves_early_and_late_output(
    sessions: async_sessionmaker[AsyncSession],
    entry: str,
) -> None:
    await _seed_retention(sessions)
    async with sessions.begin() as db:
        await db.execute(
            text(
                "CREATE TRIGGER reject_metadata_delete BEFORE DELETE ON execution_logs "
                "BEGIN SELECT RAISE(ABORT, 'metadata delete failed'); END"
            )
        )
    with pytest.raises(IntegrityError, match="metadata delete failed"):
        if entry == "settings":
            await maintenance.update_log_retention(1)
        else:
            await maintenance.purge_old_logs(1)
    async with sessions() as db:
        assert set(await db.scalars(select(ExecutionLog.id))) == {1, 2, 3}
    assert [row["text"] for row in await logs.ring_log.read_execution_async(1)] == ["start", "end"]
    assert [row["text"] for row in await logs.ring_log.read_execution_async(2)] == ["running"]


async def test_time_trim_keeps_all_bodies_linked_to_history(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_retention(sessions)
    assert await asyncio.to_thread(logs.ring_log.trim_retention, 1) == 2
    async with sessions() as db:
        assert set(await db.scalars(select(RingLog.text))) == {
            "start",
            "end",
            "running",
            "fresh",
            "push",
        }


async def test_retention_snapshot_precedes_flush_and_excludes_late_finish(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_retention(sessions)
    store = logs.ring_log
    flush = store.flush_async

    async def finish_during_flush() -> None:
        async with sessions.begin() as other:
            await other.execute(
                update(ExecutionLog)
                .where(ExecutionLog.id == 2)
                .values(
                    status="success",
                    finished_at=utcnow(),
                )
            )
        assert store.append_execution(module_key="m", log_id=1, text="queued", block=False)
        await flush()

    with monkeypatch.context() as patch:
        patch.setattr(store, "flush_async", finish_during_flush)
        async with asyncio.timeout(5):
            assert await maintenance.purge_old_logs(1) == (1, 0)
    assert await store.read_execution_async(1) == []
    assert [row["text"] for row in await store.read_execution_async(2)] == ["running"]
    assert await maintenance.purge_old_logs(1) == (1, 0)
    assert await store.read_execution_async(2) == []


@pytest.mark.parametrize("renew", [False, True])
async def test_live_stream_releases_auth_connection_before_first_event(sessions, renew, monkeypatch):
    from app.models import User, AuthSession
    from app.services import auth_sessions

    now = utcnow()
    sid = auth_sessions.new_session_id()
    prior = now - timedelta(hours=1) if renew else now
    monkeypatch.setattr(settings, "session_renew_interval_seconds", 300)
    async with sessions.begin() as db:
        db.add(User(id=1, username="test", password_hash="unused"))
        await db.flush()
        db.add(AuthSession(user_id=1, session_hash=auth_sessions.hash_session_id(sid),
                           expires_at=now + timedelta(hours=2), last_renewed_at=prior))
        db.add(_log(1, status="running"))
    logs.hub.begin(1)
    store = logs.ring_log
    store.append_execution(module_key="m", log_id=1, text="hello", block=False)
    await store.flush_async()

    async def database():
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(logs.router)
    app.dependency_overrides[logs.get_db] = database
    cookie = auth_sessions.encode_cookie(auth_sessions.new_payload(1, sid))
    pool = sessions.kw["bind"].pool
    baseline = pool.checkedout()
    started, resume = asyncio.Event(), asyncio.Event()
    headers = []

    async def send(msg):
        if msg["type"] == "http.response.start":
            assert msg["status"] == 200
            headers.extend(msg["headers"])
        elif msg.get("body") and not started.is_set():
            started.set()
            await resume.wait()

    async def receive():
        await asyncio.Event().wait()

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET", "path": "/logs/1/stream", "query_string": b"",
        "headers": [(b"cookie", f"{auth_sessions.COOKIE_NAME}={cookie}".encode())],
    }
    task = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert logs.hub.active_streams() == 1
        assert pool.checkedout() == baseline
        assert any(key == b"set-cookie" for key, _ in headers) is renew
    finally:
        logs.hub.finish(1, "success", "ok", 2)
        resume.set()
        await asyncio.wait_for(task, 3)
    assert pool.checkedout() == baseline and logs.hub.active_streams() == 0
    async with sessions() as db:
        assert ((await db.scalar(select(AuthSession))).last_renewed_at > prior) is renew


async def test_concurrent_capture_orders_live_stream_and_replay(sessions, monkeypatch):
    import threading
    from app.services import capture

    store, hub = logs.ring_log, logs.hub
    monkeypatch.setattr(capture, "ring_log", store)
    hub.begin(1)
    hub.bind_loop()
    output = capture.OutputCapture(hub, 1, max_chars=11, module_key="m")
    first, second, release = threading.Event(), threading.Event(), threading.Event()
    append = store.append_execution

    def delayed(**kwargs):
        assert kwargs["block"] is False
        seq = append(**kwargs)
        if kwargs["text"] == "first":
            first.set()
            assert release.wait(4)
        return seq

    def write_second():
        second.set()
        output.write("second!")

    monkeypatch.setattr(store, "append_execution", delayed)
    live = logs._event_stream(1, Request({"type": "http"}), logs._LogSnapshot("running", None, None, ""), 0)
    pending = asyncio.create_task(anext(live))
    async with asyncio.timeout(5):
        while hub.active_streams() == 0:
            await asyncio.sleep(0)
        task = asyncio.create_task(asyncio.to_thread(output.write, "first"))
        assert await asyncio.to_thread(first.wait, 3)
        other = asyncio.create_task(asyncio.to_thread(write_second))
        try:
            assert await asyncio.to_thread(second.wait, 3)
            await asyncio.wait([other], timeout=0.08)
        finally:
            release.set()
        await asyncio.gather(task, other)
        await store.flush_async()
        hub.finish(1, "success", "ok", 5)
        frames = [await pending] + [item async for item in live]
    chunks = _payloads("".join(frames))
    assert [item["text"] for item in chunks[:-1]] == ["first", "second", "\n[日志输出超过上限，后续内容已截断]\n"]
    assert sum("event: done" in item for item in frames) == 1
    saved = await asyncio.to_thread(store.read_execution, 1, 0)
    assert [r["seq"] for r in saved] == [item["seq"] for item in chunks[:-1]]
    assert output.last_seq == saved[-1]["seq"]
    assert "".join(row["text"] for row in saved) == output.getvalue()
    replay = logs._event_stream(1, Request({"type": "http"}), logs._LogSnapshot("success", "ok", 5, ""), saved[0]["seq"])
    assert _payloads("".join([item async for item in replay])) == chunks[1:]
