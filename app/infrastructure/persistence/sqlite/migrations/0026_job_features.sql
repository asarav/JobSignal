-- Structured posting features (M19): department, category hierarchy and the
-- stated experience floor.
--
-- These are derived from the title and body and stored per posting so search
-- filters, ranking and discovery can reuse one analysis.  ``features_json``
-- keeps the full versioned record; the columns duplicate the fields that need
-- to be indexed or filtered in SQL.  They are separate from
-- ``requirements_json`` so the FTS index and its scoring stay unchanged.

ALTER TABLE jobs ADD COLUMN job_category TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE jobs ADD COLUMN job_subcategory TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE jobs ADD COLUMN experience_min_years REAL;
ALTER TABLE jobs ADD COLUMN experience_max_years REAL;
ALTER TABLE jobs ADD COLUMN experience_leeway_years REAL NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN features_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE jobs ADD COLUMN features_version TEXT NOT NULL DEFAULT '';

CREATE INDEX idx_jobs_category ON jobs(job_category);
CREATE INDEX idx_jobs_subcategory ON jobs(job_subcategory);
CREATE INDEX idx_jobs_experience_min ON jobs(experience_min_years);
