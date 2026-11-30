"""The transport must keep bounded shell responses out of the encode pool."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from app.worker.ipc import transport as transport_module
from app.worker.ipc.transport import NdjsonTransport


@pytest.mark.asyncio
async def test_inline_write_never_touches_the_transport_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 650-byte status body must not queue behind a multi-megabyte payload."""

    async def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("inline write used the transport executor")

    monkeypatch.setattr(transport_module, "run_cpu", forbidden)
    out = io.StringIO()
    transport = NdjsonTransport(io.StringIO(), out)

    await transport.write({"type": "response", "id": "r1", "ok": True}, inline=True)

    payload = json.loads(out.getvalue())
    assert payload["v"] == 1
    assert payload["id"] == "r1"
    assert out.getvalue().endswith("\n")


@pytest.mark.asyncio
async def test_bulk_write_still_encodes_off_the_loop() -> None:
    out = io.StringIO()
    transport = NdjsonTransport(io.StringIO(), out)

    await transport.write({"type": "event", "topic": "worker.ready"})

    assert json.loads(out.getvalue())["topic"] == "worker.ready"


@pytest.mark.asyncio
async def test_inline_write_keeps_ordering_under_the_write_lock() -> None:
    out = io.StringIO()
    transport = NdjsonTransport(io.StringIO(), out)

    await asyncio.gather(
        *(
            transport.write({"type": "response", "id": str(index)}, inline=True)
            for index in range(5)
        )
    )

    ids = [json.loads(line)["id"] for line in out.getvalue().splitlines()]
    assert sorted(ids) == ["0", "1", "2", "3", "4"]
    assert len(ids) == 5
