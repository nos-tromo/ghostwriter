"""Server-Sent Events: one frame per event, and the bridge from a blocking generator to the event loop.

:func:`aiter_sync_gen` is copied from docint's ``_aiter_sync_gen`` (``docint/core/api.py``),
with the same poll interval; it also takes the capacity limiter whose threads the generator
runs on, so a long stream holds none of the shared pool's, a ``feed`` through which another
thread may end the stream before the generator has a thread, and a keep-alive comment for a
stream that is quiet a while.
"""

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Any, Final

from anyio import CapacityLimiter, to_thread
from loguru import logger
from starlette.requests import Request

#: Seconds between two checks for a client gone while the generator yields nothing.
STREAM_DISCONNECT_POLL_INTERVAL_S: Final = 1.0
#: Seconds without a frame after which a keep-alive comment goes out, so an idle proxy keeps the stream.
KEEPALIVE_INTERVAL_S: Final = 15.0
#: An SSE comment: no frame, and every reader skips it.
KEEPALIVE: Final = ": keep-alive\n\n"

#: The generators' threads still running or waiting for one, some after their stream has ended.
_PUMPS: set[asyncio.Task[None]] = set()


def sse_frame(event: str, data: Mapping[str, Any]) -> str:
    """Write one SSE frame.

    Args:
        event: The event name.
        data: The frame's data.

    Returns:
        ``event: <event>``, then the data as compact JSON on one line, then a blank line.
    """
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def aiter_sync_gen(
    gen_factory: Callable[[], Iterator[Any]],
    request: Request | None = None,
    limiter: CapacityLimiter | None = None,
    feed: Callable[[Callable[[Any], None]], None] | None = None,
    keepalive: bool = False,
) -> AsyncIterator[Any]:
    """Drive a blocking sync generator on a worker thread, yielding its items.

    The generator is built and fully iterated inside ``to_thread.run_sync`` so
    neither construction nor any ``next()`` runs on the asyncio event loop —
    that keeps the loop free to serve concurrent requests. Items cross back to
    the loop via a thread-safe queue: ``None`` signals normal completion and an
    ``Exception`` instance is re-raised on the loop.

    Args:
        gen_factory (Callable[[], Iterator[Any]]): Zero-arg callable returning
            the blocking generator. A factory (not the generator itself) is
            used so construction also happens off the loop.
        request (Request | None): Optional request polled for client
            disconnect; when disconnected iteration stops. The worker thread
            cannot be force-killed, so it runs to completion, its remaining
            output discarded, and holds its limiter's thread until then: its
            awaiter is never cancelled, as a cancel would give the thread back
            while it still runs. A generator whose stream ended before it had a
            thread never starts.
        limiter (CapacityLimiter | None): The limiter whose threads the
            generator runs on; ``None`` for the shared default pool.
        feed (Callable[[Callable[[Any], None]], None] | None): Called once,
            before the generator is started, with the thread-safe function
            that queues an item from any thread; queuing ``None`` ends the
            iteration as the generator's own end does.
        keepalive (bool): Yield :data:`KEEPALIVE` after each
            :data:`KEEPALIVE_INTERVAL_S` without an item.

    Yields:
        Any: Each item produced by the generator, in order.
    """
    queue: asyncio.Queue[Any] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    gone = threading.Event()

    def _safe_put(item: Any) -> None:
        """Enqueue an item from the worker thread, tolerating a closed loop; once the stream has ended, drop it."""
        if gone.is_set():
            if isinstance(item, Exception):
                logger.warning("A stream's generator failed after its stream ended: {}", type(item).__name__)
            return
        try:
            loop.call_soon_threadsafe(queue.put_nowait, item)
        except Exception as exc:
            # The loop may be gone after a client disconnect/teardown; log
            # rather than letting the worker-thread exception vanish.
            logger.warning("Could not enqueue stream item (loop unavailable): {}", exc)

    def _pump() -> None:
        """Iterate the blocking generator, forwarding items then a sentinel; never start it for a stream ended."""
        if gone.is_set():
            return
        try:
            for item in gen_factory():
                _safe_put(item)
            _safe_put(None)
        except Exception as exc:  # surface to the loop, then stop
            _safe_put(exc)

    if feed is not None:
        feed(_safe_put)
    task = asyncio.create_task(to_thread.run_sync(_pump, limiter=limiter))
    # Held here until it ends: the loop keeps only a weak reference to a task, and this one outlives the stream.
    _PUMPS.add(task)
    task.add_done_callback(_PUMPS.discard)
    last = loop.time()
    try:
        while True:
            try:
                item = await asyncio.wait_for(
                    queue.get(),
                    timeout=STREAM_DISCONNECT_POLL_INTERVAL_S,
                )
            except TimeoutError:
                if request is not None and await request.is_disconnected():
                    logger.info("A stream's client is gone; the stream ends")
                    return
                if keepalive and loop.time() - last >= KEEPALIVE_INTERVAL_S:
                    last = loop.time()
                    yield KEEPALIVE
                continue
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            last = loop.time()
            yield item
    finally:
        gone.set()
