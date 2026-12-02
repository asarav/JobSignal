-- Requirements v5: make the analyzer version queryable.
--
-- Lazy re-analysis (``ensure_requirements``) only corrects postings that a
-- ranking or matching call happens to touch.  A taxonomy or analyzer upgrade
-- must also reach the rest of the archive, or Keyword Insights keeps reporting
-- the old skill set forever.  This column lets a bounded background pass find
-- the stale rows with an index instead of scanning and parsing every
-- ``requirements_json`` blob.

ALTER TABLE jobs ADD COLUMN requirements_version TEXT NOT NULL DEFAULT '';

-- No index: the staleness query ORs this column with a keyword-revision
-- NOT EXISTS, so SQLite scans the newest rows; a second index only slows
-- every job write on the single-writer pool.
