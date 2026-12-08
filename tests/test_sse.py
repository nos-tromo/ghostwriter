"""The bridge from a blocking generator to the event loop: a stream whose client has gone.

Every name and value here is invented.
"""

import asyncio
import threading
from collections.abc import Callable, Iterator
from typing import cast

import pytest
from anyio import CapacityLimiter
from loguru import logger
from starlette.requests import Request

from ghostwriter import sse
from ghostwriter.sse import aiter_sync_gen


class _Gone:
    """A request whose client has gone."""

    async def is_disconnected(self) -> bool:
        return True


GONE = cast(Request, _Gone())


async def _until(condition: Callable[[], bool], timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "the condition never held"
        await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def quick_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check for a client gone every 50 ms, not every second."""
    monkeypatch.setattr(sse, "STREAM_DISCONNECT_POLL_INTERVAL_S", 0.05)


async def test_a_client_gone_leaves_the_running_generator_its_thread() -> None:
    """The stream ends at once, but the generator holds its limiter's thread until it ends itself."""
    limiter = CapacityLimiter(1)
    release = threading.Event()

    def frames() -> Iterator[str]:
        yield "start"
        release.wait(5)

    lines: list[str] = []
    sink = logger.add(lambda line: lines.append(line.record["message"]), level="INFO")
    stream = aiter_sync_gen(frames, GONE, limiter)
    assert await anext(stream) == "start"
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    logger.remove(sink)
    assert lines == ["A stream's client is gone; the stream ends"]
    try:
        await asyncio.sleep(0.1)
        assert limiter.borrowed_tokens == 1
    finally:
        release.set()
    await _until(lambda: limiter.borrowed_tokens == 0)


async def test_a_client_gone_before_the_generator_had_a_thread_never_runs_it() -> None:
    """With every thread taken, a stream whose client goes ends; once a thread is free, the generator never starts."""
    limiter = CapacityLimiter(1)
    borrower = object()
    await limiter.acquire_on_behalf_of(borrower)
    started: list[int] = []

    def frames() -> Iterator[str]:
        started.append(1)
        yield "start"

    stream = aiter_sync_gen(frames, GONE, limiter)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    limiter.release_on_behalf_of(borrower)
    await _until(lambda: limiter.borrowed_tokens == 0)
    await asyncio.sleep(0.1)
    assert started == []
