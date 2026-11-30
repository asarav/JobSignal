"""The web-index funnel must hand the loop back between rows.

A slice holds thousands of index rows and converting one is synchronous work,
so the whole slice used to run without a single ``await``: every IPC response
waited behind it (the 946 ms ``worker.loop_blocked`` in the live log).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from app.domain.models.context import CancellationToken, ExecutionContext
from app.domain.models.discovery import DiscoveredPosting, DiscoveryQuery
from app.plugins.discovery import funnel as funnel_module
from app.plugins.discovery.funnel import FunnelProvider
from tests.support.fakes import FakeClock, FakeHttpClient, FakeStructuredLogger

ROWS = 6_000


def _ctx() -> ExecutionContext:
    return ExecutionContext(
        task_id="funnel-yield",
        clock=FakeClock(),
        http=FakeHttpClient(),
        logger=FakeStructuredLogger(),
        cancel=CancellationToken(),
        deadline=None,
        config={},
    )


class _StubbedFunnel(FunnelProvider):
    """One slice of locally built rows instead of a Common Crawl fetch."""

    def __init__(self, rows: list[tuple[str, str, str, str]]) -> None:
        super().__init__()
        self.rows = rows

    async def _slice_rows(  # type: ignore[override]
        self, ctx: ExecutionContext, cursor: int, shared: dict[str, object]
    ) -> list[tuple[str, str, str, str]] | None:
        return self.rows


def _provider_with_rows(count: int = ROWS) -> _StubbedFunnel:
    host, _connector, _bucket = _StubbedFunnel([]).slice_for(0)
    greenhouse = funnel_module._POSTING_SHAPES.get(host) == "greenhouse"
    rows = []
    for index in range(count):
        tenant = f"tenant{index}"
        posting_id = f"job-{index}"
        path = f"/{tenant}/jobs/{posting_id}" if greenhouse else f"/{tenant}/{posting_id}"
        rows.append((tenant, f"https://{host}{path}", "20260101000000", "common_crawl"))
    return _StubbedFunnel(rows)


async def _consume(provider: FunnelProvider) -> list[DiscoveredPosting]:
    return [posting async for posting in provider.discover_postings(DiscoveryQuery(), _ctx())]


async def _loop_turns_during(start: Callable[[], Awaitable[object]]) -> int:
    """How often the event loop got control while ``start`` was running."""
    turns = 0

    async def ticker() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(ticker())
    try:
        await asyncio.sleep(0)  # let the ticker take its first turn
        await start()
    finally:
        task.cancel()
    return turns


@pytest.mark.asyncio
async def test_every_row_is_still_converted() -> None:
    provider = _provider_with_rows()

    postings = await _consume(provider)

    assert len(postings) == ROWS
    assert postings[0].source_posting_id == "job-0"
    assert postings[-1].source_posting_id == f"job-{ROWS - 1}"


@pytest.mark.asyncio
async def test_the_slice_yields_to_the_loop_every_batch() -> None:
    provider = _provider_with_rows()
    expected_batches = ROWS // funnel_module.SLICE_YIELD_ROWS

    turns = await _loop_turns_during(lambda: _consume(provider))

    # One turn per batch is the contract; allow slack for scheduling noise.
    assert turns >= expected_batches // 2, turns


@pytest.mark.asyncio
async def test_without_batches_the_loop_is_held_for_the_whole_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider_with_rows()
    monkeypatch.setattr(funnel_module, "SLICE_YIELD_ROWS", 10**9)

    turns = await _loop_turns_during(lambda: _consume(provider))

    # This is the defect the batching fixes, asserted as a lower bound on the
    # old behaviour: the loop got (almost) no turn while the slice converted.
    assert turns <= 5, turns
