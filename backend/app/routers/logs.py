"""Execution history API including SSE replay by ring-buffer ``seq``."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Send

from ..config import settings
from ..database import SessionLocal, get_db
from ..deps import get_current_user
from ..models import STATUS_FAILED, STATUS_RUNNING, STATUS_SUCCESS, ExecutionLog
from ..schemas import LogDetail, LogOut, LogPage, MessageResponse
from ..services.hub import StreamQueue, hub
from ..services.maintenance import delete_execution_history
from ..services.ring_log import RingLogReadError, ring_log

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/logs", tags=["执行日志"], dependencies=[Depends(get_current_user)]
)

LogStatus = Literal["running", "success", "failed"]
LogTrigger = Literal["manual", "schedule", "retry", "test"]

_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@dataclass(frozen=True)
class _LogSnapshot:
    """Execution-row fields needed by the stream, read before the response."""

    status: str
    message: str | None
    duration_ms: int | None
    legacy_output: str


@dataclass
class _ReplayState:
    """Replay cursor plus the row count of the latest ring read."""

    cursor: int
    rows: int = 0


def _sse(event: str, data: dict, event_id: int | None = None) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}event: {event}\ndata: {payload}\n\n"


def _done_frame(payload: dict, cursor: int) -> str:
    """Render the terminal frame with ``last_seq`` stamped from the cursor."""
    return _sse("done", {**payload, "last_seq": cursor}, cursor or None)


@router.get("", response_model=LogPage, summary="分页查询执行记录")
async def list_logs(
    module_id: int | None = Query(default=None),
    status: LogStatus | None = Query(default=None),
    trigger: LogTrigger | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
) -> LogPage:
    conditions = []
    if module_id is not None:
        conditions.append(ExecutionLog.module_id == module_id)
    if status is not None:
        conditions.append(ExecutionLog.status == status)
    if trigger is not None:
        conditions.append(ExecutionLog.trigger == trigger)

    total = int(
        await db.scalar(
            select(func.count()).select_from(ExecutionLog).where(*conditions)
        )
        or 0
    )
    rows = (
        (
            await db.execute(
                select(ExecutionLog)
                .where(*conditions)
                .order_by(ExecutionLog.started_at.desc(), ExecutionLog.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    pages = max(1, math.ceil(total / page_size)) if total else 0
    return LogPage(
        items=[LogOut.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )


@router.delete("", response_model=MessageResponse, summary="清空执行记录")
async def clear_logs(
    module_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    removed = await delete_execution_history(db, module_id)
    await db.commit()
    return MessageResponse(
        message=f"已清理 {removed} 条已完成记录，执行中的任务会保留"
    )


@router.get("/{log_id}", response_model=LogDetail, summary="执行详情")
async def get_log(log_id: int, db: AsyncSession = Depends(get_db)) -> LogDetail:
    log = await db.get(ExecutionLog, log_id)
    if log is None:
        raise HTTPException(status_code=404, detail="执行记录不存在")
    try:
        output, last_seq = await asyncio.to_thread(ring_log.read_execution_text, log_id)
    except RingLogReadError as exc:
        logger.warning("读取执行日志失败 log_id=%s", log_id, exc_info=True)
        raise HTTPException(status_code=503, detail="执行日志暂时无法读取，请稍后重试") from exc
    detail = LogDetail.model_validate(log)
    return detail.model_copy(update={"output": output, "last_seq": last_seq})


def _resume_cursor(request: Request, last_seq: int) -> int:
    """Honour the ``Last-Event-ID`` header used by EventSource reconnects."""
    header_seq = request.headers.get("last-event-id", "").strip()
    if header_seq.isdigit():
        last_seq = max(last_seq, int(header_seq))
    return last_seq


async def _load_snapshot(log_id: int) -> _LogSnapshot | None:
    """Read the execution fields without holding a session during streaming."""
    async with SessionLocal() as db:
        log = await db.get(ExecutionLog, log_id)
        if log is None:
            return None
        return _LogSnapshot(
            status=log.status,
            message=log.message,
            duration_ms=log.duration_ms,
            legacy_output="",
        )


async def _replay_ring(log_id: int, state: _ReplayState) -> AsyncIterator[str]:
    """Yield persisted ring chunks newer than ``state.cursor`` and advance it."""
    rows = await asyncio.to_thread(ring_log.read_execution, log_id, state.cursor)
    state.rows = len(rows)
    for row in rows:
        seq = int(row["seq"])
        if seq <= state.cursor:
            continue
        state.cursor = seq
        yield _sse("chunk", {"text": row["text"], "seq": seq}, seq)


def _live_chunk_frame(payload: object, state: _ReplayState) -> str | None:
    data = payload if isinstance(payload, dict) else {"text": str(payload)}
    seq = int(data.get("seq") or 0)
    if seq and seq <= state.cursor:
        return None
    if seq:
        state.cursor = seq
    return _sse(
        "chunk",
        {"text": str(data.get("text", "")), "seq": seq},
        seq or None,
    )


async def _drain_live(
    log_id: int,
    request: Request,
    queue: StreamQueue,
    state: _ReplayState,
) -> AsyncIterator[str]:
    """Relay queued live events until done, disconnect or cancellation."""
    while True:
        try:
            event, payload = await asyncio.wait_for(
                queue.get(), timeout=settings.sse_keepalive_seconds
            )
        except asyncio.TimeoutError:
            if await request.is_disconnected():
                break
            yield ": keep-alive\n\n"
            continue
        if event == "abort":
            # A reconnect will read the durable state. No result was confirmed.
            break
        if event == "chunk":
            if queue.replay_required:
                # Clear before awaiting so another eviction during replay survives.
                queue.replay_required = False
                async for frame in _replay_ring(log_id, state):
                    yield frame
            live_frame = _live_chunk_frame(payload, state)
            if live_frame is not None:
                yield live_frame
        elif event == "done":
            # The terminal event itself may have evicted the last chunk.
            async for frame in _replay_ring(log_id, state):
                yield frame
            done_payload = payload if isinstance(payload, dict) else {}
            yield _done_frame(done_payload, state.cursor)
            break


async def _completed_frames(
    snapshot: _LogSnapshot, state: _ReplayState
) -> AsyncIterator[str]:
    if not state.rows and snapshot.legacy_output and state.cursor == 0:
        yield _sse("chunk", {"text": snapshot.legacy_output, "seq": 0}, 0)
    yield _done_frame(
        {
            "status": snapshot.status,
            "message": snapshot.message,
            "duration_ms": snapshot.duration_ms,
        },
        state.cursor,
    )


async def _event_stream(
    log_id: int,
    request: Request,
    snapshot: _LogSnapshot,
    last_seq: int,
) -> AsyncGenerator[str, None]:
    """Replay retained output, then relay live events until the execution ends."""
    state = _ReplayState(cursor=max(0, int(last_seq)))
    # Subscribe *before* the ring query so events appended between the two
    # operations are queued, then de-duplicated by seq below.
    subscription = (
        hub.subscribe(log_id) if snapshot.status == STATUS_RUNNING else None
    )
    try:
        hub.record_stream_connection(log_id, reconnect=state.cursor > 0)
        if subscription is not None and subscription.queue is None:
            # Between the initial read and subscribe(), the run may have
            # finished, or its producer may not yet have registered with the hub.
            latest = await _load_snapshot(log_id)
            if latest is None:
                return
            snapshot = latest

        async for frame in _replay_ring(log_id, state):
            yield frame
        if subscription is not None and subscription.queue is not None:
            async for frame in _drain_live(log_id, request, subscription.queue, state):
                yield frame
        elif snapshot.status in (STATUS_SUCCESS, STATUS_FAILED):
            async for frame in _completed_frames(snapshot, state):
                yield frame
    except RingLogReadError:
        # The response has started. EOF without done lets the client resume
        # from the last chunk it received, including after a failed final read.
        logger.warning("执行日志补读失败 log_id=%s last_seq=%s", log_id, state.cursor, exc_info=True)
    finally:
        if subscription is not None and subscription.queue is not None:
            hub.unsubscribe(log_id, subscription.queue)
            logger.debug("SSE 日志流已断开 log_id=%s", log_id)


class _LogStreamResponse(StreamingResponse):
    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            # A cancelled ASGI send leaves the generator suspended at yield.
            if isinstance(self.body_iterator, AsyncGenerator):
                await self.body_iterator.aclose()


@router.get("/{log_id}/stream", summary="实时日志流（SSE，支持 last_seq 断点续读）")
async def _authenticated_stream(
    log_id: int,
    request: Request,
    response: Response,
    last_seq: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    # This is the router auth dependency's cached session. Renewal has already
    # committed, so release it before even the first short snapshot read.
    await db.close()
    stream = await stream_log(log_id, request, last_seq)
    # FastAPI does not merge dependency cookies into a custom Response.
    stream.raw_headers.extend((key, value) for key, value in response.raw_headers if key == b"set-cookie")
    return stream


async def stream_log(log_id: int, request: Request, last_seq: int = 0) -> StreamingResponse:
    resume = _resume_cursor(request, last_seq)
    snapshot = await _load_snapshot(log_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="执行记录不存在")
    return _LogStreamResponse(
        _event_stream(log_id, request, snapshot, resume),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
