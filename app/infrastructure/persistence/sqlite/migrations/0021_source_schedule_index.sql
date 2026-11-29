-- The scheduler's page: ids and schedules of the enabled working set.
--
-- Every source add/enable/schedule change rebuilds the per-source plan.  On a
-- 59k catalogue that read the whole working set as full SourceConfig rows;
-- this partial index holds exactly the scheduler's rows in display order
-- (manual boards first), so the read is a bounded, ordered index scan with no
-- sort and no table access for the catalogue tail.
CREATE INDEX idx_sources_scheduling
  ON sources(discovered, created_at, id)
  WHERE archived_at IS NULL AND enabled = 1 AND catalog = 0;
