"""IPC dispatcher: method -> handler, param validation, error mapping."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ValidationError

from app.domain.models.common import PortError
from app.worker.ipc.envelope import PROTOCOL_VERSION, error_envelope, ok_envelope

#: Methods that only read.  Several mounted screens ask for the same ranked
#: window / saved list / status at once; sharing one in-flight call keeps the
#: bounded interactive lane from filling with identical work.
_DEDUPE_METHODS = frozenset(
    {
        "system.hello",
        "system.health",
        "system.get_backup_history",
        "tasks.list",
        "settings.get",
        "plugins.list",
        "plugins.get_capabilities",
        "sources.list",
        "crawl_runs.list",
        "discovery.get_status",
        "jobs.list",
        "jobs.search",
        "jobs.list_seen",
        "jobs.list_saved",
        "jobs.ranked",
        "jobs.get_detail",
        "jobs.list_duplicates",
        "applications.list",
        "applications.get_analytics",
        "applications.get_company_history",
        "applications.get_suppressions",
        "applications.get_suppression_policy",
        "companies.list",
        "companies.get_detail",
        "companies.get_trend",
        "companies.get_merge_history",
        "search_profiles.list",
        "resume.list_versions",
        "resume.get_profile",
        "matching.get_results",
        "matching.get_weight_proposals",
        "matching.get_weight_history",
        "keywords.prevalence",
        "keywords.coverage",
        "keywords.trends",
        "posting_intelligence.get_signals",
        "posting_intelligence.get_risk_history",
        "posting_intelligence.get_company_assessment",
        "posting_intelligence.get_calibration",
    }
)

#: Live-refresh screens ask for the same heavy reads every few seconds.  A
#: short read cache lets identical snapshots reuse the last result instead of
#: queueing another ranked window behind the crawler.  Mutations clear it.
_READ_CACHE_TTL_S = 5.0

#: The ranked window and application lists are expensive list builds, not
#: live progress.  They may be a little staler; the status strip still updates
#: every couple of seconds.
_HEAVY_READS = frozenset(
    {
        "jobs.ranked",
        "jobs.list_saved",
        "applications.list",
        "crawl_runs.list",
        "matching.get_results",
        "resume.list_versions",
    }
)
_HEAVY_READ_CACHE_TTL_S = 30.0


class Dispatcher:
    def __init__(self) -> None:
        self._methods: dict[
            str, tuple[Callable[[Any], Awaitable[Any]], type[BaseModel] | None]
        ] = {}
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_generation = 0

    def register(
        self,
        method: str,
        handler: Callable[[Any], Awaitable[Any]],
        *,
        params_model: type[BaseModel] | None = None,
    ) -> None:
        self._methods[method] = (handler, params_model)

    def allowed_methods(self) -> list[str]:
        return sorted(self._methods)

    async def dispatch(self, method: str | None, params: dict[str, Any]) -> Any:
        if method is None:
            raise PortError(code="validation.invalid_params", message="method is required")
        if not isinstance(params, dict):
            raise PortError(
                code="validation.invalid_params",
                message="params must be an object",
            )
        entry = self._methods.get(method)
        if entry is None:
            raise PortError(code="not_found", message=f"unknown method: {method}")
        handler, params_model = entry
        validated: Any = params
        if params_model is not None:
            try:
                validated = params_model.model_validate(params)
            except ValidationError as exc:
                raise PortError(
                    code="validation.invalid_params",
                    message="invalid params",
                    retryable=False,
                    details={"errors": exc.errors(include_url=False)},
                ) from exc

        if method not in _DEDUPE_METHODS:
            result = await handler(validated)
            # A write changes what a cached read should return.
            self._cache.clear()
            self._cache_generation += 1
            return result

        try:
            key = method + json.dumps(params, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return await handler(validated)
        now = asyncio.get_running_loop().time()
        generation = self._cache_generation
        cached = self._cache.get(key)
        ttl = (
            _HEAVY_READ_CACHE_TTL_S
            if method in _HEAVY_READS
            else _READ_CACHE_TTL_S
        )
        if cached is not None and now - cached[0] < ttl:
            return cached[1]
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.create_task(handler(validated))
            self._inflight[key] = task

            def _forget(done: asyncio.Task[Any]) -> None:
                if self._inflight.get(key) is done:
                    self._inflight.pop(key, None)
                # Retrieve an exception here so a failed shared read does not
                # produce an "exception was never retrieved" warning.
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_forget)
        # A caller cancelling its own request must not cancel the shared read
        # other screens are waiting on.
        result = await asyncio.shield(task)
        if generation == self._cache_generation:
            self._cache[key] = (asyncio.get_running_loop().time(), result)
        return result

    async def handle_request(self, request: dict[str, Any]) -> dict[str, Any]:
        request_id = request.get("id")
        params = request.get("params")
        if params is None:
            params = {}
        try:
            result = await self.dispatch(request.get("method"), params)
            return ok_envelope(request_id, result).to_dict()
        except PortError as exc:
            return error_envelope(
                request_id,
                exc.code,
                exc.message,
                retryable=exc.retryable,
                details=dict(exc.details),
            ).to_dict()
        except Exception as exc:  # noqa: BLE001 - never leak an unhandled exception
            return error_envelope(
                request_id,
                "internal.unexpected",
                str(exc),
                retryable=False,
            ).to_dict()


def validate_request(envelope: dict[str, Any]) -> None:
    if envelope.get("v") != PROTOCOL_VERSION:
        raise PortError(
            code="unsupported.version",
            message=f"unsupported envelope version {envelope.get('v')!r}",
            details={"supported_protocol_version": PROTOCOL_VERSION},
        )
    if envelope.get("type") != "request":
        raise PortError(
            code="validation.invalid_params",
            message="only request envelopes are accepted on stdin",
        )
    if not isinstance(envelope.get("method"), str):
        raise PortError(code="validation.invalid_params", message="method must be a string")
    params = envelope.get("params", {})
    if params is not None and not isinstance(params, dict):
        raise PortError(code="validation.invalid_params", message="params must be an object")
