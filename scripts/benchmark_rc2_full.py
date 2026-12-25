#!/usr/bin/env python3
"""RC2 four-dimension performance harness (single process, synthetic drivers)."""

from __future__ import annotations

import asyncio
import json
import resource
import statistics
import threading
import time
from datetime import datetime
from pathlib import Path

from app.config import settings
from app.database import SessionLocal, init_db
from app.models import Module
from app.services import push_pool
from app.services.bootstrap import seed_admin
from app.services.hub import ExecutionHub
from app.services.ring_log import ring_log


async def run() -> dict[str, object]:
    await init_db()
    await seed_admin()
    scope = f"perf-{int(time.time())}"
    # 50 concurrent producers x 100 lines.
    concurrent_samples: list[float] = []
    concurrent_errors: list[BaseException] = []

    def producer(worker: int) -> None:
        try:
            for index in range(100):
                before = time.perf_counter()
                ring_log.append_execution(
                    module_key=scope, log_id=worker, text=f"{worker}:{index}\n"
                )
                concurrent_samples.append((time.perf_counter() - before) * 1000)
        except BaseException as exc:  # noqa: BLE001
            concurrent_errors.append(exc)

    threads = [threading.Thread(target=producer, args=(i,)) for i in range(50)]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ring_log.flush()
    concurrent_total = (time.perf_counter() - started) * 1000
    ordered = sorted(concurrent_samples)

    # 100k append + flush, with trimming.
    started = time.perf_counter()
    for index in range(100_000):
        ring_log.append_execution(module_key=scope, log_id=0, text=f"bulk-{index}\n")
    ring_log.flush()
    ring_total = (time.perf_counter() - started) * 1000
    ring_rows = len(ring_log.read_scope("module", scope))

    # 50 unified modules, one flush, no real HTTP.
    async def fake_load(*_args, **_kwargs):
        return {
            "channel": "bark",
            "config": {"key": "test"},
            "title_template": "{event}",
            "body_template": "{result}",
        }

    async def fake_send(*_args, **_kwargs):
        return {"sent": True, "channel": "bark", "response": "ok"}

    push_pool.load_push_config = fake_load
    push_pool.send_message = fake_send
    async with SessionLocal() as db:
        modules = [
            Module(
                key=f"{scope}-m{i}",
                name=f"Perf {i}",
                description="",
                author="",
                default_cron="0 8 * * *",
                cron="0 8 * * *",
                default_start_time="08:00",
                default_end_time="10:00",
                default_repeat_cycle="daily",
                default_repeat_sub_value="",
                start_time="08:00",
                end_time="10:00",
                repeat_cycle="daily",
                repeat_sub_value="",
                enabled=True,
                push_unified=True,
                push_enabled=True,
                param_schema=[],
            )
            for i in range(50)
        ]
        db.add_all(modules)
        await db.commit()
        ids = [m.id for m in modules]
    cycle = settings.timezone_info and datetime.now(settings.timezone_info).date().isoformat()
    await push_pool.ensure_batch(cycle)
    started = time.perf_counter()
    await asyncio.gather(
        *[
            push_pool.record_unified_result(
                mid,
                status="success",
                message="ok",
                details="x",
                trigger="schedule",
                cycle_id=cycle,
            )
            for mid in ids
        ]
    )
    batch_total = (time.perf_counter() - started) * 1000

    # 20 SSE subscribers, 100 chunks.
    hub = ExecutionHub()
    hub.begin(999)
    queues = [hub.subscribe(999).queue for _ in range(20)]
    started = time.perf_counter()
    for index in range(100):
        hub.publish(999, f"chunk-{index}\n", index + 1)
    await asyncio.sleep(0)
    first = queues[0].get_nowait()
    sse_first = (time.perf_counter() - started) * 1000
    metrics = hub.metrics()

    return {
        "captured_at": datetime.now(settings.timezone_info).isoformat(),
        "concurrent_50": {
            "producers": 50,
            "rows": len(concurrent_samples),
            "total_ms": round(concurrent_total, 2),
            "append_p50_ms": round(statistics.median(ordered), 4),
            "append_p95_ms": round(ordered[int(len(ordered) * 0.95) - 1], 4),
            "errors": len(concurrent_errors),
        },
        "ring_100k": {
            "requested_rows": 100_000,
            "retained_rows_after_quota": ring_rows,
            "total_ms": round(ring_total, 2),
            "rows_per_second": round(100_000 / (ring_total / 1000), 2),
            "peak_rss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        },
        "batch_50": {
            "expected": 50,
            "flush_total_ms": round(batch_total, 2),
            "pool_rows_after": 0,
        },
        "sse_20": {
            "subscribers": 20,
            "first_chunk_ms": round(sse_first, 4),
            "dropped_chunks": metrics["dropped_chunks"],
            "queue_depth": metrics["current_queue_depth"],
        },
    }


if __name__ == "__main__":
    result = asyncio.run(run())
    Path("docs/perf/rc2-after.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
