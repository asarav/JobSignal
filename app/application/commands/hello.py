"""Hello / health use cases."""

from __future__ import annotations

import time
from pathlib import Path

from app.application.container import Container
from app.application.cpu import ESSENTIAL_EXECUTOR, run_cpu
from app.application.dto import HealthResult, HelloParams, HelloResult
from app.domain.models.common import PortError


class HelloUseCase:
    def __init__(self, container: Container) -> None:
        self._container = container

    async def execute(self, params: HelloParams) -> HelloResult:
        if params.protocol_version != self._container.protocol_version:
            raise PortError(
                code="unsupported.version",
                message=(
                    f"UI speaks protocol {params.protocol_version}; "
                    f"worker speaks {self._container.protocol_version}"
                ),
                retryable=False,
                details={"supported_protocol_version": self._container.protocol_version},
            )
        return HelloResult(
            protocol_version=self._container.protocol_version,
            app_version=self._container.app_version,
            schema_version=self._container.schema_version,
            plugin_api_version="1",
            capabilities=[
                "system.hello",
                "system.health",
                "system.shutdown",
                "tasks.list",
                "tasks.cancel",
                "settings.get",
                "settings.update",
                "plugins.list",
                "plugins.enable",
                "plugins.disable",
                "plugins.configure",
                "plugins.get_capabilities",
                "plugins.reset_circuit",
                "diagnostics.sleep",
                "diagnostics.fetch_url",
            ],
        )


def _disk_used(data_dir: str) -> int:
    """Measure the data directory off the event loop.

    The live data directory holds a large catalogue and a growing WAL.  A
    synchronous recursive stat on every health poll can block the IPC reader
    long enough to time out status/profile calls, so health performs it in a
    worker thread.
    """
    data_path = Path(data_dir)
    if not data_path.exists():
        return 0
    return sum(
        path.stat().st_size for path in data_path.rglob("*") if path.is_file()
    )


class HealthUseCase:
    def __init__(self, container: Container) -> None:
        self._container = container
        self._disk_cache: tuple[float, int] | None = None
        self._result_cache: tuple[float, HealthResult] | None = None

    async def execute(self) -> HealthResult:
        now = time.monotonic()
        cached_result = self._result_cache
        if cached_result is not None and now - cached_result[0] < 10.0:
            return cached_result[1]
        disk_used = 0
        if self._container.data_dir:
            now = time.monotonic()
            cached = self._disk_cache
            # A recursive stat of a multi-gigabyte data dir is not health data
            # that changes every second; keep the shell's poll off the disk.
            if cached is not None and now - cached[0] < 30.0:
                disk_used = cached[1]
            else:
                disk_used = await run_cpu(
                    ESSENTIAL_EXECUTOR, _disk_used, self._container.data_dir
                )
                self._disk_cache = (time.monotonic(), disk_used)

        registry = self._container.registry
        plugin_health = registry.describe() if registry is not None else []
        queue_depth = 0
        if self._container.task_runner is not None:
            queue_depth = self._container.task_runner.depth
        # The worker supplies process diagnostics through the container, so
        # the application layer stays free of worker imports.
        provider = self._container.extra.get("process_metrics")
        metrics = provider() if callable(provider) else {}
        writer_wait = float(metrics.get("writer_wait_ms") or 0.0)

        result = HealthResult(
            status="healthy",
            app_version=self._container.app_version,
            schema_version=self._container.schema_version,
            protocol_version=self._container.protocol_version,
            data_dir=self._container.data_dir,
            disk_usage_bytes=disk_used,
            plugin_health=plugin_health,
            queue_depth=queue_depth,
            loop_lag_ms=float(metrics.get("loop_lag_ms") or 0.0),
            writer_wait_ms=writer_wait,
            rss_bytes=metrics.get("rss_bytes"),
        )
        self._result_cache = (time.monotonic(), result)
        return result
