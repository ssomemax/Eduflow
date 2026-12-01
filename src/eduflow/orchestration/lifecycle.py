"""Keep owned work alive through cancellation until its cleanup can complete."""

import asyncio
from collections.abc import Coroutine
from contextlib import suppress
from typing import Any


async def finish_on_cancel[T](work: Coroutine[Any, Any, T]) -> T:
    """Wait for owned work to settle before propagating caller cancellation."""
    task = asyncio.create_task(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((task,))
        if not task.cancelled():
            task.exception()
        raise
