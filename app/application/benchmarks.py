"""Benchmark harness for the hot read paths (M11).

The scenarios are the reads a large local database touches most often. Each one
is measured several times and the median is compared with a checked-in budget
(and, when present, the recorded baseline times). The harness never asserts a
speedup on a noisy machine; it reports measurements and a conservative budget
verdict so a regression is visible in CI.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from statistics import median
from typing import Any

from app.application.commands.jobs import JobsUseCase
from app.application.dto import JobFilter, JobSearchParams, RankedJobParams
from app.application.keywords import KeywordInsightsService

#: The hot read paths the approved M11 plan names for this harness. This tuple
#: is the contract: ``tests/integration/test_benchmarks.py`` pins the exact names
#: independently, and every entry must be measured and present in the baseline.
NAMED_HOT_PATHS: tuple[str, ...] = (
    "jobs.list",
    "jobs.ranked",
    "applications.get_analytics",
    "keywords.prevalence",
    "keywords.trends",
)

#: Additional reads measured because the ranking surfaces depend on them and the
#: spec's performance budget (§17.1) names the job search/detail reads.
EXTRA_SCENARIOS: tuple[str, ...] = (
    "jobs.search",
    "jobs.get_detail",
    "companies.get_detail",
)

#: Concrete scenario list: every named path plus the extra measured reads.
SCENARIOS: tuple[str, ...] = NAMED_HOT_PATHS + EXTRA_SCENARIOS

#: The registry reads that must stay indexed at production scale.  The real
#: install holds 58,870 seed boards; the status poll and the Sources screen used
#: to rebuild all of them per request (294 ms for the raw SELECT alone).
CATALOGUE_ROWS = 58_870
CATALOGUE_ACTIVE_ROWS = 2_000
CATALOGUE_SCENARIOS: tuple[str, ...] = ("discovery.status_59k", "sources.list_59k")
CATALOGUE_BUDGETS_MS: dict[str, float] = {
    "discovery.status_59k": 60.0,
    "sources.list_59k": 120.0,
}

#: Budgets in milliseconds for the single-process desktop target. They are
#: deliberately loose so slower machines do not fail on noise; the baseline file
#: carries the measured times and a 1.25x tolerance on top.
#:
#: Absolute slack added to the baseline comparison: the larger of 1.25x the
#: baseline and the baseline plus this many milliseconds. It exists because the
#: scenarios run in single-digit milliseconds, where timer/scheduler noise is a
#: few milliseconds and a bare 1.25x rule flaps between identical runs. It is
#: deliberately small (5 ms) so a real regression — for example a 6 ms read
#: becoming 25 ms — still fails; only a handful of milliseconds of noise are
#: excused. Every scenario is warmed up once before timing, which keeps the
#: median stable enough for this floor.
BASELINE_SLACK_MS = 5.0

BUDGETS_MS: dict[str, float] = {
    "jobs.list": 250.0,
    "jobs.ranked": 600.0,
    "applications.get_analytics": 400.0,
    "keywords.prevalence": 250.0,
    "keywords.trends": 400.0,
    "jobs.search": 400.0,
    "jobs.get_detail": 200.0,
    "companies.get_detail": 250.0,
}


@dataclass(slots=True)
class Measurement:
    scenario: str
    median_ms: float
    samples_ms: list[float] = field(default_factory=list)
    budget_ms: float = 0.0
    baseline_ms: float | None = None
    within_budget: bool = True
    within_baseline: bool = True
    #: Samples that were proven to hit the store rather than a cache.  Every
    #: scenario must reach its repeats, or the measurement timed a cached
    #: return; the recorder refuses to persist an entry below that.
    cold_samples: int = 0


def baseline_limit_ms(baseline_ms: float) -> float:
    """The largest median accepted without calling it a regression.

    The 1.25x rule is the real threshold; the small absolute floor only absorbs
    timer noise on single-digit-millisecond reads. See ``BASELINE_SLACK_MS``.
    """

    return max(baseline_ms * 1.25, baseline_ms + BASELINE_SLACK_MS)


async def _measure(
    name: str,
    work: Callable[[], Awaitable[Any]],
    *,
    repeats: int,
    reset: Callable[[], None] | None = None,
    acquired: Callable[[], int] | None = None,
) -> Measurement:
    samples: list[float] = []
    cold_samples = 0
    # One untimed warm-up: the first read of a scenario pays lazy imports and
    # first-query setup that are not part of steady-state cost.
    await work()
    for _ in range(max(1, repeats)):
        if reset is not None:
            reset()
        before = acquired() if acquired is not None else 0
        started = time.perf_counter()
        await work()
        samples.append((time.perf_counter() - started) * 1000.0)
        if acquired is not None:
            if acquired() <= before:
                raise AssertionError(
                    f"{name}: sample {len(samples)} never touched the store -- it "
                    "was answered from a cache, so this benchmark would prove "
                    "nothing"
                )
            cold_samples += 1
    value = round(median(samples), 2)
    if acquired is not None and value <= 0.0:
        raise AssertionError(f"{name} measured {value} ms with the path forced cold")
    budget = BUDGETS_MS.get(name, 1000.0)
    return Measurement(
        scenario=name,
        median_ms=value,
        samples_ms=[round(sample, 2) for sample in samples],
        budget_ms=budget,
        within_budget=value <= budget,
        cold_samples=cold_samples,
    )


async def run_scenarios(
    container: Any,
    *,
    repeats: int = 3,
    baseline: Mapping[str, Any] | None = None,
) -> list[Measurement]:
    """Measure the hot read paths, proving each sample reached the store.

    The count of unit-of-work acquisitions is the guard: a scenario that started
    answering from a cache would stop opening units of work, and the sample
    would be rejected instead of reported as a fast number.
    """
    counter = _CountingFactory(container.uow_factory)
    wired = replace(container, uow_factory=counter)
    jobs = JobsUseCase(wired)
    keywords = KeywordInsightsService(wired)
    from app.application.analytics import OutcomeAnalyticsService
    from app.application.commands.companies import CompaniesUseCase

    analytics = OutcomeAnalyticsService(wired)
    companies = CompaniesUseCase(wired)
    async with wired.uow_factory() as uow:
        company_rows = await uow.companies.list()
        job_rows = await uow.jobs.list(limit=1)
        company_id = str(company_rows[0]["id"]) if company_rows else ""
        job_id = str(job_rows[0]["id"]) if job_rows else ""
        await uow.commit()
    work: dict[str, Callable[[], Awaitable[Any]]] = {
        "jobs.list": lambda: jobs.list(JobFilter(limit=50)),
        "jobs.ranked": lambda: jobs.ranked(RankedJobParams(limit=50)),
        "applications.get_analytics": lambda: analytics.get_analytics(),
        "keywords.prevalence": lambda: keywords.prevalence(limit=50),
        "keywords.trends": lambda: keywords.trends(periods=12),
        "jobs.search": lambda: jobs.search(JobSearchParams(query="engineer")),
        "jobs.get_detail": lambda: jobs.get_detail(job_id),
        "companies.get_detail": lambda: companies.get_detail(company_id),
    }
    results: list[Measurement] = []
    recorded = dict((baseline or {}).get("scenarios") or {})
    for name in SCENARIOS:
        measured = await _measure(
            name,
            work[name],
            repeats=repeats,
            acquired=lambda: counter.acquired,
        )
        entry = recorded.get(name)
        if isinstance(entry, dict) and isinstance(entry.get("median_ms"), (int, float)):
            measured.baseline_ms = float(entry["median_ms"])
            limit = baseline_limit_ms(measured.baseline_ms)
            measured.within_baseline = measured.median_ms <= limit
        results.append(measured)
    return results


def warm_samples(summary: Mapping[str, Any], repeats: int) -> list[str]:
    """Scenarios in a summary whose samples were not all proven to hit the store.

    The recorder uses this to refuse a baseline entry: a warm number is both
    faster than the real path and useless as a regression limit.
    """
    wanted = max(1, repeats)
    return [
        f"{name} ({entry.get('cold_samples', 0)} of {wanted} cold)"
        for name, entry in summary["scenarios"].items()
        if int(entry.get("cold_samples") or 0) < wanted
    ]


def warm_baseline_entries(baseline: Mapping[str, Any]) -> list[str]:
    """Entries in a recorded baseline that do not prove a full cold run.

    Each recorded entry keeps the number of samples that reached the store.
    Anything below ``cold_samples_required`` is warm-sourced: it cannot be
    trusted as a regression limit, and a file from before this field existed
    proves nothing at all.
    """
    required = max(1, int(baseline.get("cold_samples_required") or 0))
    groups = {
        "scenarios": baseline.get("scenarios") or {},
        "catalogue": (baseline.get("catalogue") or {}).get("scenarios") or {},
    }
    gaps: list[str] = []
    for group, entries in groups.items():
        for name, entry in entries.items():
            recorded = int((entry or {}).get("cold_samples") or 0)
            if recorded < required:
                gaps.append(f"{group}.{name} ({recorded} of {required} cold)")
    return gaps


def summarize(results: Sequence[Measurement]) -> dict[str, Any]:
    return {
        "scenarios": {
            item.scenario: {
                "median_ms": item.median_ms,
                "samples_ms": item.samples_ms,
                "budget_ms": item.budget_ms,
                "baseline_ms": item.baseline_ms,
                "within_budget": item.within_budget,
                "within_baseline": item.within_baseline,
                "cold_samples": item.cold_samples,
            }
            for item in results
        },
        "pass": all(item.within_budget and item.within_baseline for item in results),
    }


_CATALOGUE_INSERT = """
INSERT INTO sources(id, url, kind, company_id, connector_id, ats_tenant_key,
  enabled, extraction_order, limits_json, schedule_json, catalog, discovered,
  created_at, updated_at)
