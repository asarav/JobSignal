-- Search v2: stemming, prefixes and the extracted requirements.
--
-- The first index used FTS5's default unicode61 tokenizer with no prefix
-- index, so "engineer" did not match "engineering" and a partial word found
-- nothing. Requirements are indexed too: a posting whose body says only
-- "build services" but whose extracted requirements name Kubernetes should be
-- reachable by that skill.
--
-- This is a self-contained FTS table rather than an external-content one.
-- The old table declared a company_name column that does not exist on jobs,
-- which made the index impossible to rebuild; owning the text keeps the
-- company name searchable without changing the jobs schema.

DROP TRIGGER IF EXISTS jobs_fts_ai;
DROP TRIGGER IF EXISTS jobs_fts_ad;
DROP TRIGGER IF EXISTS jobs_fts_au;
DROP TABLE IF EXISTS jobs_fts;

CREATE VIRTUAL TABLE jobs_fts USING fts5(
  title,
  description_text,
  company_name,
  requirements_json,
  tokenize='porter unicode61',
  prefix='2 3'
);

INSERT INTO jobs_fts(rowid, title, description_text, company_name, requirements_json)
SELECT
  j.rowid,
  j.title,
  j.description_text,
  COALESCE(
    (SELECT c.canonical_name FROM companies c WHERE c.id = j.company_id),
    ''
  ),
  j.requirements_json
FROM jobs j;

CREATE TRIGGER jobs_fts_ai AFTER INSERT ON jobs BEGIN
  INSERT INTO jobs_fts(rowid, title, description_text, company_name, requirements_json)
  VALUES (
    new.rowid,
    new.title,
    new.description_text,
    COALESCE((SELECT canonical_name FROM companies WHERE id = new.company_id), ''),
    new.requirements_json
  );
END;

CREATE TRIGGER jobs_fts_ad AFTER DELETE ON jobs BEGIN
  DELETE FROM jobs_fts WHERE rowid = old.rowid;
END;

-- Requirements are written by a later UPDATE than the insert, so any content
-- change refreshes the indexed row.
CREATE TRIGGER jobs_fts_au AFTER UPDATE ON jobs BEGIN
  DELETE FROM jobs_fts WHERE rowid = old.rowid;
  INSERT INTO jobs_fts(rowid, title, description_text, company_name, requirements_json)
  VALUES (
    new.rowid,
    new.title,
    new.description_text,
    COALESCE((SELECT canonical_name FROM companies WHERE id = new.company_id), ''),
    new.requirements_json
  );
END;
