"""In-memory pub/sub buffer used to stream execution output to browsers in real time."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field

from ..config import settings

logger = logging.getLogger(__name__)

_KEEP_FINISHED_SECONDS = 120


class StreamQueue(asyncio.Queue[tuple[str, object]]):
    """One subscriber's bounded queue, accessed on the hub's event loop."""

    def __init__(self) -> None:
        super().__init__(maxsize=settings.sse_queue_max)
        self.replay_required = False
        self._terminated = False

    def offer(self, item: tuple[str, object]) -> bool:
        """Keep the newest event and report an actual chunk eviction."""
        # A worker may have captured this queue before finish() or abort().
        if self._terminated:
            return False
        dropped = self.full()
        if dropped:
            self.get_nowait()
            self.replay_required = True
        self.put_nowait(item)
        self._terminated = item[0] in ("done", "abort")
        return dropped


@dataclass
class HubState:
    buffer: list[str] = field(default_factory=list)
    size: int = 0
    last_seq: int = 0
    last_event_at: float = 0.0
    subscribers: set[StreamQueue] = field(default_factory=set)
    finished: bool = False
    status: str | None = None
    message: str | None = None
    cleanup_handle: asyncio.TimerHandle | None = None


@dataclass
class Subscription:
    snapshot: str
    last_seq: int
    queue: StreamQueue | None
    finished: bool
    status: str | None = None
    message: str | None = None


class ExecutionHub:
    """Thread-safe bridge between module output (possibly in worker threads) and SSE streams."""

    def __init__(self, max_buffer_chars: int = 700_000) -> None:
        self._states: dict[int, HubState] = {}
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._max_buffer_chars = max_buffer_chars
        self._metrics: dict[str, object] = {
            "published_chunks": 0,
            "dropped_chunks": 0,
            "stream_connections": 0,
            "reconnects": 0,
            "max_queue_depth": 0,
            "last_reconnect_at": None,
            "last_reconnect_lag_seconds": None,
        }

    def bind_loop(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        if self._loop is None or self._loop.is_closed():
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                return self._loop
        return self._loop

    def begin(self, log_id: int) -> None:
        with self._lock:
            previous = self._states.get(log_id)
            if previous is not None and previous.cleanup_handle is not None:
                previous.cleanup_handle.cancel()
            self._states[log_id] = HubState()

    def publish(self, log_id: int, text: str, seq: int = 0) -> None:
        if not text:
            return
        with self._lock:
            state = self._states.get(log_id)
            if state is None or state.finished:
                return
            if seq > state.last_seq:
                state.last_seq = seq
            state.last_event_at = time.time()
            if state.size < self._max_buffer_chars:
                remaining = self._max_buffer_chars - state.size
                chunk = text[:remaining]
                state.buffer.append(chunk)
                state.size += len(chunk)
            queues = list(state.subscribers)
        self._metrics["published_chunks"] = int(  # type: ignore[call-overload]  # TODO(v1.0.3): fix typing
            self._metrics["published_chunks"]
        ) + 1
        for queue in queues:
            self._dispatch(queue, ("chunk", {"text": text, "seq": seq}))

    def finish(self, log_id: int, status: str, message: str | None, duration_ms: int | None) -> None:
        with self._lock:
            state = self._states.get(log_id)
            if state is None:
                return
            if state.finished:
                return
            state.finished = True
            state.status = status
            state.message = message
            queues = list(state.subscribers)
            loop = self.loop
            if loop is not None and loop.is_running():
                state.cleanup_handle = loop.call_later(
                    _KEEP_FINISHED_SECONDS, self._cleanup, log_id, state
                )
        payload = {
            "status": status,
            "message": message,
            "duration_ms": duration_ms,
        }
        for queue in queues:
            self._dispatch(queue, ("done", payload))

    def abort(self, log_id: int) -> None:
        """Disconnect subscribers without inventing a terminal business result."""
        with self._lock:
            state = self._states.get(log_id)
            if state is None or state.finished:
                return
            del self._states[log_id]
            queues = list(state.subscribers)
        for queue in queues:
            self._dispatch(queue, ("abort", None))

    def subscribe(self, log_id: int) -> Subscription:
        queue = StreamQueue()
        with self._lock:
            state = self._states.get(log_id)
            if state is None:
                return Subscription(
                    snapshot="", last_seq=0, queue=None, finished=True
                )
            snapshot = "".join(state.buffer)
            if state.finished:
                return Subscription(
                    snapshot=snapshot,
                    last_seq=state.last_seq,
                    queue=None,
                    finished=True,
                    status=state.status,
                    message=state.message,
                )
            state.subscribers.add(queue)
        return Subscription(
            snapshot=snapshot,
            last_seq=state.last_seq,
            queue=queue,
            finished=False,
        )

    def unsubscribe(self, log_id: int, queue: StreamQueue | None) -> None:
        if queue is None:
            return
        with self._lock:
            state = self._states.get(log_id)
            if state is not None:
                state.subscribers.discard(queue)

    def record_stream_connection(
        self, log_id: int | None = None, reconnect: bool = False
    ) -> None:
        with self._lock:
            self._metrics["stream_connections"] = int(  # type: ignore[call-overload]  # TODO(v1.0.3): fix typing
                self._metrics["stream_connections"]
            ) + 1
            if reconnect:
                self._metrics["reconnects"] = int(self._metrics["reconnects"]) + 1  # type: ignore[call-overload]  # TODO(v1.0.3): fix typing
                self._metrics["last_reconnect_at"] = time.time()
                state = self._states.get(log_id) if log_id is not None else None
                if state is not None and state.last_event_at:
                    self._metrics["last_reconnect_lag_seconds"] = round(
                        max(0.0, time.time() - state.last_event_at), 3
                    )

    def metrics(self) -> dict[str, object]:
        with self._lock:
            queue_depth = 0
            for state in self._states.values():
                queue_depth += sum(queue.qsize() for queue in state.subscribers)
            self._metrics["max_queue_depth"] = max(
                int(self._metrics["max_queue_depth"]), queue_depth  # type: ignore[call-overload]  # TODO(v1.0.3): fix typing
            )
            return {
                **self._metrics,
                "active_streams": sum(
                    len(state.subscribers) for state in self._states.values()
                ),
                "current_queue_depth": queue_depth,
                "active_executions": len(self._states),
            }

    def active_streams(self) -> int:
        with self._lock:
            return sum(len(state.subscribers) for state in self._states.values())

    def close_all(self) -> None:
        with self._lock:
            log_ids = list(self._states.keys())
        for log_id in log_ids:
            self.abort(log_id)

    def _cleanup(self, log_id: int, expected: HubState) -> None:
        with self._lock:
            if self._states.get(log_id) is not expected:
                return
            # finish() already queued the confirmed result, even for slow readers.
            del self._states[log_id]

    def _dispatch(self, queue: StreamQueue, item: tuple[str, object]) -> None:
        def put() -> None:
            if queue.offer(item):
                with self._lock:
                    self._metrics["dropped_chunks"] = int(  # type: ignore[call-overload]  # TODO(v1.0.3): fix typing
                        self._metrics["dropped_chunks"]
                    ) + 1

        loop = self.loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(put)
                return
            except RuntimeError:  # pragma: no cover - loop shutting down
                pass
        put()


hub = ExecutionHub()