VALUES (?, ?, 'ats', NULL, 'ats.greenhouse', ?, 1, '[]', '{}', '{}', ?, 1,
  '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
"""


async def seed_catalogue(db_path: Any, *, rows: int = CATALOGUE_ROWS) -> None:
    """Write a production-sized registry for the catalogue benchmarks.

    This is benchmark scaffolding: the application itself never inserts boards
    in bulk, so it goes straight at the table with ``executemany``.
    """
    import aiosqlite

    active_from = max(0, rows - CATALOGUE_ACTIVE_ROWS)
    payload = [
        (
            f"bench_src_{index:06d}",
            f"https://boards.example.com/{index}",
            f"tenant_{index}",
            0 if index >= active_from else 1,
        )
        for index in range(rows)
    ]
    async with aiosqlite.connect(db_path) as conn:
        await conn.executemany(_CATALOGUE_INSERT, payload)
        await conn.commit()


class _CountingFactory:
    """The real unit-of-work factory, with a count of acquisitions.

    A catalogue read that returns from its stale-while-revalidate cache opens no
    unit of work, so an unchanged count is the benchmark's proof that a sample
    never reached the store.
    """

    def __init__(self, factory: Any) -> None:
        self._factory = factory
        self.acquired = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.acquired += 1
        return self._factory(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._factory, name)


async def run_catalogue_scenarios(
    container: Any,
    *,
    rows: int = CATALOGUE_ROWS,
    repeats: int = 3,
    baseline: Mapping[str, Any] | None = None,
    seed: bool = True,
) -> list[Measurement]:
    """Measure the registry reads with the catalogue at production scale.

    Both reads answer from a stale-while-revalidate cache once warm, so each
    sample clears the caches first and must open a unit of work: timing the
    cached return would report ~0 ms and prove nothing about the SQL path the
    59k-source gates are about.
    """
    from app.application.auto_discover import AutoDiscoverUseCase
    from app.application.commands.sources import SourcesUseCase
    from app.application.sources import SourceRegistry

    # Application code must not import the SQLite store (import-linter keeps
    # that boundary).  The benchmark needs the file path only to seed a
    # production-sized registry, so it asks the factory for it.
    db_path = getattr(container.uow_factory, "db_path", None)
    if db_path is None:
        raise RuntimeError("the catalogue benchmark needs the SQLite store")
    if seed:
        await seed_catalogue(db_path, rows=rows)
    counter = _CountingFactory(container.uow_factory)
    wired = replace(container, uow_factory=counter)
    registry = SourceRegistry(counter, [])
    discovery = AutoDiscoverUseCase(wired, registry, container.http)
    sources = SourcesUseCase(wired, registry)

    async def status_cold() -> dict[str, Any]:
        # Stale-while-revalidate would otherwise answer instantly.
        discovery._status_cache = None
        discovery._snapshot_cache = None
        return await discovery.status()

    async def list_cold() -> Any:
        sources._list_cache = None
        return await sources.list()

    work: dict[str, Callable[[], Awaitable[Any]]] = {
        "discovery.status_59k": status_cold,
        "sources.list_59k": list_cold,
    }
    recorded = dict((baseline or {}).get("scenarios") or {})
    results: list[Measurement] = []
    for name in CATALOGUE_SCENARIOS:
        measured = await _measure(
            name,
            work[name],
            repeats=repeats,
            acquired=lambda: counter.acquired,
        )
        measured.budget_ms = CATALOGUE_BUDGETS_MS[name]
        measured.within_budget = measured.median_ms <= measured.budget_ms
        entry = recorded.get(name)
        if isinstance(entry, dict) and isinstance(entry.get("median_ms"), (int, float)):
            measured.baseline_ms = float(entry["median_ms"])
            measured.within_baseline = measured.median_ms <= baseline_limit_ms(
                measured.baseline_ms
            )
        results.append(measured)

    # A cold call must also report the seeded catalogue: a path that runs but
    # reads the wrong table would otherwise be fast and meaningless.  The
    # dataset may carry extra rows (the hot-path seed adds one source of its
    # own), so the check is the seeded floor plus agreement between the reads.
    payload = await status_cold()
    status_total = int(payload.get("sources", -1))
    if status_total < rows:
        raise AssertionError(
            f"cold status reported {status_total} sources, expected at least {rows}"
        )
    listing = await list_cold()
    list_total = int(getattr(listing, "total", -1))
    if list_total != status_total:
        raise AssertionError(
            "cold status and Sources page disagree about the registry: "
            f"{status_total} vs {list_total}"
        )
    return results


__all__ = [
    "BASELINE_SLACK_MS",
    "BUDGETS_MS",
    "CATALOGUE_BUDGETS_MS",
    "CATALOGUE_ROWS",
    "CATALOGUE_SCENARIOS",
    "EXTRA_SCENARIOS",
    "NAMED_HOT_PATHS",
    "SCENARIOS",
    "Measurement",
    "baseline_limit_ms",
    "run_catalogue_scenarios",
    "run_scenarios",
    "seed_catalogue",
    "summarize",
    "warm_baseline_entries",
    "warm_samples",
]
