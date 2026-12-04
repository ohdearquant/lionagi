# ADR-0144: Bounded session detail and separately loaded session statistics

- **Status**: Accepted (2026-12-04, #4849)
- **Kind**: Aspirational
- **Implementation-status**: partial: D1, D2 and the D5 gating tests (#4849), and D3's first step,
  where `inline` stays the default and Studio sends `deferred` (#4849). Remaining: D3's switch of
  the default to `deferred` in the next minor release, after every first-party caller sends an
  explicit `stats`; D4, which waits on ADR-0117; D5's tracked targets, not yet measured on the
  benchmark host
- **Area**: studio
- **Date**: 2026-11-29
- **Origin**: #3105
- **Relations**: extends ADR-0076 (the session detail route and its Amendment 1 live snapshot);
  keeps ADR-0081's rule that the session view shows full counts from `message_stats`, never the
  page length; leaves ADR-0135 (session and run listing) unchanged; its storage step (D4) is
  ADR-0117's normalized progression membership, not a separate table

## Context

`GET /api/sessions/{id}` returns a window of each branch's newest messages (200 by default, at
most 1,000), but its cost follows the branch's whole history. In `get_session`
(`lionhub/src/lionhub/serve/daemon/services/sessions.py`):

- each branch's progression collection is read and decoded into a Python list of every message id
  before the window is taken;
- `_fetch_role_counts` and `_fetch_message_bounds` run over that whole list. Each is one
  `json_each` statement, so the statement count is small, but the rows visited are every message
  the branch ever had;
- `_fetch_action_messages` already caps the action rows it hydrates
  (`MAX_HYDRATED_ACTION_MESSAGES` and the request's hydration budget), but its candidate scan still
  walks every id in chunks of 500, and `_fetch_action_file_paths` walks them again for `files`;
- a branch's `message_count` is the role aggregate and its `message_total` is the progression
  length. The two differ when a progression names pruned rows, and the code keeps them apart.

The issue measured a branch of 100,949 ids: 13.96 s and a peak RSS of 434.8 MB, up from 103.5 MB,
to return a 200-message page. A batched-lookup change brought that to 10.85 s, still proportional
to history. Those numbers are the issue's; this record does not repeat the measurement.

## Decision

### D1 — The detail response reads the window and per-branch metadata only

A detail request with `stats=deferred` reads, per branch: its branches row; the progression
length and the window's ids, both taken in SQL from the stored collection (`json_array_length`, and
`json_each` filtered to the window's positions or to the cursor anchor's position); the window's
message rows; and the next anchor. It builds no Python list of the whole progression, and no
statistics helper receives the full id list. `message_total`, ordering, `message_has_older`, the
opaque cursor and the ADR-0076 Amendment 1 snapshot ticket (progression id, length and anchor) keep
their meaning. The page and its cursor come from one read transaction, so a concurrent append is
neither skipped nor shown twice.

The deferred response carries no `message_stats`, `first_message_at`, `last_message_at`,
`tool_call_count`, `error_count`, `errors` or `files`. In their place it carries
`stats: {"state": "deferred", "href": "/api/sessions/{id}/stats"}`.

SQLite's JSON functions still parse the collection text, and a filtered `json_each` still visits
every entry before the filter drops it. Measured on SQLite 3.53.1, taking the last 200 ids of 1k,
10k and 100k collections executed 3,819, 30,818 and 300,818 VM instructions. The query shape is
`SELECT value FROM json_each(<collection>) WHERE key >= <length> - 200`: that statement alone, over
an in-memory collection of UUID strings on SQLite 3.54.0, takes 3,421, 30,421 and 300,421 virtual
machine steps (`.stats stmt` in the sqlite3 shell), three per entry plus a constant. D1 therefore
bounds the table rows read and the Python objects held; it does not bound the JSON entries visited
or the bytes parsed, which stay proportional to the progression. D5 measures both, and D4 is the
step that removes them.

### D2 — Exact statistics come from their own endpoint

`GET /api/sessions/{id}/stats` returns, per branch and for the session, every field the detail
response carries in `message_stats` and beside it today: `message_count` (the role aggregate),
`roles`, `message_total`, `first_message_at`, `last_message_at`, `tool_call_count`,
`error_count`, `errors` and `files`, from one read transaction, with its cost stated as
proportional to history. Studio requests it after the detail and shows those numbers as loading
until it answers. It never shows a page count in their place (ADR-0081). `/stats` is authorized
exactly as the detail route is for the same session.

The detail and the statistics are two read transactions, so the statistics can describe a later
state than the page. The statistics response carries, per branch, the progression id, the
progression length and the last id it was computed over, the same fields as the ADR-0076
Amendment 1 ticket, so a client can tell the two apart and never presents them as one state.

Today `tool_call_count` and `error_count` are counted over the hydrated action messages, which
`_fetch_action_messages` caps, so when `bounded` is true they are lower bounds
(`_branch_message_stats`). The statistics endpoint makes every scalar exact: `message_count`,
`roles`, `message_total`, the time bounds, `tool_call_count` and `error_count` are computed over
every action row, read in fixed-size chunks that are counted and released, never retained. The
`errors` and `files` lists stay samples under today's caps, with `bounded` and `files_bounded`
now describing only those lists.

Statistics are computed on request rather than kept as counters. Messages reach the store from
several writers (run persistence, the Claude Code mirror, imports) and leave it through pruning and
retention. A maintained projection has to be updated inside every one of those transactions or it
drifts, and it is trusted only with a reconciler and a recompute command beside it. Computing on
request keeps every field exact with no new table and no drift. Its cost is that the statistics
request stays proportional to history. A cache keyed by progression id, length and last id may be
added later; it changes no field's exactness.

### D3 — Compatibility

`stats` takes `inline` or `deferred`. For one minor release the default is `inline`, and the
response is exactly today's, including its lower-bound counts when `bounded` is true. As today,
an inline response sets `bounded` whenever the action cap dropped older action rows, the
hydration budget stopped short or a payload was withheld (`_fetch_action_messages`). Studio sends
`deferred` from the release that ships D1 and D2.

The next minor release makes `deferred` the default. That is a breaking change of the default
response: a client that sends no `stats` stops receiving `message_stats`, `first_message_at`,
`last_message_at`, `tool_call_count`, `error_count`, `errors` and `files` in the detail response.
The changelog of that release names it, and every first-party caller (Studio, the CLI) sends an
explicit `stats` value before that release. `inline` stays accepted after that, at today's cost.
No field silently becomes approximate in either mode, and the session view still shows full counts
(ADR-0081), because it reads them from the statistics endpoint.

### D4 — The storage step is ADR-0117

D1 leaves the window read proportional to history in JSON entries visited. That meets ADR-0117's
start trigger 2: a supported ordinal window read measured paying full-history cost on a progression
above 10,000 ids. The issue's 100,949-id measurement and the instruction counts above are
the evidence to record beside ADR-0117's population figures. Meeting the trigger starts ADR-0117's
rollout planning under its D5. It authorizes no cutover, which still needs ADR-0117's D3 to D6
gates and a decision on its Open item 1 (the rollback contract), with its chunked backfill and
versioned readers.

This record adds no table of its own. Once ADR-0117's relational membership is the reader
authority, the window read becomes a range read over it, and D1's response contract does not
change. Until then D1 runs on the JSON collection, and D5 says whether that meets the targets.

### D5 — Measurement and acceptance

A scale test on one-branch fixtures of 1k, 10k and 100k messages, with `stats=deferred` and
`message_limit=200`, reports table rows read, Python objects retained, JSON entries visited,
collection bytes parsed, statement count, elapsed time and peak RSS.

It accepts D1 when the following hold, and each of them can fail the change:

- table rows read and Python objects retained do not grow from 1k to 100k. JSON entries visited and
  bytes parsed are reported beside them, and they grow until ADR-0117 is the reader authority;
- a deferred request is not slower than an inline one at each fixture size;
- the contract tests under "Beside it" pass.

Tracked, not gating while D1 runs on the JSON collection: at 100k, warm p95 under 250 ms and the
request's RSS delta under 50 MB on the benchmark host, and a tenfold increase in history at most
doubling p95. They are reported with each measurement and recorded beside ADR-0117's population
figures, and they become gating when ADR-0117's membership is the reader authority. No target is
relaxed to pass.

Beside it:

- ordering, `message_has_older`, opaque cursors, multi-branch aggregation, pruned-message
  references, duplicate ids (at the window boundary and in a progression two branches share,
  extending `test_duplicate_and_pruned_members_preserve_exact_statistics` in
  `apps/studio/backend/tests/lionagi_studio_tests/server/test_session_stats_collection_json.py`)
  and the snapshot ticket keep their contract tests;
- a test wraps the statistics helpers and asserts that a deferred request never passes them the
  full id list;
- the statistics endpoint equals an inline detail of the same session whenever the inline response
  is not bounded, over fixtures that include pruned rows and duplicate ids;
- past the action cap, the endpoint's `tool_call_count` and `error_count` equal a count over every
  action row, while the inline values stay the lower bounds they are today;
- an append between the detail request and the statistics request gives a statistics length
  greater than the page ticket's length, and the client does not present the two as one state;
- a contract test pins the field set of each mode: an `inline` detail carries `message_stats`,
  `first_message_at`, `last_message_at`, `tool_call_count`, `error_count`, `errors` and `files`,
  and a `deferred` detail carries none of them and carries `stats` in their place;
- a caller refused on the detail route for a session is refused on `/stats` for the same session.

## Consequences

- The first render of a long session costs its window, not its history.
- Opening a session becomes two requests, and its statistics arrive after its messages.
- The statistics request stays proportional to history, and past the action cap it reads more
  than today because its counts become exact. It is off the first render, not cheaper.
- No new table, migration or writer obligation in this record; the storage change is ADR-0117's.

## Alternatives considered

### Write-maintained counters

They would make statistics cheap to read. They lost because every writer and every prune path must
update them in the same transaction, and a missed path makes a count wrong without any error. The
issue itself names that risk and the reconciliation it would need.

### Keep statistics inline and only reduce queries

The issue measured this: fewer statements over the same id list took 10.85 s on 100k ids. The work
stays proportional to history.

### Drop exact statistics from detail without a transition

ADR-0081 requires full counts, and existing clients read them from detail. D3 moves them with a
release of overlap instead.

## Non-goals

- Changing how the message page renders.
- Client-side signal retention.
- Counting a lower statement count as success while ids read and bytes parsed stay proportional
  to history.
