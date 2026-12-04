-- The Matches tab's read path: one page of stored fit results.
--
-- `matching.get_results` reads the dimension rows of every result on the page.
-- Without this index that read scanned every dimension row in the archive (181k
-- rows on a 30k catalogue, ~39 ms each), so a 250-row page spent ~10 s in
-- per-row scans and the Home refresh — which reads matches alongside five
-- other calls — timed out.  With it each read is a bounded index probe.
CREATE INDEX idx_match_dimensions_result
  ON matching_dimension_scores(matching_result_id);

-- The same page is ordered by fit.  Without this index the archive sort built
-- a temporary b-tree over every stored result on each visit; the index serves
-- the page's ORDER BY directly.
CREATE INDEX idx_match_results_rank
  ON matching_results(candidate_profile_id, fit_score DESC, evaluated_at DESC);
