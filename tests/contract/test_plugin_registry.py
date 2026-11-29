"""Contract: the plugin registry enforces isolation and identity rules."""

from __future__ import annotations

import pytest
from app.domain.models.common import PortError
from app.domain.ports.plugins import PluginManifest
from app.plugins.isolation import CircuitBreaker, CircuitState, IsolationShim
from app.plugins.registry import PluginRegistry, PluginRegistryError
from tests.support.fakes import FakeStructuredLogger


def _manifest(plugin_id: str, *, kind: str = "connector", api_version: str = "1"):
    return PluginManifest(
        id=plugin_id,
        kind=kind,
        version="1.0.0",
        api_version=api_version,
        capabilities=frozenset({"list_jobs"}),
    )


def test_duplicate_ids_are_rejected():
    registry = PluginRegistry()
    registry.add(_manifest("ats.one"), object())
    with pytest.raises(PluginRegistryError):
        registry.add(_manifest("ats.one"), object())


def test_duplicate_ids_across_kinds_are_rejected():
    registry = PluginRegistry()
    registry.add(_manifest("same.id", kind="connector"), object())
    with pytest.raises(PluginRegistryError):
        registry.add(_manifest("same.id", kind="extraction"), object())


def test_incompatible_api_version_is_rejected():
    registry = PluginRegistry()
    with pytest.raises(PluginRegistryError):
        registry.add(_manifest("ats.future", api_version="2"), object())


def test_registry_capabilities_and_state():
    registry = PluginRegistry()
    registry.add(_manifest("ats.one"), object())
    assert registry.capabilities("ats.one") == {
        "ats.one": frozenset({"list_jobs"})
    }
    registry.set_enabled("ats.one", False)
    assert registry.is_enabled("ats.one") is False
    described = registry.describe()
    assert described[0]["plugin_id"] == "ats.one"
    assert described[0]["enabled"] is False


@pytest.mark.asyncio
async def test_stop_flushes_pending_health_and_leaves_no_task():
    """Shutdown must not leave a flush that writes after the pool closed."""

    class Repo:
        def __init__(self) -> None:
            self.written: list[dict[str, dict]] = []

        async def set_health_many(self, health: dict[str, dict]) -> None:
            self.written.append(dict(health))

    repo = Repo()
    registry = PluginRegistry(repo)  # type: ignore[arg-type]
    registry.add(_manifest("ats.one"), object())
    registry._schedule_health_persist("ats.one", {"state": "closed"})
    assert registry._health_task is not None

    await registry.stop()

    assert repo.written == [{"ats.one": {"state": "closed"}}]
    assert registry._health_task is None


@pytest.mark.asyncio
async def test_health_is_persisted_through_the_on_change_hook():
    saved: dict[str, dict] = {}

    def persist(health: dict) -> None:
        saved.update(health)

    async def failing() -> None:
        raise RuntimeError("boom")

    breaker = CircuitBreaker(consecutive_failures=1)
    shim = IsolationShim(
        breaker, timeout_s=1, logger=FakeStructuredLogger(), on_change=persist
    )
    with pytest.raises(PortError):
        await shim.call(failing)
    assert breaker.state == CircuitState.OPEN
    assert saved["state"] == CircuitState.OPEN
