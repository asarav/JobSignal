import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetDiscoveryStatusForTests } from "../../hooks/useDiscoveryStatus";
import { HomeRoute } from "./HomeRoute";

const mocks = vi.hoisted(() => ({
  rankedJobs: vi.fn(),
  listApplications: vi.fn(),
  listSavedJobs: vi.fn(),
  listResumeVersions: vi.fn(),
  listCrawlRuns: vi.fn(),
  getDiscoveryStatus: vi.fn(),
  onEvent: vi.fn(),
}));

vi.mock("../../services/workerClient", () => ({
  workerClient: mocks,
  WorkerError: class WorkerError extends Error {
    readonly code: string;
    readonly retryable = false;
    constructor(code: string, message: string) {
      super(message);
      this.code = code;
    }
  },
}));

function ranked(overrides: Record<string, unknown> = {}) {
  return {
    jobs: [
      {
        job_id: "job_1",
        title: "Data Engineer",
        company_name: "Acme",
        location_text: "Berlin",
        fit_score: null,
        risk_class: null,
      },
      { job_id: "job_2", title: "Backend Engineer", fit_score: 0.78 },
      { job_id: "job_3", title: "Platform Engineer", fit_score: 0.6 },
      { job_id: "job_4", title: "Fourth role", fit_score: 0.5 },
    ],
    total: 120,
            window: 2000,
    window_truncated: false,
    hidden_by_policy: 7,
    needs_attention: 37,
    new_since: 64,
    ...overrides,
  };
}

function summary(overrides: Record<string, unknown> = {}) {
  return {
    total: 0,
    applied: 0,
    active: 0,
    interviewing: 0,
    offers: 0,
    closed: 0,
    follow_up: 0,
    applied_last_7_days: 0,
    responded: 0,
    responded_last_7_days: 0,
    ...overrides,
  };
}

function discoveryStatus(overrides: Record<string, unknown> = {}) {
  return {
    running: false,
    interval_minutes: 60,
    last_pass_at: null,
    next_pass_at: null,
    last_summary: {},
    sources: 0,
    enabled_sources: 0,
    catalogue_total: 0,
    active_total: 0,
    active_done: 0,
    last_crawl_at: null,
    note: "",
    ...overrides,
  };
}

function renderHome() {
  return render(
    <MemoryRouter>
      <HomeRoute />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  resetDiscoveryStatusForTests();
  vi.clearAllMocks();
  window.localStorage.clear();
  mocks.listApplications.mockResolvedValue({ applications: [], total: 0, summary: summary() });
  mocks.listSavedJobs.mockResolvedValue({ jobs: [], total: 0 });
  mocks.listResumeVersions.mockResolvedValue({ versions: [] });
  mocks.listCrawlRuns.mockResolvedValue({ runs: [] });
  mocks.getDiscoveryStatus.mockResolvedValue(discoveryStatus());
  mocks.onEvent.mockResolvedValue(() => undefined);
});

afterEach(() => {
  resetDiscoveryStatusForTests();
});

