# ADR-0019: catalogue vs. working set, and one writer behind a pool

## Status

Accepted.

## Context

Three failures showed up together on a real install (58,870 seed boards, 623
crawl runs, 82 MB database, 32 MB WAL):

1. **`database is locked` on every crawl.** 81 `crawl.failed`, 41
   `discovery.crawl_outcome_failed`, plus the tiering and intelligence passes —
   every failure was the lock, never HTTP or parsing. A new aiosqlite
   connection was opened for each unit of work (3–5 per posting), 400 crawls
   gathered at once, tiering updated 2,000 rows inside one transaction, a
   matching run kept 200 jobs in another, and every connector call wrote a
   plugin-health row, so writers outlasted `busy_timeout` and gave up.
2. **The whole catalogue on every tick.** `_due_sources()`, `status()` and
   `sources.list()` rebuilt all 58,870 `SourceConfig` objects; `is_due()`
   re-read a growing `GROUP BY` once per scheduled board, and 2,000 boards were
   scheduled. `SELECT * FROM sources` alone took 294 ms warm.
3. **The catalogue treated as a to-do list.** Every seed board was "pending its
   first crawl", so `phase` stayed `first_run`, the UI polled every two
   seconds forever, and the drain crawled arbitrary boards ahead of the ones
   the user cared about.

## Decision

### Registry reads stay in SQL

`due_page(limit)`, `latest_start(source_id)`, `counts()`, `active_started()`,
`page(limit)` and `identities()` answer each question with one indexed query,
ordered in SQL (stalest first for due boards, manual-first for the Sources
screen). `is_due(source)` uses the already-loaded board and one indexed lookup
instead of re-reading the registry. The status readout caches totals for five
seconds: it is a dashboard number, and polling it every two seconds must not
cost a 59k-row scan.

### Two roles for a source

- `sources.catalog = 1` — **catalogue**: reference data. Registered, searchable,
  harvestable through the index funnel (ADR-0006), never scheduled.
- `sources.catalog = 0` — **working set**: what the drain crawls. Manual boards
  join immediately; activation promotes the largest observed-hiring boards up
  to `discovery.active_working_set` (default 2,000). Live discovery adds boards
  only while there is room.

Migration `0020_source_catalog.sql` converts an existing install in place:
boards carrying a probe status become `discovered`, all discovered boards
become catalogue, and the top 2,000 hiring boards become the working set. No
row is deleted, and `catalog = 0` on every row restores the old behaviour.

### One writer, four readers

`SqliteConnections` keeps five pooled connections. A unit of work leases one;
its first write statement takes a fair `asyncio.Lock` and issues
`BEGIN IMMEDIATE`; the lock is released when the unit of work exits. Reads
never queue behind a write. `busy_timeout` remains as a backstop, not as the
plan. Writes are shorter: matching commits every 25 jobs, tiering saves the
batch with one `executemany`, plugin health is debounced for two seconds and
flushed as one statement, discovery state is saved once per pass, and a passive
WAL checkpoint runs every 15 minutes. One worker per data directory is enforced
with an OS advisory lock (exit code 3).

## Alternatives considered

- **Raise `busy_timeout` / retry harder.** It converts contention into latency:
  the UI still waits for the same lock, just longer. Rejected.
- **Raise the crawl gate.** More writers on the same lock makes the failure
  more likely, and ADR-0006 bounds the crawl on purpose. Rejected.
- **A separate thread or process per writer.** SQLite allows exactly one, so
  this only moves the queue. Rejected.
- **Drop the seed.** The catalogue is the product's coverage; it just is not a
  crawl queue. Rejected.

## Consequences

- Status, due selection and the Sources page stay flat as the catalogue grows
  (the gates are pinned in `tests/integration/test_worker_contention.py`).
- Progress reads "N of M active boards" and the phase settles, so the UI stops
  polling forever.
- `crawl_runs` still records every attempt; `not_seen` detection is unaffected
  for boards that are actually crawled.
- Coverage for the catalogue tail comes from the index funnel, not from a
  multi-year background crawl — the trade-off ADR-0006 already made explicit.
- A crash between a write and its commit loses only that unit of work; matching
  is idempotent per `input_hash`, and crawl runs are recorded at start.
