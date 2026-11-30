"""The interactive lane keeps a slot free for the shell (spec §17.2)."""

from __future__ import annotations

import asyncio

import pytest
from app.worker.main import (
    ESSENTIAL_METHODS,
    INTERACTIVE_METHODS,
    MAX_ESSENTIAL_REQUESTS,
    MAX_INTERACTIVE_REQUESTS,
    _request_lane,
    _writes_inline,
)


def test_essential_reads_use_the_reserved_lane() -> None:
    assert {
        "system.health",
        "discovery.get_status",
        "resume.get_profile",
        "sources.list",
        "settings.get",
    } <= ESSENTIAL_METHODS
    assert ESSENTIAL_METHODS <= INTERACTIVE_METHODS
    # Essential reads each get a slot: status/profile/sources can arrive
    # together from one screen and must not queue behind each other.
    assert MAX_ESSENTIAL_REQUESTS >= 6
    assert MAX_ESSENTIAL_REQUESTS + MAX_INTERACTIVE_REQUESTS == 11


def test_only_essential_responses_encode_on_the_loop() -> None:
    """Bounded shell reads skip the transport pool; heavy work does not."""
    for method in ("system.health", "discovery.get_status", "sources.list"):
        assert _writes_inline(method), method
    for method in ("jobs.ranked", "matching.run", "discovery.run", "sources.add"):
        assert not _writes_inline(method), method
    assert not _writes_inline(None)
    assert not _writes_inline(42)


def test_heavy_interactive_and_background_work_stay_out_of_the_reserved_gate() -> None:
    essential = asyncio.Semaphore(MAX_ESSENTIAL_REQUESTS)
    interactive = asyncio.Semaphore(MAX_INTERACTIVE_REQUESTS)
    background = asyncio.Semaphore(8)

    assert _request_lane(
        "discovery.get_status",
        essential=essential,
        interactive=interactive,
        background=background,
    ) is essential
    assert _request_lane(
        "jobs.ranked",
        essential=essential,
        interactive=interactive,
        background=background,
    ) is interactive
    assert _request_lane(
        "matching.run",
        essential=essential,
        interactive=interactive,
        background=background,
    ) is interactive
    assert _request_lane(
        "discovery.auto_discover",
        essential=essential,
        interactive=interactive,
        background=background,
    ) is background


@pytest.mark.asyncio
async def test_status_still_runs_when_background_and_heavy_ui_are_full() -> None:
    essential = asyncio.Semaphore(MAX_ESSENTIAL_REQUESTS)
    interactive = asyncio.Semaphore(MAX_INTERACTIVE_REQUESTS)
    background = asyncio.Semaphore(8)

    background_held = [await background.acquire() for _ in range(8)]
    interactive_held = [await interactive.acquire() for _ in range(3)]
    try:

        async def status() -> None:
            async with _request_lane(
                "discovery.get_status",
                essential=essential,
                interactive=interactive,
                background=background,
            ):
                pass

        # If the reserved slot were shared with either lane this would hang
        # behind all eleven holders.
        await asyncio.wait_for(status(), timeout=0.1)
    finally:
        for _ in background_held:
            background.release()
        for _ in interactive_held:
            interactive.release()
