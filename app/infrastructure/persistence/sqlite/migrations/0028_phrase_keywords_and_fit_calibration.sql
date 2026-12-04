-- Phase 3: the TF-IDF noun phrases the taxonomy does not name.
--
-- Keyword Insights only saw the taxonomy's own skills, so a real posting whose
-- work is "payroll reconciliation" or "warehouse picking" produced no keyword
-- row.  Each phrase carries a stable id (``kw_…``) derived from its text, so a
-- phrase keeps its identity across postings, revisions and re-extractions.
CREATE TABLE job_phrases (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id),
  revision_hash TEXT NOT NULL,
  phrase TEXT NOT NULL,
  mentions INTEGER NOT NULL DEFAULT 1 CHECK (mentions >= 1),
  score REAL NOT NULL DEFAULT 0.0,
  taxonomy_version TEXT NOT NULL,
  extracted_at TEXT NOT NULL,
  UNIQUE (job_id, revision_hash, phrase)
) STRICT;
CREATE INDEX idx_job_phrases_phrase ON job_phrases(phrase);
CREATE INDEX idx_job_phrases_job ON job_phrases(job_id, revision_hash);

-- Phase 5: the fit→relevance curve learned from saved/applied/dismissed
-- feedback.  The fit score orders postings; this table records the monotone
-- map that turns it into an observed relevance rate.  One row per profile:
-- the newest accepted curve replaces the old one.
CREATE TABLE fit_calibrations (
  candidate_profile_id TEXT PRIMARY KEY,
  curve_json TEXT NOT NULL,
  sample_size INTEGER NOT NULL,
  created_at TEXT NOT NULL
) STRICT;
