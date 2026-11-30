"""resume.* handlers."""
from __future__ import annotations

import asyncio

from app.application.commands.resume import ResumeUseCase
from app.application.dto import (
    ResumeImportParams,
    ResumeOverridesParams,
    ResumeParseParams,
    ResumeProfileParams,
    ResumeSetActiveParams,
    ResumeSkillStatusParams,
)

PROFILE_CACHE_S = 5.0


class ResumeHandlers:
    def __init__(self, resume: ResumeUseCase) -> None:
        self._resume = resume
        self._profile_cache: dict[str, tuple[float, dict]] = {}

    def _clear_profile_cache(self) -> None:
        self._profile_cache.clear()

    async def import_resume(self, params: ResumeImportParams) -> dict:
        self._clear_profile_cache()
        return await self._resume.import_resume(params.file_path, params.label)

    async def list_versions(self, params: ResumeProfileParams) -> dict:
        rows = await self._resume.list_versions(params.profile_id)
        return {"versions": rows}

    async def get_profile(self, params: ResumeProfileParams) -> dict:
        now = asyncio.get_running_loop().time()
        cached = self._profile_cache.get(params.profile_id)
        if cached is not None and now - cached[0] < PROFILE_CACHE_S:
            return cached[1]
        p = await self._resume.get_profile(params.profile_id)
        payload = {"profile": p}
        self._profile_cache[params.profile_id] = (
            asyncio.get_running_loop().time(),
            payload,
        )
        return payload

    async def set_active(self, params: ResumeSetActiveParams) -> dict:
        await self._resume.set_active(params.profile_id, params.version_id)
        self._clear_profile_cache()
        return {"ok": True}

    async def update_overrides(self, params: ResumeOverridesParams) -> dict:
        await self._resume.update_overrides(params.profile_id, params.overrides)
        self._clear_profile_cache()
        return {"ok": True}

    async def parse(self, params: ResumeParseParams) -> dict:
        result = await self._resume.parse_version(params.resume_version_id)
        self._clear_profile_cache()
        return result

    async def set_skill_status(self, params: ResumeSkillStatusParams) -> dict:
        await self._resume.set_skill_status(
            params.profile_id, params.keyword_id, params.status
        )
        self._clear_profile_cache()
        return {"ok": True}
