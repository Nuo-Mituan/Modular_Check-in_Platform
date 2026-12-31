"""Cancellation boundaries shared by transactions and worker operations."""

import asyncio
from collections.abc import Coroutine
from typing import Any


async def finish_before_cancel[T](operation: Coroutine[Any, Any, T]) -> T:
    """Never race rollback or file cleanup against an in-flight worker or COMMIT."""
    task = asyncio.create_task(operation)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            # Read the result below so a concurrent cancellation is not lost.
            break
    if cancelled is not None:
        raise cancelled from (None if task.cancelled() else task.exception())
    return task.result()
