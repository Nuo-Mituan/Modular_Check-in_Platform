#!/usr/bin/env python3
"""Small reproducible ring-log baseline used by RC2 performance gates."""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime
from pathlib import Path

from app.config import settings
from app.database import SessionLocal, init_db
from app.services.ring_log import ring_log


async def run(rows: int, out: Path) -> None:
    await init_db()
    scope = f"bench-{int(time.time())}"
    samples: list[float] = []
    started = time.perf_counter()
    for index in range(rows):
        before = time.perf_counter()
        ring_log.append_execution(
            module_key=scope,
            log_id=1,
            text=f"benchmark-row-{index} " + ("x" * 80) + "\n",
        )
        samples.append((time.perf_counter() - before) * 1000)
    ring_log.flush()
    total = (time.perf_counter() - started) * 1000
    ordered = sorted(samples)
    payload = {
        "captured_at": datetime.now(settings.timezone_info).isoformat(),
        "rows": rows,
        "total_ms": round(total, 2),
        "append_p50_ms": round(statistics.median(ordered), 3),
        "append_p95_ms": round(ordered[int(len(ordered) * 0.95) - 1], 3),
        "append_max_ms": round(ordered[-1], 3),
        "db_bytes": (settings.data_dir / "checkin.db").stat().st_size,
        "python": "3.11",
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--out", type=Path, default=Path("docs/perf/rc2-before.json"))
    args = parser.parse_args()
    asyncio.run(run(args.rows, args.out))


if __name__ == "__main__":
    main()
