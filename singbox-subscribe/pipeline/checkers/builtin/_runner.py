"""Взаимное исключение для запусков с общими именами временных файлов."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

_lock: asyncio.Lock | None = None


def get_lock() -> asyncio.Lock:
    """Общий замок запуска sing-box (ленивый: создаётся внутри event loop)."""
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


async def run_exclusive(func: Callable[..., Any], /, *args, **kwargs) -> Any:
    """Удерживает блокировку до завершения потока, даже если ожидание отменено."""
    loop = asyncio.get_running_loop()
    from functools import partial

    target = partial(func, **kwargs) if kwargs else func
    lock = get_lock()
    await lock.acquire()
    try:
        future = loop.run_in_executor(None, target, *args)
    except BaseException:
        lock.release()
        raise
    future.add_done_callback(lambda _: lock.release())
    # Без shield отмена ожидания завершила бы Future раньше самого потока.
    return await asyncio.shield(future)
