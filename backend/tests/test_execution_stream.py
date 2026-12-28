"""Execution SSE replay, cancellation and per-subscriber recovery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.config import settings
from app.models import ExecutionLog
from app.routers import logs
from app.services.hub import ExecutionHub
from app.services.ring_log import RingLogStore


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> ExecutionHub:
    instance = ExecutionHub()
    instance.begin(1)
    monkeypatch.setattr(logs, "hub", instance)
    rows = [{"seq": 2, "text": "first"}, {"seq": 4, "text": "second"}]
    monkeypatch.setattr(logs.ring_log, "read_execution", Mock(return_value=rows))
    return instance


def stream(last_seq: int = 0) -> AsyncGenerator[str, None]:
    snapshot = logs._LogSnapshot("running", None, None, "")
    return logs._event_stream(1, Request({"type": "http"}), snapshot, last_seq)


def data(frame: str) -> dict:
    return json.loads(frame.split("data: ", 1)[1])


@pytest.mark.parametrize("exit_path", ["close", "cancel", "error", "abort", "done"])
async def test_replay_releases_only_its_own_subscription(
    hub: ExecutionHub,
    monkeypatch: pytest.MonkeyPatch,
    exit_path: str,
) -> None:
    hub.begin(2)
    other = hub.subscribe(2)
    before = hub.active_streams()
    unsubscribe = Mock(wraps=hub.unsubscribe)
    monkeypatch.setattr(hub, "unsubscribe", unsubscribe)
    frames = stream()
    if exit_path == "cancel":
        entered = asyncio.Event()

        async def blocked_replay(*args):
            entered.set()
            await asyncio.Event().wait()
            yield "unreachable"

        monkeypatch.setattr(logs, "_replay_ring", blocked_replay)
        read = asyncio.create_task(anext(frames))
        await asyncio.wait_for(entered.wait(), 2)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
    elif exit_path == "error":
        monkeypatch.setattr(
            logs.ring_log, "read_execution", Mock(side_effect=OSError("read failed"))
        )
        with pytest.raises(OSError, match="read failed"):
            await anext(frames)
    else:
        assert data(await anext(frames))["text"] == "first"
        assert hub.active_streams() == before + 1
        if exit_path == "done":
            hub.finish(1, "success", "ok", 7)
            assert [data(frame) async for frame in frames][-1]["status"] == "success"
        elif exit_path == "abort":
            hub.abort(1)
            assert [data(frame) async for frame in frames] == [{"text": "second", "seq": 4}]
    await frames.aclose()
    assert hub.active_streams() == before
    unsubscribe.assert_called_once()
    assert unsubscribe.call_args.args[0] == 1
    hub.unsubscribe(2, other.queue)


async def test_cancel_while_sending_first_replay_frame(
    hub: ExecutionHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = logs._LogSnapshot("running", None, None, "")
    monkeypatch.setattr(logs, "_load_snapshot", AsyncMock(return_value=snapshot))
    scope = {"type": "http", "headers": [], "asgi": {"spec_version": "2.4"}}
    response = await logs.stream_log(1, Request(scope), 0)
    sending = asyncio.Event()

    async def send(message: dict) -> None:
        if message["type"] == "http.response.body":
            sending.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(response(scope, AsyncMock(), send))
    await asyncio.wait_for(sending.wait(), 2)
    assert hub.active_streams() == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hub.active_streams() == 0


async def test_cancel_during_live_wait_propagates_after_unsubscribe(
    hub: ExecutionHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frames = stream()
    await anext(frames)
    queue = next(iter(hub._states[1].subscribers))
    waiting = asyncio.Event()
    get = queue.get

    async def wait_for_chunk() -> tuple[str, object]:
        waiting.set()
        return await get()

    monkeypatch.setattr(queue, "get", wait_for_chunk)
    await anext(frames)
    read = asyncio.create_task(anext(frames))
    await asyncio.wait_for(waiting.wait(), 2)
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read
    assert hub.active_streams() == 0


async def test_full_queue_replays_all_2001_retained_chunks_before_one_done(
    hub: ExecutionHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sse_queue_max", 2000)
    monkeypatch.setattr(settings, "ring_module_max_rows", 3000)
    path = tmp_path / "replay.db"
    await asyncio.to_thread(path.touch)
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{path}")
    store = RingLogStore()
    await asyncio.to_thread(store.initialize)
    monkeypatch.setattr(logs, "ring_log", store)
    hub.bind_loop()
    subscription = hub.subscribe(1)
    queue = subscription.queue
    assert queue is not None and queue.maxsize == 2000

    def produce() -> None:
        for index in range(2001):
            if index % 50 == 0:
                store.append_execution(module_key="other", log_id=2, text="other")
            text = f"片段 {index}\n"
            seq = store.append_execution(module_key="test", log_id=1, text=text)
            assert seq > 0
            hub.publish(1, text, seq)

    try:
        await asyncio.to_thread(produce)
        hub.finish(1, "success", "ok", 42)
        await asyncio.sleep(0)  # Deliver the scheduled done event before draining.
        assert hub.metrics()["dropped_chunks"] == 2
        expected = await store.read_execution_async(1)
        assert len(expected) == 2001
        async with asyncio.timeout(10):
            live = logs._drain_live(1, Request({"type": "http"}), queue, logs._ReplayState(0))
            frames = [frame async for frame in live]
        chunks = [data(frame) for frame in frames if "event: chunk" in frame]
        assert len(chunks) == len(expected)
        assert [item["seq"] for item in chunks] == [row["seq"] for row in expected]
        assert "".join(item["text"] for item in chunks) == "".join(row["text"] for row in expected)
        assert len(frames) == len(chunks) + 1 and "event: done" in frames[-1]
        assert data(frames[-1]) == {
            "status": "success",
            "message": "ok",
            "duration_ms": 42,
            "last_seq": expected[-1]["seq"],
        }
    finally:
        hub.unsubscribe(1, queue)
        await asyncio.to_thread(store.close)


async def test_only_overflowing_subscriber_replays_even_if_it_overflows_again(
    hub: ExecutionHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sse_queue_max", 2)
    rows = [{"seq": 4, "text": "start"}]
    read = Mock(side_effect=lambda log_id, cursor: [row for row in rows if row["seq"] > cursor])
    monkeypatch.setattr(logs.ring_log, "read_execution", read)
    slow, fast = stream(), stream()
    for frames in (slow, fast):
        assert data(await anext(frames))["seq"] == 4

    async def publish(*seqs: int) -> None:
        for seq in seqs:
            rows.append({"seq": seq, "text": str(seq)})
            hub.publish(1, str(seq), seq)
            assert data(await asyncio.wait_for(anext(fast), 2))["seq"] == seq

    await publish(9, 17, 24)
    assert read.call_count == 2  # Global seq gaps alone must not trigger reads.
    assert data(await asyncio.wait_for(anext(slow), 2))["seq"] == 9
    read.assert_called_with(1, 4)
    await publish(29, 45, 63)  # New drops while the first catch-up is yielding.
    assert read.call_count == 3
    async with asyncio.timeout(2):
        assert [data(await anext(slow))["seq"] for _ in range(5)] == [17, 24, 29, 45, 63]
    read.assert_called_with(1, 24)
    hub.finish(1, "success", "ok", 1)
    for frames in (slow, fast):
        assert [data(frame)["status"] async for frame in frames] == ["success"]
    assert hub.active_streams() == 0


async def test_delayed_cleanup_does_not_replace_queued_success(
    hub: ExecutionHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sse_queue_max", 1)
    frames = stream()
    await anext(frames)
    hub.finish(1, "success", "confirmed", 9)
    hub._cleanup(1, hub._states[1])
    await asyncio.sleep(0)
    result = [data(frame) async for frame in frames]
    assert result[-1] == {
        "status": "success",
        "message": "confirmed",
        "duration_ms": 9,
        "last_seq": 4,
    }


async def test_unconfirmed_shutdown_disconnects_without_done(hub: ExecutionHub) -> None:
    frames = stream()
    await anext(frames)
    hub.close_all()
    assert [data(frame) async for frame in frames] == [{"seq": 4, "text": "second"}]
    assert hub.active_streams() == 0


@pytest.mark.parametrize("status", ["running", "success", "failed", None])
async def test_missing_hub_only_rechecks_committed_state(
    hub: ExecutionHub,
    monkeypatch: pytest.MonkeyPatch,
    status: str | None,
) -> None:
    # The first snapshot saw running. At subscribe time the hub may not yet
    # exist, already have been removed, or the log may have been cleared.
    hub.abort(1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(logs, "SessionLocal", sessions)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(ExecutionLog.__table__.create)
        if status is not None:
            async with sessions.begin() as db:
                db.add(
                    ExecutionLog(
                        id=1,
                        module_id=7,
                        module_key="m",
                        module_name="m",
                        status=status,
                        message="original",
                        duration_ms=12,
                    )
                )
        result = [data(frame) async for frame in stream(last_seq=4)]
        if status in ("success", "failed"):
            assert result == [
                {"status": status, "message": "original", "duration_ms": 12, "last_seq": 4}
            ]
        else:
            assert result == []
        async with sessions() as db:
            row = await db.get(ExecutionLog, 1)
            if status is None:
                assert row is None
                with pytest.raises(HTTPException) as error:
                    await logs.stream_log(1, Request({"type": "http", "headers": []}), 0)
                assert error.value.status_code == 404 and error.value.detail == "执行记录不存在"
            else:
                assert row is not None and row.status == status and row.message == "original"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("terminal", ["done", "abort"])
async def test_late_dispatch_cannot_evict_terminal(
    hub: ExecutionHub,
    monkeypatch: pytest.MonkeyPatch,
    terminal: str,
) -> None:
    monkeypatch.setattr(settings, "sse_queue_max", 1)
    queue = hub.subscribe(1).queue
    assert queue is not None
    if terminal == "done":
        hub.finish(1, "success", "confirmed", 7)
    else:
        hub.abort(1)
    # Simulate a worker that took its snapshot of subscribers before finish().
    hub._dispatch(queue, ("chunk", {"text": "late", "seq": 10}))
    await asyncio.sleep(0)
    assert queue.get_nowait()[0] == terminal
    hub.unsubscribe(1, queue)
