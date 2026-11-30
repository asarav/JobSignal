"""discovery.* handlers."""

from __future__ import annotations

import asyncio

from app.application.auto_discover import AutoDiscoverUseCase
from app.application.commands.discovery import DiscoveryUseCase
from app.application.dto import CrawlRunListParams, DiscoveryRunParams, EmptyParams


class DiscoveryHandlers:
    def __init__(
        self,
        discovery: DiscoveryUseCase,
        auto_discover: AutoDiscoverUseCase,
        *,
        crawl_gate: asyncio.Semaphore | None = None,
    ) -> None:
        self._discovery = discovery
        self._auto_discover = auto_discover
        # A UI-triggered crawl obeys the same shared gate as a discovery pass:
        # otherwise N single-board runs bypass ``crawl.global_concurrency`` and
        # turn the crawl budget into unbounded CPU work.
        self._crawl_gate = crawl_gate

    async def run(self, params: DiscoveryRunParams) -> dict:
        gate = self._crawl_gate
        if gate is None:
            return await self._discovery.run(params)
        async with gate:
            return await self._discovery.run(params)

    async def list_runs(self, params: CrawlRunListParams) -> dict:
        return (
            await self._discovery.list_runs(params.source_id, limit=params.limit)
        ).model_dump()

    async def auto_discover(self, params: EmptyParams) -> dict:
        return (await self._auto_discover.run()).model_dump()

    async def get_status(self, params: EmptyParams) -> dict:
        return await self._auto_discover.status()
