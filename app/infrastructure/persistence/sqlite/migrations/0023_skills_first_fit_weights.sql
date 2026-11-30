-- Persist the constraint-first fit model.
--
-- The previous model let location carry a normal weight, so a saved profile
-- could make relocation 53% of the score.  Location is now an eligibility gate
-- with weight zero.  Rewrite legacy configurations in place instead of only
-- normalizing them on read, and also repair incomplete/corrupt weight sets so
-- every later reader sees the same five tradeable dimensions.
--
-- A current five-dimension configuration is left untouched, including a user's
-- custom relative weights.  Only rows with a non-zero/missing location term or
-- a missing tradeable dimension are reset.

UPDATE scoring_configurations
SET weights_json =
      '{"skills_resume": 0.6, "experience_seniority": 0.15, "responsibilities": 0.05, "location_workplace": 0.0, "compensation": 0.05, "freshness": 0.15}',
    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
WHERE NOT json_valid(weights_json)
   OR json_extract(weights_json, '$.location_workplace') IS NULL
   OR json_extract(weights_json, '$.location_workplace') != 0
   OR json_extract(weights_json, '$.skills_resume') IS NULL
   OR json_extract(weights_json, '$.experience_seniority') IS NULL
   OR json_extract(weights_json, '$.responsibilities') IS NULL
   OR json_extract(weights_json, '$.compensation') IS NULL
   OR json_extract(weights_json, '$.freshness') IS NULL;

-- Cached results are derived data from an incompatible model and would
-- otherwise expose the old location-weighted dimensions in the UI, saved-job
-- ordering and outcome summaries.  Clear them all; the next matching run
-- recreates them under the current model.  Dimension scores and explanations
-- cascade from this delete.
DELETE FROM matching_results;