describe("HomeRoute", () => {
  it("uses whole-corpus counts and only the top three focus rows", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.getDiscoveryStatus.mockResolvedValue({ ...discoveryStatus(), sources: 1 });
    mocks.listApplications.mockResolvedValue({
      applications: [{ application_id: "a1", job_id: "job_1", status: "applied" }],
      total: 1,
      summary: summary({ total: 1, applied: 1 }),
    });
    mocks.rankedJobs.mockResolvedValue(ranked());
    window.localStorage.setItem("jobsignal.lastVisit", String(Date.now() - 60_000));
    renderHome();

    expect(
      await screen.findByRole("link", { name: /37 postings need verification/ }),
    ).toBeTruthy();
    expect(screen.getByText(/64 new since your last visit/)).toBeTruthy();
    expect(screen.getByText(/across the 2000 most recent postings/)).toBeTruthy();
    expect(screen.getByText("Data Engineer")).toBeTruthy();
    expect(screen.queryByText("Fourth role")).not.toBeInTheDocument();

    expect(mocks.rankedJobs).toHaveBeenCalledTimes(1);
    expect(mocks.rankedJobs.mock.calls[0][0]).toMatchObject({
      limit: 3,
      seen_since: expect.any(String),
    });
    expect(screen.queryByText("Crawl status")).not.toBeInTheDocument();
    expect(screen.queryByText(/Worker health/)).not.toBeInTheDocument();
  });

  it("makes importing a resume the current step when setup is empty", async () => {
    mocks.rankedJobs.mockResolvedValue(
      ranked({ jobs: [], total: 0, needs_attention: 0, new_since: null }),
    );
    renderHome();

    const plan = await screen.findByRole("region", { name: /your search plan/i });
    expect(plan.textContent).toContain("Add your resume");
    expect(screen.getAllByRole("link", { name: "Import resume" }).length).toBeGreaterThan(0);
  });

  it("switches to the daily focus once setup is complete, even before saving", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.getDiscoveryStatus.mockResolvedValue({ ...discoveryStatus(), sources: 1 });
    mocks.rankedJobs.mockResolvedValue(ranked());
    renderHome();

    expect(await screen.findByText("Today’s focus")).toBeTruthy();
    expect(screen.getByText("Save a match to start your apply queue.")).toBeTruthy();
    expect(screen.getAllByRole("link", { name: "Review new matches" })[0]).toHaveAttribute(
      "href",
      "/discover?new=1",
    );
    const plan = screen.getByRole("region", { name: /your search plan/i });
    expect(plan.textContent).toContain("Review new matches");
  });

  it("keeps the previous last-visit baseline while the user is reviewing", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.getDiscoveryStatus.mockResolvedValue({ ...discoveryStatus(), sources: 1 });
    mocks.rankedJobs.mockResolvedValue(ranked());
    const previous = Date.parse("2026-11-20T08:00:00Z");
    window.localStorage.setItem("jobsignal.lastVisit", String(previous));
    renderHome();

    await screen.findByText("Today’s focus");
    expect(window.localStorage.getItem("jobsignal.lastVisit")).toBe(String(previous));
    expect(mocks.rankedJobs.mock.calls[0][0]).toMatchObject({
      seen_since: "2026-11-20T08:00:00Z",
    });
  });

  it("offers the three daily queues once the user is established", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.getDiscoveryStatus.mockResolvedValue({ ...discoveryStatus(), sources: 1 });
    mocks.listSavedJobs.mockResolvedValue({ jobs: [{ job_id: "job_1" }], total: 1 });
    mocks.listApplications.mockResolvedValue({
      applications: [{ application_id: "a1", job_id: "job_1", status: "applied" }],
      total: 1,
      summary: summary({ total: 1, applied: 1, follow_up: 2, applied_last_7_days: 3 }),
    });
    mocks.rankedJobs.mockResolvedValue(ranked());
    renderHome();

    expect(await screen.findByText("Today’s focus")).toBeTruthy();
    expect(screen.getByText("This week")).toBeTruthy();
    expect(screen.getAllByRole("link", { name: "Open apply queue" })[0]).toHaveAttribute(
      "href",
      "/saved?view=ready",
    );
    expect(screen.getByRole("link", { name: "Review waiting" })).toHaveAttribute(
      "href",
      "/applications?view=follow_up",
    );
    expect(screen.getAllByRole("link", { name: "Review new matches" })[0]).toHaveAttribute(
      "href",
      "/discover?new=1",
    );
    const plan = screen.getByRole("region", { name: /your search plan/i });
    expect(plan.textContent).toContain("Open apply queue");
  });

  it("renders the sources and counts that loaded when ranked jobs fail", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.getDiscoveryStatus.mockResolvedValue({
      ...discoveryStatus(),
      sources: 4,
      enabled_sources: 4,
      active_total: 4,
    });
    mocks.rankedJobs.mockRejectedValue(new Error("worker request timed out"));
    renderHome();

    expect(await screen.findByText(/Could not refresh matches/)).toBeTruthy();
    // The sources read answered, so the page must show its real count rather
    // than claiming the user has no sources. The count arrives with the
    // discovery store's own poll, so it is not synchronized with this render.
    expect(await screen.findByText(/4 active boards/)).toBeTruthy();
    expect(screen.getByText(/No new postings in the last seven days/)).toBeTruthy();
    expect(screen.queryByText(/No sources yet/)).toBeNull();
    expect(screen.queryByText(/Loading your plan/)).toBeNull();
    expect(screen.queryByText(/Waiting for the worker to report your sources/)).toBeNull();
  });

  it("leaves the source count unknown instead of claiming there are none", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.rankedJobs.mockResolvedValue(ranked());
    mocks.getDiscoveryStatus.mockRejectedValue(new Error("worker request timed out"));
    renderHome();

    expect(await screen.findByText("Data Engineer")).toBeTruthy();
    expect(
      screen.getByText(/Waiting for the worker to report your sources/),
    ).toBeTruthy();
    expect(screen.queryByText(/No sources yet/)).toBeNull();
    expect(screen.queryByText(/Loading your plan/)).toBeNull();
  });

  it("keeps the last good data and shows a banner when a refresh fails", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.getDiscoveryStatus.mockResolvedValue({ ...discoveryStatus(), sources: 1 });
    mocks.listSavedJobs.mockResolvedValue({ jobs: [{ job_id: "job_1" }], total: 1 });
    mocks.rankedJobs.mockResolvedValue(ranked());
    renderHome();

    expect(await screen.findByText("Today’s focus")).toBeTruthy();
    expect(screen.getByText("Data Engineer")).toBeTruthy();

    mocks.rankedJobs.mockRejectedValue(new Error("worker request timed out"));
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByText(/Could not refresh matches/)).toBeTruthy();
    // The rows above stay on screen instead of collapsing to an empty state.
    expect(screen.getByText("Data Engineer")).toBeTruthy();
    expect(screen.queryByText(/No sources yet/)).toBeNull();
  });
});


describe("HomeRoute role filtering", () => {
  it("explains that matches exist outside the role area instead of telling the user to crawl", async () => {
    mocks.listResumeVersions.mockResolvedValue({ versions: [{ id: "v1" }] });
    mocks.getDiscoveryStatus.mockResolvedValue({
      ...discoveryStatus(),
      sources: 1,
      enabled_sources: 1,
    });
    mocks.rankedJobs.mockResolvedValue(
      ranked({
        jobs: [],
        total: 0,
        needs_attention: 0,
        new_since: null,
        hidden_unrelated_roles: 12,
        hidden_unclassifiable_roles: 3,
      }),
    );
    renderHome();

    expect(
      await screen.findByText(/12 roles outside your role area/),
    ).toBeTruthy();
    expect(
      await screen.findByText(/3 more could not be classified/),
    ).toBeTruthy();
    expect(screen.queryByText(/Crawl one to collect postings/)).toBeNull();
    expect(screen.queryByText(/No sources yet/)).toBeNull();
  });
});
