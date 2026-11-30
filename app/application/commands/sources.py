"""Source management use cases (M1)."""

from __future__ import annotations

import asyncio

from app.application.container import Container
from app.application.dto import (
    SourceAddParams,
    SourceIdParams,
    SourceInfo,
    SourceListResult,
    SourceSetEnabledParams,
    SourceSetExtractionOrderParams,
    SourceSetScheduleParams,
)
from app.application.sources import SourceRegistry
from app.domain.models.source import SourceConfig

#: Rows the Sources screen receives.  Discovery can register the whole seed
#: catalogue, and rendering or transferring every row would make the app slow;
#: the rest stay active and are reported through ``total``/``truncated``.
SOURCE_LIST_LIMIT = 100
#: The Sources page is a snapshot, not a live feed.  Crawls activate rows in
#: the background; a short cache keeps the shell's poll independent of the
#: write activity while every user edit invalidates it immediately.
SOURCE_LIST_REFRESH_S = 2.0


class SourcesUseCase:
    def __init__(self, container: Container, registry: SourceRegistry) -> None:
        self._container = container
        self._registry = registry
        self._list_cache: tuple[float, SourceListResult] | None = None
        self._list_refresh_task: asyncio.Task[None] | None = None
        self._list_generation = 0

    async def list(self) -> SourceListResult:
        # Paged and ordered in SQL: the catalogue can hold tens of thousands
        # of boards, and rebuilding all of them to show 500 was a per-render
        # stall (the UI loads this screen on every visit).  A stale snapshot is
        # served while it refreshes, so the shell never waits for 500 rows of
        # decoding during a crawl.
        now = asyncio.get_running_loop().time()
        cached = self._list_cache
        if cached is not None:
            if now - cached[0] >= SOURCE_LIST_REFRESH_S and (
                self._list_refresh_task is None
                or self._list_refresh_task.done()
            ):
                self._list_refresh_task = asyncio.create_task(
                    self._refresh_list(self._list_generation)
                )
            return cached[1]
        generation = self._list_generation
        result = await self._load_list()
        if generation == self._list_generation:
            self._list_cache = (asyncio.get_running_loop().time(), result)
        return result

    async def _load_list(self) -> SourceListResult:
        sources, total = await self._registry.page(limit=SOURCE_LIST_LIMIT)
        return SourceListResult(
            sources=[_to_info(s) for s in sources],
            total=total,
            truncated=len(sources) < total,
        )

    async def _refresh_list(self, generation: int) -> None:
        try:
            result = await self._load_list()
        except Exception as exc:  # noqa: BLE001 - keep the last good snapshot
            self._container.logger.warning(
                "sources.list_refresh_failed", error=str(exc)
            )
            return
        if generation == self._list_generation:
            self._list_cache = (asyncio.get_running_loop().time(), result)

    def _invalidate_list(self) -> None:
        self._list_cache = None
        self._list_refresh_task = None
        self._list_generation += 1

    async def add(self, params: SourceAddParams) -> SourceInfo:
        source = await self._registry.add(
            params.url,
            connector_id=params.connector_id,
            company_id=params.company_id,
            interval_s=params.interval_s,
        )
        self._invalidate_list()
        return _to_info(source)

    async def set_enabled(self, params: SourceSetEnabledParams) -> None:
        await self._registry.set_enabled(params.source_id, params.enabled)
        self._invalidate_list()

    async def set_extraction_order(self, params: SourceSetExtractionOrderParams) -> None:
        await self._registry.set_extraction_order(params.source_id, params.order)
        self._invalidate_list()

    async def set_schedule(self, params: SourceSetScheduleParams) -> None:
        """Change how often the source is crawled (0 disables scheduling)."""
        await self._registry.set_schedule(params.source_id, params.interval_s)
        self._invalidate_list()

    async def delete(self, params: SourceIdParams) -> None:
        await self._registry.delete(params.source_id)
        self._invalidate_list()


def _to_info(source: SourceConfig) -> SourceInfo:
    """Map a stored source to the DTO the UI consumes."""
    raw_interval = source.schedule.get("interval_s", 0)
    interval = float(raw_interval) if isinstance(raw_interval, (int, float)) else 0.0
    raw_tier = source.schedule.get("tier")
    raw_reason = source.schedule.get("tier_reason")
    return SourceInfo(
        source_id=source.id,
        url=source.url,
        kind=source.kind,
        connector_id=source.connector_id,
        company_id=source.company_id,
        enabled=source.enabled,
        interval_s=interval,
        extraction_order=list(source.extraction_order),
        tier=raw_tier if isinstance(raw_tier, str) else None,
        tier_reason=raw_reason if isinstance(raw_reason, str) else None,
    )
