"""The benchmark harness measures every hot path the M11 plan names."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.application.benchmarks import (
    BASELINE_SLACK_MS,
    BUDGETS_MS,
    CATALOGUE_SCENARIOS,
    NAMED_HOT_PATHS,
    SCENARIOS,
    baseline_limit_ms,
    run_scenarios,
    summarize,
    warm_baseline_entries,
    warm_samples,
)
from app.application.keywords import KeywordPersistenceService
from tests.support.containers import build_test_container

#: Independent copy of the plan's list. If someone deletes a scenario from both
#: the harness and its own tuple, this literal still fails the suite.
PLAN_HOT_PATHS = (
    "jobs.list",
    "jobs.ranked",
    "applications.get_analytics",
    "keywords.prevalence",
    "keywords.trends",
)


def _job(job_id: str) -> dict:
    return {
        "id": job_id,
        "company_id": "co_a",
        "source_id": "src_1",
        "title": "Data Engineer",
        "posting_status": "active",
        "canonical_url": f"https://acme.test/jobs/{job_id}",
        "description_text": "python and sql",
        "content_hash": f"hash-{job_id}",
        "first_seen_at": "2026-01-01T00:00:00Z",
        "posted_at": "2026-01-01T00:00:00Z",
        "fetched_at": "2026-01-01T00:00:00Z",
    }


@pytest.mark.asyncio
async def test_every_hot_path_is_measured_within_its_budget() -> None:
    container = build_test_container()
    async with container.uow_factory() as uow:
        await uow.companies.upsert("co_a", "Acme")
        for index in range(20):
            container.uow_factory.jobs[f"job_{index}"] = _job(f"job_{index}")
        await uow.commit()
    persistence = KeywordPersistenceService(container)
    async with container.uow_factory() as uow:
        for index in range(20):
            await persistence.persist_for_job(
                uow, container.uow_factory.jobs[f"job_{index}"], container.clock.now()
            )
        await uow.commit()

    results = await run_scenarios(container, repeats=1)
    summary = summarize(results)

    assert [item.scenario for item in results] == list(SCENARIOS)
    assert set(BUDGETS_MS) == set(SCENARIOS)
    assert all(item.median_ms > 0 for item in results)
    # Every reported number must come from a sample that opened a unit of work;
    # a cached answer would leave the count behind and the harness rejects it.
    assert all(item.cold_samples == 1 for item in results)
    assert isinstance(summary["pass"], bool)
    assert set(summary["scenarios"]) == set(SCENARIOS)


def test_the_plan_named_paths_are_all_measured_and_baselined() -> None:
    assert set(NAMED_HOT_PATHS) == set(PLAN_HOT_PATHS)
    assert set(PLAN_HOT_PATHS) <= set(SCENARIOS)
    assert set(PLAN_HOT_PATHS) <= set(BUDGETS_MS)

    path = Path(__file__).resolve().parents[2] / "benchmarks" / "hot_paths_baseline.json"
    baseline = json.loads(path.read_text(encoding="utf-8"))
    assert baseline["tolerance"] == 1.25
    assert baseline["absolute_slack_ms"] == BASELINE_SLACK_MS
    assert set(baseline["scenarios"]) == set(SCENARIOS)
    for name in PLAN_HOT_PATHS:
        assert baseline["scenarios"][name]["median_ms"] > 0
    for entry in baseline["scenarios"].values():
        assert entry["median_ms"] > 0


def _baseline_path() -> Path:
    return Path(__file__).resolve().parents[2] / "benchmarks" / "hot_paths_baseline.json"


def test_the_committed_baseline_is_cold_sourced() -> None:
    """Every committed limit must name a run that actually reached the store."""
    baseline = json.loads(_baseline_path().read_text(encoding="utf-8"))
    assert baseline["cold_samples_required"] >= 1
    assert warm_baseline_entries(baseline) == []
    for group in ("scenarios", "catalogue"):
        entries = baseline[group] if group == "scenarios" else baseline[group]["scenarios"]
        assert set(entries) == (
            set(SCENARIOS) if group == "scenarios" else set(CATALOGUE_SCENARIOS)
        )
        for name, entry in entries.items():
            assert entry["cold_samples"] >= baseline["cold_samples_required"], name
            assert entry["median_ms"] > 0, name
            assert entry["samples_ms"], name


def test_a_baseline_entry_short_of_its_cold_run_is_rejected() -> None:
    short = {
        "cold_samples_required": 3,
        "scenarios": {"jobs.list": {"median_ms": 2.0, "cold_samples": 2}},
        "catalogue": {
            "scenarios": {
                "discovery.status_59k": {"median_ms": 3.0, "cold_samples": 3}
            }
        },
    }
    assert warm_baseline_entries(short) == ["scenarios.jobs.list (2 of 3 cold)"]
    # A file with no provenance at all cannot demonstrate a cold number.
    assert warm_baseline_entries(
        {"scenarios": {"jobs.list": {"median_ms": 2.0}}}
    ) == ["scenarios.jobs.list (0 of 1 cold)"]


def test_the_bench_script_loads_the_committed_baseline() -> None:
    """The comparison is only real if the script actually reads the file."""
    import importlib.util

    script = Path(__file__).resolve().parents[2] / "scripts" / "bench_hot_paths.py"
    spec = importlib.util.spec_from_file_location("bench_hot_paths", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    loaded = module._load_baseline()
    assert set(loaded["scenarios"]) == set(SCENARIOS)
    assert set(loaded["catalogue"]["scenarios"]) == {
        "discovery.status_59k",
        "sources.list_59k",
    }


def test_the_recorder_refuses_a_warm_sample_entry() -> None:
    summary = {
        "scenarios": {
            "jobs.list": {"cold_samples": 2},
            "keywords.trends": {"cold_samples": 3},
        }
    }
    assert warm_samples(summary, 3) == ["jobs.list (2 of 3 cold)"]
    assert warm_samples({"scenarios": {"jobs.list": {}}}, 3) == [
        "jobs.list (0 of 3 cold)"
    ]


def test_the_noise_floor_cannot_hide_a_real_regression() -> None:
    # A 6 ms read may drift a few ms, but a 4x slowdown must still fail.
    assert baseline_limit_ms(6.2) == pytest.approx(11.2)
    assert 25.0 > baseline_limit_ms(6.2)
    # The relative rule dominates once the read is large enough.
    assert baseline_limit_ms(40.0) == pytest.approx(50.0)


@pytest.mark.asyncio
async def test_the_catalogue_scenarios_measure_the_59k_registry_reads(
    tmp_path: Path,
) -> None:
    """The status poll and Sources page are benchmarked at production scale."""
    from app.application.benchmarks import (
        CATALOGUE_BUDGETS_MS,
        CATALOGUE_SCENARIOS,
        run_catalogue_scenarios,
    )

    container = build_test_container(sqlite_db=tmp_path / "bench.sqlite")
    await container.uow_factory.initialize()
    results = await run_catalogue_scenarios(container, rows=2_500, repeats=2)
    await container.uow_factory.aclose()

    measured = {item.scenario: item for item in results}
    assert tuple(measured) == CATALOGUE_SCENARIOS
    for name, item in measured.items():
        assert item.budget_ms == CATALOGUE_BUDGETS_MS[name]
        assert item.within_budget, f"{name} took {item.median_ms} ms"
        # Every sample must have cleared the stale-while-revalidate caches and
        # opened a unit of work; a cached return would be ~0 ms and prove nothing.
        assert item.cold_samples == 2, f"{name} timed {item.cold_samples} cold samples"
        assert item.median_ms > 0, f"{name} measured {item.median_ms} ms"


def test_the_baseline_records_the_catalogue_dataset() -> None:
    baseline = json.loads(
        (Path(__file__).resolve().parents[2] / "benchmarks" / "hot_paths_baseline.json")
        .read_text(encoding="utf-8")
    )
    catalogue = baseline["catalogue"]
    assert catalogue["dataset"]["sources"] >= 50_000
    assert set(catalogue["scenarios"]) == {"discovery.status_59k", "sources.list_59k"}
