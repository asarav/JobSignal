-- Catalogue vs. working set (ADR 0006, ADR 0019).
--
-- Registering the whole bundled seed made every board "pending its first
-- crawl": 58,870 boards at the crawl gate's throughput is years of background
-- work, so the worker never went idle, the UI polled forever, and the board
-- the user actually cared about waited behind thousands of unrelated ones.
--
-- The seed is reference data.  Boards stay registered (searchable, harvestable
-- through the index funnel) but only a bounded working set is crawled on a
-- cadence.  ``discovered`` keeps manual boards first on the Sources screen.
--
-- The UPDATEs convert an existing install in place; no row is removed.

ALTER TABLE sources ADD COLUMN catalog INTEGER NOT NULL DEFAULT 0
  CHECK (catalog IN (0, 1));
ALTER TABLE sources ADD COLUMN discovered INTEGER NOT NULL DEFAULT 0
  CHECK (discovered IN (0, 1));

-- Discovery registrations carry a probe status; user-added boards do not.
UPDATE sources SET discovered = 1
 WHERE json_extract(schedule_json, '$.probe_status') IS NOT NULL;

-- Everything discovery registered becomes catalogue, then the largest hiring
-- boards become the working set so the upgrade keeps a useful corpus.
UPDATE sources SET catalog = 1 WHERE discovered = 1;

UPDATE sources SET catalog = 0
 WHERE id IN (
   SELECT id FROM sources
    WHERE discovered = 1 AND archived_at IS NULL
      AND json_extract(schedule_json, '$.probe_status') = 'hiring'
    ORDER BY COALESCE(json_extract(schedule_json, '$.observed_postings'), 0) DESC,
             created_at ASC
    LIMIT 2000
 );

CREATE INDEX idx_sources_catalog ON sources(catalog, enabled, archived_at);
CREATE INDEX idx_sources_discovered ON sources(discovered, created_at);
-- The Sources screen reads one page in display order; without this the
-- database sorted all 58,870 rows to return the first 500.
CREATE INDEX idx_sources_page ON sources(archived_at, discovered, created_at, id);
