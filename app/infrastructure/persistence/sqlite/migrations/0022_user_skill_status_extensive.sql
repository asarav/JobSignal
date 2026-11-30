-- The profile offers a fifth answer, "extensive_experience" (expert), and
-- matching scores it above "have_experience".  Migration 0005 froze the CHECK
-- to four values, so choosing it failed with a constraint error.
--
-- SQLite cannot alter a CHECK, so rebuild the table with the full set and copy
-- every stored answer across unchanged.
CREATE TABLE user_skill_status_new (
  candidate_profile_id TEXT NOT NULL REFERENCES candidate_profiles(id),
  keyword_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('extensive_experience','have_experience','learning','no_experience','not_relevant')),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (candidate_profile_id, keyword_id)
) STRICT;

INSERT INTO user_skill_status_new(candidate_profile_id, keyword_id, status, updated_at)
SELECT candidate_profile_id, keyword_id, status, updated_at
FROM user_skill_status;

DROP TABLE user_skill_status;

ALTER TABLE user_skill_status_new RENAME TO user_skill_status;
