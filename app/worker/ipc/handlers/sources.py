"""sources.* handlers."""

from __future__ import annotations

from app.application.commands.sources import SourcesUseCase
from app.application.cpu import ESSENTIAL_EXECUTOR, run_cpu
from app.application.dto import (
    EmptyParams,
    SourceAddParams,
    SourceIdParams,
    SourceSetEnabledParams,
    SourceSetExtractionOrderParams,
    SourceSetScheduleParams,
)


class SourcesHandlers:
    def __init__(self, sources: SourcesUseCase) -> None:
        self._sources = sources
        self._list_payload: tuple[object, dict] | None = None

    async def list(self, params: EmptyParams) -> dict:
        result = await self._sources.list()
        # The use case returns the same cached result object until a source
        # edit invalidates it, so serialize that object once.
        cached = self._list_payload
        if cached is not None and cached[0] is result:
            return cached[1]
        # Nested pydantic rows are cheap in SQL but not in serialization; keep
        # that CPU work off the IPC loop like the page decode itself.
        payload = await run_cpu(ESSENTIAL_EXECUTOR, result.model_dump)
        self._list_payload = (result, payload)
        return payload

    async def add(self, params: SourceAddParams) -> dict:
        return (await self._sources.add(params)).model_dump()

    async def set_enabled(self, params: SourceSetEnabledParams) -> dict:
        await self._sources.set_enabled(params)
        return {"ok": True}

    async def set_extraction_order(self, params: SourceSetExtractionOrderParams) -> dict:
        await self._sources.set_extraction_order(params)
        return {"ok": True}

    async def set_schedule(self, params: SourceSetScheduleParams) -> dict:
        await self._sources.set_schedule(params)
        return {"ok": True}

    async def delete(self, params: SourceIdParams) -> dict:
        await self._sources.delete(params)
        return {"ok": True}
