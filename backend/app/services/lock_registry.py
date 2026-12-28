"""One asyncio lock per live key, with bounded retention of idle locks."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Generic, Hashable, Literal, TypeVar
from weakref import WeakValueDictionary

K = TypeVar("K", bound=Hashable)


class _KeyLock(asyncio.Lock):
    """Pin a held lock even when the caller acquires it without saving a reference."""

    def __init__(self, held: set[asyncio.Lock]) -> None:
        super().__init__()
        self._held = held

    async def acquire(self) -> Literal[True]:
        await super().acquire()
        self._held.add(self)
        return True

    def release(self) -> None:
        super().release()
        self._held.discard(self)


class KeyLockRegistry(Generic[K]):
    def __init__(self, max_unlocked: int = 256) -> None:
        self._max_unlocked = max(16, int(max_unlocked))
        self._held: set[asyncio.Lock] = set()
        # A borrower or suspended acquire() keeps its lock alive, including
        # during the unlocked interval between release and waiter wake-up.
        self._live: WeakValueDictionary[K, asyncio.Lock] = WeakValueDictionary()
        self._recent: OrderedDict[K, asyncio.Lock] = OrderedDict()

    def get(self, key: K) -> asyncio.Lock:
        lock = self._live.get(key)
        if lock is None:
            lock = _KeyLock(self._held)
            self._live[key] = lock
        self._recent[key] = lock
        self._recent.move_to_end(key)
        # Only drop cache references. Held, waiting and borrowed locks remain
        # discoverable through _live even when they outnumber the cache slots.
        while self._recent and len(self._live) > self._max_unlocked:
            self._recent.popitem(last=False)
        return lock

    def size(self) -> int:
        return len(self._live)

    def values(self) -> tuple[asyncio.Lock, ...]:
        return tuple(self._live.values())
