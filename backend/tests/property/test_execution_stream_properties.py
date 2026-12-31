"""Delivery and lifetime invariants for retained execution logs."""

import asyncio
import json
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st
from starlette.requests import Request

from app.config import settings as config
from app.routers import logs
from app.services.hub import ExecutionHub
from app.services.ring_log import RingLogReadError


@settings(max_examples=30, deadline=None)
@given(length=st.integers(1, 12), cut=st.integers(1, 14), committed=st.booleans())
@pytest.mark.property
def test_stream_lifetime(length: int, cut: int, committed: bool) -> None:
    """ADR-INVARIANT: execution-stream-lifetime"""

    async def check() -> None:
        hub = ExecutionHub()
        hub.begin(1)
        other = hub.subscribe(1)
        rows = [{"seq": i, "text": str(i)} for i in range(1, length + 1)]
        with (
            patch.object(logs, "hub", hub),
            patch.object(logs.ring_log, "read_execution", return_value=rows),
        ):
            stream = logs._event_stream(
                1, Request({"type": "http"}), logs._LogSnapshot("running", None, None, ""), 0
            )
            first = await anext(stream)
            assert "event: chunk" in first and hub.active_streams() == 2
            for _ in range(1, min(cut, length)):
                await anext(stream)
            if cut > length:
                if committed:
                    hub.finish(1, "success", "ok", 1)
                else:
                    hub.close_all()
                async with asyncio.timeout(2):
                    tail = [frame async for frame in stream]
                assert len(tail) == int(committed)
                if committed:
                    assert "event: done" in tail[0] and "success" in tail[0]
            await stream.aclose()
            assert hub.active_streams() == int(cut <= length or committed)
            hub.unsubscribe(1, other.queue)
            assert hub.active_streams() == 0

    asyncio.run(check())


@settings(max_examples=35, deadline=None)
@given(
    seqs=st.lists(st.integers(1, 300), unique=True, min_size=1, max_size=18),
    cut=st.integers(0, 18), resume=st.integers(0, 150),
)
@pytest.mark.property
def test_read_failure_does_not_finalize_or_skip(seqs: list[int], cut: int, resume: int) -> None:
    """ADR-INVARIANT: execution-stream-read-failure"""

    async def check() -> None:
        rows = [{"seq": n, "text": str(n)} for n in sorted(seqs) if n > resume]
        before, after = rows[:cut], rows[cut:]
        request = Request({"type": "http"})
        finished = logs._LogSnapshot("success", None, 1, "")
        running = logs._LogSnapshot("running", None, None, "")
        hub = ExecutionHub()
        hub.begin(1)
        reads = ([before] if before else []) + [RingLogReadError("unavailable"), after]
        with (
            patch.object(logs, "hub", hub),
            patch.object(logs.ring_log, "read_execution", side_effect=reads) as read,
        ):
            stream = logs._event_stream(1, request, running if before else finished, resume)
            frames = [await anext(stream) for _ in before]
            if before:
                hub.finish(1, "success", None, 1)
            async with asyncio.timeout(2):
                assert [frame async for frame in stream] == []
            assert hub.active_streams() == 0
            cursor = json.loads(frames[-1].split("data: ")[1])["seq"] if frames else resume
            retry = logs._event_stream(1, request, finished, cursor)
            frames.extend([frame async for frame in retry])
            read.assert_called_with(1, cursor)
        assert [json.loads(f.split("data: ")[1]) for f in frames[:-1]] == rows
        assert "event: done" in frames[-1]
        assert json.loads(frames[-1].split("data: ")[1])["last_seq"] == max(resume, max(seqs))

    asyncio.run(check())


@settings(max_examples=50, deadline=None)
@given(
    capacity=st.integers(1, 8),
    gaps=st.lists(st.integers(1, 80), min_size=1, max_size=38),
    resume=st.integers(0, 150),
    replay=st.integers(0, 12),
)
@pytest.mark.property
def test_stream_replay(capacity: int, gaps: list[int], resume: int, replay: int) -> None:
    """ADR-INVARIANT: execution-stream-replay"""

    async def check() -> None:
        hub = ExecutionHub()
        hub.begin(1)
        rows: list[tuple[int, str]] = []
        seq = 0
        for gap in gaps:
            seq += gap
            rows.append((seq, str(seq)))
        visible = rows[:replay]

        def read(log_id: int, cursor: int) -> list[dict]:
            assert log_id == 1
            return [{"seq": n, "text": text} for n, text in visible if n > cursor]

        with (
            patch.object(config, "sse_queue_max", capacity),
            patch.object(logs.ring_log, "read_execution", read),
        ):
            subscription = hub.subscribe(1)
            assert subscription.queue is not None
            state = logs._ReplayState(resume)
            frames = [frame async for frame in logs._replay_ring(1, state)]
            visible = rows
            for n, text in rows:  # Live delivery can overlap the initial read.
                hub.publish(1, text, n)
            hub.finish(1, "success", None, 1)
            await asyncio.sleep(0)
            async with asyncio.timeout(2):
                live = logs._drain_live(1, Request({"type": "http"}), subscription.queue, state)
                frames.extend([frame async for frame in live])
            hub.unsubscribe(1, subscription.queue)
        payloads = [json.loads(frame.split("data: ")[1]) for frame in frames]
        assert [(p["seq"], p["text"]) for p in payloads[:-1]] == [
            (n, t) for n, t in rows if n > resume
        ]
        assert "event: done" in frames[-1] and payloads[-1]["last_seq"] == max(seq, resume)
        assert hub.active_streams() == 0

    asyncio.run(check())


@settings(max_examples=30, deadline=None)
@given(chunks=st.lists(st.text(alphabet="abc", min_size=1, max_size=20), min_size=1, max_size=14),
       cap=st.integers(0, 95), gap=st.integers(1, 5))
@pytest.mark.property
def test_capture_publishes_in_ring_order(chunks, cap, gap):
    """ADR-INVARIANT: execution-stream-replay"""
    from unittest.mock import Mock
    from app.services.capture import OutputCapture

    published = Mock()
    capture = OutputCapture(published, 1, max_chars=cap)
    with patch("app.services.capture.ring_log.append_execution",
               side_effect=range(gap, 1000, gap)) as append:
        for text in chunks:
            capture.write(text)
    parts = [c.kwargs["text"] for c in append.call_args_list]
    assert "".join(parts) == capture.getvalue()
    assert all(c.kwargs["block"] is False for c in append.call_args_list)
    assert [c.args for c in published.publish.call_args_list] == [
        (1, text, gap * i) for i, text in enumerate(parts, 1)
    ]
    assert capture.last_seq == gap * len(parts)
