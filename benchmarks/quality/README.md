# Offline accuracy gold corpus (Phase 0)

Two corpora share one harness:

- `archive/` — gold records taken from **real records in this install** (postings
  and resume versions). Their metrics are the committed `baseline.json` and the
  CI gate.
- `fixture/` — the small authored corpus kept as the fast CI path, with its own
  `fixture/baseline.json`.

| Path | Records | Labelled |
| --- | --- | --- |
| `archive/postings.json` | 100 postings | required/preferred skills a reader takes from the posting text |
| `archive/resumes.json` | 2 resume versions | skills, titles, years, preferences |
| `archive/pairs.json` | 200 pairs (2 × 100) | graded relevance 2/1/0 |
| `archive/queries.json` | 40 queries | relevant real postings |
| `fixture/*.json` | 100/8/200/40 | the authored corpus |
| `baseline.json` / `fixture/baseline.json` | 1 metrics object each | `--check` compares against it |

## Provenance and row ids

Every archive record carries its source:

- postings: `source.table = "jobs"`, `source.rowid` (SQLite rowid) and
  `source.row_id` (the job's public id, e.g. `job_03bc21890417`);
- resumes: `source.table = "resume_versions"`, `source.row_id` (`rv_…`), the
  version label and the `candidate_profiles` id.

The archive at this install held **30,206 postings** and **2 resume versions of
one candidate profile** when the corpus was taken, read through
`mode=ro` with no migration or write. The 100 postings were chosen
deterministically: 70 from the postings whose text names at least two taxonomy
terms (id-ordered, every `len//70`-th) and 30 from the rest (id-ordered, every
`len//30`-th). Re-running the selection against the same archive produces the
same rows; the committed records hold the text, so nothing depends on the
archive to score.

Because the archive only has **two resume versions**, `pairs.json` is the full
2 × 100 cross product — the target of ~200 pairs is met by the archive's own
resume count, not by invented profiles.

## The labelling rubric

- **Posting skills.** An AI review read each posting's title and requirement
  text and recorded the taxonomy skills the text states as required or
  preferred (`[]` when it states none). The labels were not produced by the
  extractor, the matcher or the evaluator. 57 of 100 postings state at least
  one required skill.
- **Pairs.** The documented `label_rule` is applied mechanically to the
  reviewed skill sets: `2` when at least 70% of the required skills are
  present, `1` at 30% required coverage or ≥50% preferred overlap, else `0`.
- **Queries.** A skill query is relevant to the postings whose reviewed labels
  name that skill; a role query is relevant to postings whose title names the
  role. The test asserts the query term is visible in the posting text.
- **Unjudged, not negative.** Matching scores only pairs that have a label.

## Redaction policy

Postings are public job ads, so their text is kept; only email addresses,
links and phone numbers inside them are masked as `[redacted-email]`,
`[redacted-link]`, `[redacted-phone]`.

Resume records are the user's own data. Each resume record lists its
`redactions`, and the text has the candidate **name**, **email**, **phone**,
**links**, **exact home location and ZIP** replaced with
`[redacted-name]`, `[redacted-email]`, `[redacted-phone]`, `[redacted-link]`,
`[redacted-home-location]`, `[redacted-zip]`. Employer work-history names are
kept as ordinary public work history; no employer-internal notes are included.

## Honest limitations

- The labels were applied by **AI review of the text**, not by the archive's
  owner. They are a careful reading, not a human-annotator gold standard.
- The archive only holds one candidate's two resume versions, so the matching
  gold has few genuinely relevant pairs (4 graded `2`); the fit histogram and
  NDCG are dominated by non-relevant pairs. That is the archive's reality.
- The archive's stored `requirements_json` mixes analysis versions; `--archive`
  reports the stored figure, the current extractor over **all** stored postings,
  and the per-version breakdown side by side instead of substituting a sample.
- The fixture is authored for this project and only keeps CI fast; it is not
  evidence about real postings.

## Running

```bash
python scripts/eval_quality.py                     # archive-grounded metrics
python scripts/eval_quality.py --write-baseline     # rewrite baseline.json
python scripts/eval_quality.py --check             # CI regression gate
python scripts/eval_quality.py --gold fixture --check
python scripts/eval_quality.py --archive --data-dir "$APPDATA/com.jobsignal.desktop/worker"
```

`--archive` opens `lodestar.sqlite` read-only (`mode=ro`), never migrates or
writes, and adds the archive-wide coverage (stored and current-extractor over
all postings, with versions), fit histogram, dimension availability/coverage
and stored reason-code counts.

## The regression gate

`--check` fails when a metric in `CORE` (matching NDCG@10, precision@3,
recall@20, skill F1, search MRR@10 and NDCG@10) is missing or more than
`TOLERANCE = 0.02` below the committed baseline. It is a regression gate, not
a quality floor. CI runs `python scripts/eval_quality.py --check` (archive
gold) on every push.

## Taxonomy (`data/taxonomy/v2.json`)

The analyzer is driven by the in-house taxonomy, not a vendor list:

- **Count**: grew from 28 skills (v1) to **737 skills** in `taxonomy.v2.5`. Nothing
  was imported from an external licensed source; every entry was written from the
  repo's own data (posting text, the keyword tables, the ATS vocabulary already
  in `app/domain/services`).
- **Per skill**: canonical name, category (language, data, healthcare, trades,
  logistics, productivity, admin, …), aliases/synonyms, and `implications`
  (e.g. Epic implies EHR) where one tool names another. `match_canonical` decides
  whether the display name itself is matchable, so an ambiguous word such as
  "Go" is only reached through explicit aliases.
- **Matching**: the normalizer resolves multi-word names, version suffixes
  ("Go 1.21", "C++", "Node.js", "PostgreSQL") and aliases before comparison,
  and both the posting side and the user/override side run the same
  canonicalizer, so "React.js" meets "React".
- **Version**: `taxonomy.v2.7`, referenced by keyword revisions
  (`job_keywords.taxonomy_version`) and by `REQUIREMENTS_VERSION =
  requirements.v12`.
- **v2.7 disambiguation**: the generic role phrase "administrative support"
  was removed (it fired on prose such as "staffing coordination or
  administrative support") and the bare `excel` alias is now a
  context-guarded alias in `KeywordExtractor.mentions_with_spans`
  (`_is_prose_excel`): only the bare word is guarded, and it counts only when
  its sentence states an explicit spreadsheet capability (spreadsheet, pivot
  table, VLOOKUP, formulas, workbook, Google Sheets, MS Office, data entry).
  It therefore stays off for the verb ("you will excel in a fast-paced
  environment") and for a generic office-suite list ("Word, Outlook, and
  Excel"), while qualified aliases (`ms excel`, `excel spreadsheets`,
  `advanced excel`) still match on their own. Measured on the unchanged
  archive-gold labels: P/R/F1 goes 0.3711/0.36/0.3655 (v2.5, ungated bare
  alias) → 0.3750/0.36/0.3673 (v2.7) — the gain is one avoided false
  positive (`job_7e532b445950`, "Word, Outlook, and Excel"), not a label
  change. The archive backfill is then re-run so stored revisions carry the
  new taxonomy version. Alias fixes that change extraction need a version
  bump and a resumable `scripts/backfill_quality_corpus.py` pass so no row is
  silently left on an older taxonomy.

