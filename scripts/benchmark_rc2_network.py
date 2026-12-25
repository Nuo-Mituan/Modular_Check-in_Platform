#!/usr/bin/env python3
"""RC2 network gate: 50 concurrent API requests and 20 SSE reconnect probes.

Requires an authenticated admin account and at least one execution log.
Writes a `network` object into docs/perf/rc2-after.json (or --output).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

DEFAULT_BASE = "http://127.0.0.1:5000/api"
ADMIN_USER = "admin"
ADMIN_PASS = "admin123"


async def _login(client: httpx.AsyncClient) -> str:
    response = await client.post(
        "/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASS}
    )
    response.raise_for_status()
    token = response.json().get("csrf_token")
    if not token:
        raise RuntimeError("登录响应缺少 csrf_token")
    return token


async def _choose_log(client: httpx.AsyncClient, csrf: str) -> int:
    modules = (await client.get("/modules")).json()
    if not modules:
        raise RuntimeError("没有模块，无法生成执行日志")
    module_id = modules[0]["id"]
    run = await client.post(
        f"/modules/{module_id}/run", headers={"X-CSRF-Token": csrf}
    )
    if run.status_code == 200:
        log_id = run.json()["log_id"]
    else:
        logs = (await client.get("/logs?page=1&page_size=1")).json()
        if not logs.get("items"):
            raise RuntimeError(f"触发执行失败：HTTP {run.status_code}")
        log_id = logs["items"][0]["id"]
    for _ in range(120):
        detail = (await client.get(f"/logs/{log_id}")).json()
        if detail.get("status") != "running":
            if detail.get("last_seq", 0) <= 0:
                raise RuntimeError("执行日志没有环形事件，无法做 SSE 重连测试")
            return int(log_id)
        await asyncio.sleep(0.25)
    raise RuntimeError("执行日志在 30 秒内未结束")


def _read_sse_block(block: str) -> tuple[str, dict[str, Any], str | None]:
    event = "message"
    event_id = None
    data: list[str] = []
    for line in block.splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if not data:
        return event, {}, event_id
    try:
        return event, json.loads("\n".join(data)), event_id
    except json.JSONDecodeError:
        return event, {}, event_id


async def _sse_chunks(
    client: httpx.AsyncClient, log_id: int, last_seq: int
) -> tuple[list[dict[str, Any]], float, float]:
    started = time.perf_counter()
    first_ms: float | None = None
    chunks: list[dict[str, Any]] = []
    headers = {"Last-Event-ID": str(last_seq)} if last_seq else {}
    async with client.stream(
        "GET", f"/logs/{log_id}/stream?last_seq={last_seq}", headers=headers
    ) as response:
        response.raise_for_status()
        buffer = ""
        async for text in response.aiter_text():
            buffer += text
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                event, data, _ = _read_sse_block(block)
                if event == "chunk":
                    if first_ms is None:
                        first_ms = (time.perf_counter() - started) * 1000
                    chunks.append(data)
                elif event == "done":
                    return chunks, first_ms or 0.0, (time.perf_counter() - started) * 1000
    return chunks, first_ms or 0.0, (time.perf_counter() - started) * 1000


async def _sse_probe(
    client: httpx.AsyncClient, log_id: int, total_seq: int, index: int
) -> dict[str, float]:
    # Start slightly before the end so a reconnect has missing events to replay.
    start_seq = max(0, total_seq - 4)
    first_chunks, _, _ = await _sse_chunks(client, log_id, start_seq)
    if not first_chunks:
        raise RuntimeError(f"SSE {index}: 首次连接没有 chunk")
    first_seq = int(first_chunks[0].get("seq") or 0)
    await asyncio.sleep(0.05)
    started = time.perf_counter()
    replay, first_ms, done_ms = await _sse_chunks(client, log_id, first_seq)
    return {
        "first_ms": round(first_ms, 3),
        "catchup_ms": round((time.perf_counter() - started) * 1000, 3),
        "replayed": float(len(replay)),
        "cursor": float(first_seq),
    }


async def _loop_monitor(stop: asyncio.Event) -> dict[str, float]:
    loop = asyncio.get_running_loop()
    loop.slow_callback_duration = 0.005
    interval = 0.01
    last = loop.time()
    blocks: list[float] = []
    while not stop.is_set():
        await asyncio.sleep(interval)
        now = loop.time()
        blocks.append(max(0.0, (now - last - interval) * 1000))
        last = now
    ordered = sorted(blocks)
    return {
        "max_block_ms": round(ordered[-1], 3) if ordered else 0.0,
        "p95_block_ms": round(ordered[int(len(ordered) * 0.95) - 1], 3),
    }


async def run(base_url: str, output: Path) -> None:
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=50)
    async with httpx.AsyncClient(
        base_url=base_url, timeout=30.0, limits=limits
    ) as client:
        csrf = await _login(client)
        log_id = await _choose_log(client, csrf)
        detail = (await client.get(f"/logs/{log_id}")).json()
        total_seq = int(detail.get("last_seq") or 0)

        stop = asyncio.Event()
        monitor = asyncio.create_task(_loop_monitor(stop))
        started = time.perf_counter()
        responses = await asyncio.gather(
            *[client.get("/modules") for _ in range(50)]
        )
        api_total = (time.perf_counter() - started) * 1000
        stop.set()
        loop_metrics = await monitor

    for response in responses:
        response.raise_for_status()
    latencies = sorted(response.elapsed.total_seconds() * 1000 for response in responses)
    api = {
        "requests": 50,
        "total_ms": round(api_total, 2),
        "p50_ms": round(statistics.median(latencies), 2),
        "p95_ms": round(latencies[int(len(latencies) * 0.95) - 1], 2),
        "errors": 0,
        **loop_metrics,
    }

    async with httpx.AsyncClient(
        base_url=base_url, timeout=30.0, limits=limits
    ) as client:
        await _login(client)
        probes = await asyncio.gather(
            *[_sse_probe(client, log_id, total_seq, i) for i in range(20)]
        )
        metrics = (await client.get("/system/metrics")).json()
    catchups = sorted(probe["catchup_ms"] for probe in probes)
    sse = {
        "connections": 20,
        "first_packet_p95_ms": round(
            sorted(p["first_ms"] for p in probes)[
                int(len(probes) * 0.95) - 1
            ],
            2,
        ),
        "catchup_p95_ms": round(catchups[int(len(catchups) * 0.95) - 1], 2),
        "max_replayed": int(max(p["replayed"] for p in probes)),
        "dropped_chunks": int(metrics.get("sse", {}).get("dropped_chunks", 0)),
    }

    data: dict[str, Any] = {}
    if output.is_file():
        try:
            data = json.loads(output.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
    data["network"] = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "api": api,
        "sse_reconnect": sse,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(data["network"], ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument(
        "--output", type=Path, default=Path("docs/perf/rc2-after.json")
    )
    parser.add_argument("--user", default=None)
    parser.add_argument("--password", default=None)
    args = parser.parse_args()
    global ADMIN_USER, ADMIN_PASS
    if args.user:
        ADMIN_USER = args.user
    if args.password:
        ADMIN_PASS = args.password
    asyncio.run(run(args.base_url.rstrip("/"), args.output))


if __name__ == "__main__":
    main()
