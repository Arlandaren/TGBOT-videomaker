"""Single bot/Mini App process: prevent erasure racing with user requests."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from collections import Counter

_active: Counter[int] = Counter()
_exclusive: dict[int, asyncio.Event] = {}
_publications = 0


@contextmanager
def request(user_id: int):
    if user_id in _exclusive:
        yield False
        return
    _active[user_id] += 1
    try:
        yield True
    finally:
        _active[user_id] -= 1
        if not _active[user_id]:
            del _active[user_id]


@contextmanager
def deletion(user_id: int):
    if user_id in _exclusive or _active[user_id] or _publications:
        yield False
        return
    event = _exclusive[user_id] = asyncio.Event()
    try:
        yield True
    finally:
        del _exclusive[user_id]
        event.set()


async def wait_for_deletion(user_id: int):
    # A confirmed payment must never be lost because an erasure is in flight.
    while event := _exclusive.get(user_id):
        await event.wait()


@contextmanager
def publishing():
    global _publications
    if _exclusive:
        yield False
        return
    _publications += 1
    try:
        yield True
    finally:
        _publications -= 1
