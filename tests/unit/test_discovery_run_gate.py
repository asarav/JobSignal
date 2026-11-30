"""A UI-triggered crawl must obey the same gate as a discovery pass."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.application.dto import DiscoveryRunParams
from app.worker.ipc.handlers.discovery import DiscoveryHandlers


class _SlowDiscovery:
    """Records how many crawls run at the same time."""

    def __init__(self, delay: float = 0.02) -> None:
        self.delay = delay
        self.running = 0
        self.max_running = 0

    async def run(self, params: DiscoveryRunParams) -> dict[str, Any]:
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            await asyncio.sleep(self.delay)
            return {"discovered": 0, "source_id": params.source_id}
        finally:
            self.running -= 1


@pytest.mark.asyncio
async def test_direct_crawls_share_the_crawl_gate() -> None:
    discovery = _SlowDiscovery()
    handlers = DiscoveryHandlers(
        discovery,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        crawl_gate=asyncio.Semaphore(1),
    )

    results = await asyncio.gather(
        *(handlers.run(DiscoveryRunParams(source_id=f"src_{index}")) for index in range(4))
    )

    assert discovery.max_running == 1
    assert [result["source_id"] for result in results] == [
        "src_0",
        "src_1",
        "src_2",
        "src_3",
    ]


@pytest.mark.asyncio
async def test_without_a_gate_a_direct_crawl_still_runs() -> None:
    discovery = _SlowDiscovery(delay=0.0)
    handlers = DiscoveryHandlers(discovery, None)  # type: ignore[arg-type]

    assert await handlers.run(DiscoveryRunParams(source_id="src_x")) == {
        "discovered": 0,
        "source_id": "src_x",
    }
