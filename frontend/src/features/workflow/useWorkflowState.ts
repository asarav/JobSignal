import { useCallback, useEffect, useState } from "react";
import { COUNTS_CHANGED_EVENT } from "../../hooks/useSetupStatus";
import { workerClient } from "../../services/workerClient";
import { useLiveRefresh } from "../../hooks/useLiveRefresh";
import { lastVisitCutoff, readLastVisit } from "./lastVisit";
import type { WorkflowState } from "./nextStep";

export interface WorkflowSnapshot extends WorkflowState {
  loading: boolean;
  error: string | null;
  refresh: () => void;
}

const EMPTY: WorkflowState = {
  hasResume: false,
  hasSources: false,
  hasMatches: false,
  matchCount: 0,
  savedCount: 0,
  appliedCount: 0,
  lastCrawl: null,
  newSince: 0,
  readyToApply: 0,
  followUps: 0,
  appliedLast7Days: 0,
  responsesLast7Days: 0,
};

/**
 * Derive the workflow state from the same worker methods the screens use.
 * Counts are whole-corpus totals, never a page slice or a hardcoded stage.
 */
export function useWorkflowState(): WorkflowSnapshot {
  const [state, setState] = useState<WorkflowState>(EMPTY);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    let cancelled = false;
    // One failed read must not erase the counts the other reads returned, and
    // a live refresh must never start a matching run: the badge counts need
    // the corpus total, not fresh scores.
    const load = async () => {
      setLoading(true);
      // A bridge that is missing a method throws while the array is built, not
      // as a rejected promise, so the call itself stays inside a guard too.
      const settled = await (async () => {
        try {
          return await Promise.allSettled([
            workerClient.rankedJobs({
              limit: 1,
              ensure_fit: false,
              seen_since: lastVisitCutoff(Date.now(), readLastVisit()),
            }),
            workerClient.listSavedJobs({ view: "ready", limit: 1 }),
            workerClient.listApplications({ limit: 1 }),
            workerClient.listResumeVersions(),
            workerClient.listSources(),
            workerClient.listCrawlRuns({ limit: 1 }),
          ]);
        } catch {
          return null;
        }
      })();
      if (cancelled) return;
      if (settled === null) {
        setError("Could not refresh the setup counts. Showing what we already have.");
        setLoading(false);
        return;
      }
      const [ranked, saved, applications, resume, sources, runs] = settled;
      const failed: string[] = [];
      const next: Partial<WorkflowState> = {};
      if (ranked.status === "fulfilled") {
        const total = ranked.value.total ?? ranked.value.jobs?.length ?? 0;
        next.hasMatches = total > 0;
        next.matchCount = total;
        next.newSince = ranked.value.new_since ?? 0;
      } else {
        failed.push("matches");
      }
      if (saved.status === "fulfilled") {
        const ready = saved.value.total ?? saved.value.jobs.length;
        next.savedCount = ready;
        next.readyToApply = ready;
      } else {
        failed.push("saved jobs");
      }
      if (applications.status === "fulfilled") {
        next.appliedCount =
          applications.value.summary?.applied ?? applications.value.total ?? 0;
        next.followUps = applications.value.summary?.follow_up ?? 0;
        next.appliedLast7Days =
          applications.value.summary?.applied_last_7_days ?? 0;
        next.responsesLast7Days =
          applications.value.summary?.responded_last_7_days ?? 0;
      } else {
        failed.push("applications");
      }
      if (resume.status === "fulfilled") {
        next.hasResume = (resume.value.versions ?? []).length > 0;
      } else {
        failed.push("resume");
      }
      if (sources.status === "fulfilled") {
        next.hasSources = sources.value.sources.length > 0;
      } else {
        failed.push("sources");
      }
      if (runs.status === "fulfilled") {
        const lastRun = runs.value.runs[0] ?? null;
        next.lastCrawl = lastRun?.finished_at ?? lastRun?.started_at ?? null;
      } else {
        failed.push("crawl history");
      }
      setState((current) => ({ ...current, ...next }));
      setError(
        failed.length > 0
          ? `Could not refresh ${failed.join(", ")}. Showing what we already have.`
          : null,
      );
      setLoading(false);
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [revision]);

  const refresh = useCallback(() => {
    setRevision((value) => value + 1);
    // Navigation badges share these counts; keep them in step without another
    // full-list fetch on the screen that changed the data.
    window.dispatchEvent(new Event(COUNTS_CHANGED_EVENT));
  }, []);

  useLiveRefresh(refresh);

  useEffect(() => {
    // A resume import or a profile save changes this state without navigating.
    const onChanged = () => setRevision((value) => value + 1);
    window.addEventListener(COUNTS_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(COUNTS_CHANGED_EVENT, onChanged);
  }, []);

  return { ...state, loading, error, refresh };
}
