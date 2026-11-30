"""Identical concurrent reads share one handler call (IPC refresh storms)."""

from __future__ import annotations

import asyncio

import pytest
from app.worker.ipc.dispatcher import Dispatcher


@pytest.mark.asyncio
async def test_identical_reads_share_one_shared_call() -> None:
    dispatcher = Dispatcher()
    calls = 0
    release = asyncio.Event()
    started = asyncio.Event()

    async def read(params: object) -> dict[str, int]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"total": 5}

    dispatcher.register("jobs.list_saved", read)
    tasks = [
        asyncio.create_task(
            dispatcher.handle_request(
                {"id": f"req-{index}", "method": "jobs.list_saved", "params": {}}
            )
        )
        for index in range(6)
    ]
    await started.wait()
    release.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1
    assert [row["id"] for row in results] == [f"req-{index}" for index in range(6)]
    assert all(row["result"] == {"total": 5} for row in results)


@pytest.mark.asyncio
async def test_mutations_are_never_shared() -> None:
    dispatcher = Dispatcher()
    calls = 0

    async def write(params: object) -> dict[str, bool]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return {"ok": True}

    dispatcher.register("matching.run", write)
    await asyncio.gather(
        *(
            dispatcher.handle_request(
                {"id": f"req-{index}", "method": "matching.run", "params": {}}
            )
            for index in range(3)
        )
    )

    assert calls == 3
