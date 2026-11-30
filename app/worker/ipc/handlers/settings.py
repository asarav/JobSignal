"""settings.get / settings.update handlers."""

from __future__ import annotations

from app.application.commands.settings import SettingsUseCase
from app.application.dto import EmptyParams, SettingsPatch


class SettingsHandlers:
    def __init__(self, settings: SettingsUseCase) -> None:
        self._settings = settings
        self._payload: tuple[object, dict] | None = None

    async def get(self, params: EmptyParams) -> dict:
        result = await self._settings.get()
        cached = self._payload
        if cached is not None and cached[0] is result:
            return cached[1]
        payload = result.model_dump()
        self._payload = (result, payload)
        return payload

    async def update(self, params: SettingsPatch) -> dict:
        return (await self._settings.update(params)).model_dump()
