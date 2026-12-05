# ADR-0080: Studio six-space cockpit information architecture

- **Status**: Accepted; Amendment 1 (2026-12-01) Accepted, Library part withdrawn by Amendment 2;
  Amendment 2 (2026-12-02) Accepted
- **Kind**: Retrospective
- **Area**: studio
- **Date**: 2026-07-09
- **Relations**: supersedes v0-0015, v0-0031, v0-0032, v0-0093

## Amendment 2 (2026-12-02): the engine kind leaves Library

**Status: Accepted (2026-12-02).** Library no longer has an engine kind. The Engine tab, its
blueprint view and the preset form are removed from Studio, and `/engines` redirects to
`/library`, whose kinds are agent, workflow, playbook, skill, plugin, MCP server and hooks. This
withdraws what Amendment 1 gave Library: browsing blueprints in E1, creating, editing and
deleting presets there, and the preset detail with its five newest sessions in E2. An engine
runs from `li engine run`. The backend keeps the engine catalog routes, the engine definition
store and the `sessions.engine_preset_id` column with its index, so a store at schema version 10
or later is unchanged and nothing migrates, and E3 still describes how a Studio engine launch
records that column. Removing them is a separate decision. D3 is amended in one place: its list of
Library kinds no longer includes engine, and `/engines` redirects to `/library` with no kind. D1,
D2 and D4 to D6 are unchanged. What would
falsify this amendment: a Studio view that lists blueprints or presets, or a Library tab for the
engine kind.

## Amendment 1 (2026-12-01) — engine blueprints, presets and preset history

**Status: Accepted (2026-12-01); its Library part is withdrawn by Amendment 2.** Origin: #3115. This amendment decides how the engine kind
in Library (D3) is split, what history a preset shows, and where that history is recorded. D1
to D6 are otherwise unchanged.

### E1 — a blueprint and a preset are different objects

- A blueprint is a registered engine kind as the code defines it: its input, the options a
  preset may set with their bounds, and its reviewed topology. The topology and its SHA-256
  version come from one packaged resource,
  `apps/studio/backend/src/lionagi_studio/engine_topologies.json`, which the backend serves
  (`apps/studio/backend/src/lionagi_studio/services/engine_defs.py::engine_catalog_blueprints`)
  and the frontend build embeds. Studio cannot change a blueprint; a change to one is a code
  change.
- A preset is a saved, editable launch form: a row in the engine definition store (ADR-0073,
  "Engine definitions are a separate store") that names a blueprint by its kind and holds the
  model, budgets and option values for a launch. A preset holds no topology of its own.
- D3 reads "browse and inspect" for Library. For the engine kind, Library also creates, edits
  and deletes presets: a preset is a form with no canvas, and D3 keeps canvas authoring in
  Designer. Both objects stay under the one engine kind, so no space is added.

What would falsify E1: a preset that stores or overrides a topology, or a Studio path that
changes a blueprint's options or topology without a code change.

### E2 — a preset shows its five newest sessions

The preset detail reads the five newest sessions launched from that preset, ordered by
`created_at` and then `id`, both descending, in one bounded index seek
(`lionhub/src/lionhub/state/db.py::_recent_engine_preset_sessions`). A store whose recorded
schema version is below 10 never recorded the association, so the read returns an empty list
rather than a guess. Sessions created before a store reached version 10 are not backfilled and
have no preset history entry.

What would falsify E2: a preset detail that lists a session its preset did not launch, lists
more than five, or shows any history from a store recorded below version 10.

### E3 — the association is a column on sessions

`sessions.engine_preset_id` is a nullable text column with the partial index
`idx_sessions_engine_preset_recent` on (`engine_preset_id`, `created_at` DESC, `id` DESC) where
the column is not null (`lionhub/src/lionhub/state/schema.sql`). It is written once, in the
transaction that creates the session, and only for an engine session whose invocation is a
Studio engine launch (`launch:engine` from `studio_launch`). The value is the preset id that
launch resolved before it spawned
(`lionhub/src/lionhub/state/db.py::StateDB._create_session_in_tx`). Child sessions and every
other launch leave it null. Because the value is the immutable id, renaming a preset keeps its
history.

A join through launch invocations was not chosen. The preset id is inside the invocation's
`node_metadata` JSON, so reading the five newest through it needs either a scan of engine
invocations or an expression index on a JSON path. A plain column takes one index that both
backends declare from the same schema definition
(`lionhub/src/lionhub/state/schema_meta.py`). The cost is one column on `sessions` and the
schema version step from 9 to 10, applied to an existing store with `li state migrate`.

What would falsify E3: a query plan for the E2 read that does not use the index, a session
whose `engine_preset_id` changes after it is created, or a session other than a Studio engine
launch's engine session with the column set.

## Context

Studio accumulated one route per backend entity. A later design compressed those routes
into three broad surfaces, but delivery acceptance restored a six-space cockpit organized
around operator intent. The amendment to v0-0093 is the last accepted IA decision and
explicitly supersedes its original three-route contract. This ADR carries that accepted
baseline forward while documenting that the checked-in shell has not restored every part.

The decision answers six concrete problems.

**P1 — Storage nouns are not an operator mental model.** Runs, invocations, shows,
schedules, playbooks, skills, plugins, engines, projects, and maintenance each acquired
routes even when they answered the same operator question. Navigation made the operator
reassemble “what needs attention,” “what ran,” and “what can run” from tables.

**P2 — Live attention and durable history are different work modes.** Compressing both
into one Operations surface made current intervention and retrospective inspection compete
for layout and filters. Acceptance therefore split Mission Control from History while
keeping one status and execution model underneath.

**P3 — Canvas authoring needs a first-class room.** Treating workflow design as a small
Library detail understates its spatial and editing needs. Designer is a peer space, not a
modal or catalog subtype.

**P4 — Schedule definition and firing health are operated together.** Folding schedules
into Library separates configuration from whether it will fire, while folding them into
History treats a control object as a past event. Acceptance kept one dedicated Schedules
space.

**P5 — Deep links outlive route implementations.** Existing URLs for runs, invocations,
shows, kanban, playbooks, and admin remain inbound contracts. Removing pages must not turn
bookmarks into ambiguous 404s or preserve an entire second IA.

**P6 — The checked-in rail and the accepted baseline disagree.** `IconRail.tsx` currently
shows Mission Control, Library, Schedules, and System; shortcuts map 1–3 and 5; Fleet is a
separate `/fleet` route/tab; no `/designer` or `/history` route file exists. Treating this
intermediate state as a third accepted taxonomy would reintroduce the ambiguity this ADR
eliminates.

| Concern | Decision |
|---|---|
| Top-level taxonomy | D1: Use exactly six peer cockpit spaces with shortcuts 1 through 6. |
| Execution ownership | D2: Separate live Mission Control/Fleet from canonical History while sharing execution semantics. |
| Definition ownership | D3: Give Designer, Library, and Schedules distinct responsibilities. |
| Project scope and detail | D4: Apply one project lens and keep selection/filter state URL-addressable. |
| Compatibility | D5: Redirect retired entity URLs into one owning cockpit space and remove duplicate implementations after parity. |
| Source drift | D6: Treat the current four-destination rail as incomplete restoration, not a competing decision. |

Out of scope:

- The exact unified execution/adaptation model is specified by ADR-0081.
- The daemon route, auth, and SSE boundary is ADR-0076.
- Component library and frontend deployment choices are ADR-0079.
- Leo is not declared shipped by this ADR. Its persistent command protocol is ADR-0083.
- Backend database nouns may remain for storage and joins; this ADR governs public
  navigation and product labels.

## Decision

### D1 — Exactly six peer cockpit spaces

The accepted public registry is:

```typescript
type CockpitSpaceId =
  | "mission"
  | "designer"
  | "library"
  | "history"
  | "schedules"
  | "system";

interface CockpitSpace {
  id: CockpitSpaceId;
  route: "/" | "/designer" | "/library" | "/history" | "/schedules" | "/system";
  shortcut: 1 | 2 | 3 | 4 | 5 | 6;
  scope: "project" | "machine";
}
```

Its values are normative:

| Space | Route | Shortcut | Scope | Responsibility |
|---|---|---:|---|---|
| Mission Control | `/` | ⌘/Ctrl-1 | project | Current attention, live board, and Fleet sub-view |
| Designer | `/designer` | ⌘/Ctrl-2 | project | Workflow and execution-plan canvas authoring |
| Library | `/library` | ⌘/Ctrl-3 | project/global catalog | Definitions and capability catalog |
| History | `/history` | ⌘/Ctrl-4 | project | Unified execution timeline and detail |
| Schedules | `/schedules` | ⌘/Ctrl-5 | project | Schedule definitions and firing health |
| System | `/system` | ⌘/Ctrl-6 | machine | Health, maintenance, and project inventory |

Exact semantics:

- The rail contains six peer navigation targets. Fleet is not a seventh peer.
- The shortcut requires Meta or Control plus the digit; it navigates to the registry route
  and prevents the browser default.
- The visible label, command-palette destination, shortcut, route, and operator-command
  vocabulary derive from one typed registry. Copying string sets is implementation drift.
- System remains visually allowed in a lower rail cluster, but its location does not change
  peer status or shortcut 6.
- Unknown space ids are rejected. They do not fall back to Mission Control.
- Missing route implementations are defects against this accepted registry, not permission
  to omit registry entries.

Why this way: six spaces preserve the accepted separation between attention, design,
catalog, record, automation, and machine maintenance. The taxonomy describes operator
intent rather than StateDB tables.

### D2 — Mission Control/Fleet and History have distinct roles

Mission Control answers “what needs attention now.” History answers “what happened and
why.” Both consume the execution workspace contract in ADR-0081.

The route roles are:

```text
/                  Mission Control default attention view
/fleet             Mission Control sub-view for live operational projection
/history            canonical execution record and master-detail owner
```

Exact semantics:

- Fleet is selectable as a Mission Control tab/sub-view at `/fleet`; its separate path is
  addressability, not peer-space status.
- Mission Control may show recent or failed executions as attention cards, but full
  historical filtering and detail ownership live in History.
- History unifies sessions/runs, schedule firings, script/show executions, and their
  internal invocation joins. These backend nouns do not regain peer rail pages.
- “Invocation” is not a user-facing kind, tab, filter, or rail label. It remains an internal
  correlation record.
- One status oracle supplies Mission Control, Fleet, and History. A dead process cannot
  appear healthy merely because its database row says `running`; spent one-shot schedules
  cannot appear active.
- Detail presentation is master-detail and does not unload the owning list. The selection is
  reconstructible from the URL.
- Empty live work produces an inviting zero state, not a fallback navigation into History.

This separation reverses the earlier three-route design's rejection of a home/attention
surface. The later acceptance is controlling under the last-in-time canon.

### D3 — Designer, Library, and Schedules are separate workspaces

The three definition/control spaces have non-overlapping primary responsibilities:

```text
Designer   author and validate visual workflow/execution-plan graphs
Library    browse and inspect agents, workflows, playbooks, skills, plugins, engines
Schedules  configure cadence/action and inspect next/last firing health
```

Exact semantics:

- Designer owns canvas authoring. Library may link to a workflow definition or summary but
  does not host a second full canvas implementation.
- Library owns the capability catalog. Current Library kinds may include agent, workflow,
  playbook, skill, plugin, and engine; adding a kind does not add a peer rail space.
- Schedules owns both definition mutation and health because operators use them together.
  Schedule firing execution detail links into History rather than duplicating History.
- Public terminology remains “playbook” where the checked-in product uses it (ADR-0079);
  this ADR does not revive invocation as a product noun.
- System owns maintenance and project inventory. Destructive operations remain separated
  from ordinary workspaces and require their own confirmation contract.

### D4 — One project lens and URL-addressable detail

The global lens applies to Mission Control, Designer, Library, History, and Schedules where
the underlying object can be project-scoped. System is machine-scoped.

The minimum URL-state contract is:

```typescript
interface CockpitLocationState {
  project?: string;
  selected?: string;
  status?: string | string[];
  q?: string;
  view?: string;
  cursor?: string;
}
```

Each space may publish additional typed search fields, but `project` and detail selection
must mean one thing across scoped spaces.

Exact semantics:

- Changing project re-runs the current space query. If selected detail belongs outside the
  new project, selection is explicitly cleared with a replace-navigation; it is never left
  showing cross-project data under the new lens.
- A deep link restores space, project, filters, and selected entity without dependence on
  prior in-memory React state.
- Empty or invalid search values are normalized by the route validator.
- System ignores project scope rather than showing a filtered machine-health view.
- Project-global Library objects remain visible with an explicit global label; they are not
  silently assigned to the selected project.
- Changing a presentation pane does not discard filters or selection unless its route
  contract says that selection is incompatible.

### D5 — Redirect-only compatibility with one implementation owner

Accepted compatibility destinations are:

```text
/runs[/<id>]          → /history with run selection
/invocations[/<id>]   → /history without exposing the invocation noun
/shows[/<topic>]      → /history with script/show selection
/kanban               → /fleet
/playbooks[...]       → /library with playbook/workflow selection
/skills|/plugins|/engines → /library with the matching kind
/admin[...]           → /system
```

The exact query key can evolve through an explicit route migration, but the owning space
and the absence of duplicate feature logic are invariant.

Exact semantics:

- A retired URL validates and sanitizes its incoming search before redirecting.
- Detail redirects preserve stable ids and project/filter context when representable.
- Redirect errors show an actionable route error; they do not silently land on an unrelated
  home view.
- Redirect shims remain permanent compatibility code after old page components are deleted.
- Old components are removed only after target-space parity covers the old task and a deep-
  link test passes.
- Adding new behavior to a retired route is prohibited; behavior belongs to its cockpit
  owner.

### D6 — Current shell differences are a delta, not a new taxonomy

The checked-in source contract at the date of this ADR is:

```typescript
// apps/studio/frontend/src/components/shell/IconRail.tsx
const SPACES = [
  { id: "home", href: "/", key: 1 },
  { id: "library", href: "/library", key: 2 },
  { id: "schedules", href: "/schedules", key: 3 },
];
const SYSTEM_SPACE = { id: "system", href: "/system", key: 5 };

// key handler accepts only 1..5, maps 5 to System, otherwise SPACES[n - 1]
```

The command registry adds Fleet as a separate navigation command. `routes/index.tsx`
renders Mission Control with Overview and Fleet tabs; `routes/fleet.tsx` implements the
Fleet path. There are no `routes/designer*` or `routes/history*` files.

The exact drift is therefore:

| Accepted contract | Checked-in source | Interpretation |
|---|---|---|
| six entries, shortcuts 1–6 | four visible entries; keys 1,2,3,5 | incomplete restoration |
| Designer `/designer` | absent | missing accepted space |
| History `/history` | absent | missing canonical record owner |
| Library key 3 | key 2 | shortcut drift |
| Schedules key 5 | key 3 | shortcut drift |
| System key 6 | key 5 | shortcut drift |
| Fleet Mission sub-view | `/fleet` tab plus separate command | partially aligned, not a seventh accepted space |

This ADR intentionally records both the accepted decision and present code. It does not
blur the gap into an aspirational redesign: the accepted IA is retrospective corpus truth,
and the table is the current-vs-ideal delta requiring implementation restoration.

### Proposed D2 amendment for the Attention, Mission and Fleet snapshot

**Proposed, unsigned.** This amendment addresses #2979 and #3065. D2 continues to describe the
accepted separation of live work and History. The following read contract awaits approval and
implementation.

Today `useLiveBoard` polls five endpoints independently. It requests the first 200 runs and 100
invocations and may retain older auxiliary inputs after a failed poll. Fleet requests the first 200
of each. Historical rows can fill those pages ahead of active work. `buildAttentionItems` derives
reasons in the browser and joins dispositions written by the server. These are source limits
observed at v1.1.0. The number of affected live deployments has not been measured.

**Ownership and capture.** The server produces one Attention queue and the active run and invocation
projections for Mission and Fleet. An HTTP read exposes the queue, reasons, counts and completeness
to non-browser clients. All surfaces can request the projections by `snapshot_version`. For one
capture, select qualifying states before pagination and read all five logical sources’ database
facts, relevant joins and counts using the same connection and `StateDB.read_snapshot()`
transaction. Use snapshot-aware readers directly. Existing independently opened HTTP/list helpers
and read-time schema initialization cannot provide this guarantee. Read the server clock once as
`now_sec` and pass it into every failure-window, expiry, activity and age calculation. A client may
animate elapsed time locally until refresh. Queue membership, reasons and counts change only with a
new capture.

| Logical source | Membership and compatibility |
|---|---|
| Runs | Read session-backed run rows for the active status projection and Attention candidates, including recent failures. Preserve the display-status oracle, housekeeping exclusions and health precedence. A running row alone does not prove a healthy process. |
| Invocations | Read active statuses for the live views and recent failures or legacy gate statuses for Attention. Preserve invocation-to-run links and directly owned runs. Compute scoped Fleet groups from all qualifying children before selecting a result page. |
| Schedules | Evaluate enabled definitions with their persisted run evidence. Admit streaks of at least three consecutive failures. |
| Dispositions | Read live disposition rows in the capture transaction, including revision and recorded source status. Apply expiry at `now_sec` and join them to the independently derived item. A disposition cannot create a queue item. |
| Gated plays | Read stored plays and shows in the transaction. Combine them with the separately identified live show-file observation below. Preserve failed gates, explicit attention opt-in for passed gates, and the distinction between an unavailable live state and an observed gate. |

Preserve the stable `run:<id>`, `inv:<id>`, `sched:<id>` and shipped `play:<topic>:<name>` keys.
Each item carries its reason and status. For recent failures use the existing inclusive 24-hour
window against the end time, falling back to the start time. Gate acknowledgement discharges the
gate. Legacy resolved, expected or snoozed values cannot hide a genuine gate. For other reasons,
acknowledge keeps the item visible and marks it seen, while a current resolved, expected or snoozed
disposition discharges it. Omit expired dispositions. A missing source item or mismatched recorded
status makes a disposition stale for this projection; ignore it when deriving visibility or counts
and preserve its write history. Preserve the present reason order (streak, gated, stuck, failed,
stale) and recency order; use the stable item ID as the final tie-breaker.

**Named observation exceptions.** Live show metadata and verdict files can add a disk-only play or
supersede an imported play. The host process/artifact observation used by the run-health oracle can
change independently of SQL. Treat these as `show_files` and `run_health_observations`, with their
own completeness rows in addition to the five logical rows. Freeze the observations used, including
unavailable states, with the same version as the database facts. Never probe again for a subsequent
page of that version. Attribute an incomplete exception to its dependent logical source and the
response. A database-only capture must not certify filesystem coverage, and unavailable liveness
must not be reported as known healthy. Any further source outside the transaction requires a named
exception and its own completeness row before use.

**Paging and completeness.** Return an opaque `snapshot_version`, `now_sec`, the requested
projection's page and next cursor, exact versioned aggregate counts where established, and a source
inventory. Every source row contains `{source, complete, returned, total}`. Here `returned` counts
distinct qualifying source records available to the projection before output pagination; `total`
counts all qualifying records of that source in the same scope. An ordinary output page is a slice
of the assembled projection and has its own returned/total and next cursor. A result page of 50 from
250 can have complete inputs. If a source cap provided only 200 of 250, that source and the whole
response have `complete=false`, with the 50 omitted identified separately from remaining output
pages. An unreadable external population may report `total=null` with a named unavailability reason.
Display that exception’s coverage as unknown. If an exception prevents establishing the exact active
total and the omitted items cannot be reached, refuse the affected live projection as
`snapshot_source_unavailable` and name the source. Keep the prior identifiable version visibly stale
if available.

Fleet and Mission use active-run and active-invocation totals from the same version and filter
scope, independent of which page is visible. A linked run and invocation retain their own kind
counts. Grouped work uses the actual parent-child relationship; show the unit of any combined count.
Active Attention, discharged Attention and unseen counts come from the derived result after
disposition evaluation. A source failure may preserve the previous whole capture visibly marked
stale. Mixing a new run page with an old disposition or play page cannot produce a current capture.

A cursor binds its version, ordered position, projection and filter scope. Serve continuation from
the same immutable result, retaining its server clock and all source classifications. Refuse a
different or unavailable version with the named error `snapshot_version_mismatch`; the client must
request a fresh capture. The next capture may reflect a new commit, an expired disposition or a
changed live observation. Retention and storage for captures are implementation choices. History
retains its existing next-page contract.

**Acceptance.** Seed 250 active runs linked one-to-one to 250 active invocations, plus newer
irrelevant rows. With a 1440×900 viewport, observe Mission, Fleet and Attention for 60 seconds each.
Record source truth, versions, cursors, requests, response sizes, IDs and visible counts. Both live
views must make every active entity reachable across result pages, or identify the exact known
omission at that version. Exercise an input cap separately from an output page. Interleave a writer
between source reads, change a gate file between pages and cross the 24-hour and disposition-expiry
boundaries. The old version must remain coherent or return its named refusal. Include missing
inputs, a stale disposition, equal sort keys and a scoped invocation with a child beyond the first
page. Check that an unmodified History user can still follow its existing next page.

The baseline is in [the live-board fetch](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/apps/studio/frontend/src/components/mission/useLiveBoard.ts#L97), [the current queue rules](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/apps/studio/frontend/src/components/mission/boardReducer.ts#L160), [Fleet grouping](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/apps/studio/frontend/src/components/fleet/fleetReducer.ts#L166), [gated plays](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/apps/studio/backend/src/lionagi_studio/services/shows.py#L403), [dispositions](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/apps/studio/backend/src/lionagi_studio/services/attention.py#L297) and [the transaction primitive](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/lionhub/src/lionhub/state/db.py#L1702). ADR-0079 D4 continues to own frontend data presentation and transport.


## Consequences

- The rail communicates one stable model: attend, design, browse, inspect history, operate
  schedules, and maintain the machine.
- Mission Control and History can evolve independently while sharing status, identity,
  project, and detail adapters.
- Designer receives enough space for canvas work; Schedules keeps configuration and firing
  health together.
- Route consolidation has a parity cost. A redirect cannot land until the target owns the
  old task, and old implementation files cannot become permanent shadows.
- Current source does not meet D1. Contributors must consult the drift table rather than
  assuming the four-entry rail is canonical.
- Reversing D1 would affect rail, shortcuts, commands, redirects, project lens, Leo
  vocabulary, and tests; its reversal cost is high and requires a new IA ADR.

## Current-vs-ideal delta

| # | Delta | Size | Issue |
|---|---|---|---|
| 1 | Restore Designer and History as first-class rail entries and implement the complete ⌘/Ctrl-1 through ⌘/Ctrl-6 shortcut contract with keyboard and screen-reader tests. | M | (filled at issue-open time) |
| 2 | Make Fleet a Mission Control sub-view and History the sole execution-history owner; retain old entity URLs as redirect-only adapters after feature-parity tests pass. | L | (filled at issue-open time) |
| 3 | Derive the rail, command palette, redirect destinations, and Leo navigation vocabulary from one typed space registry so no consumer can target a nonexistent cockpit space. | M | (filled at issue-open time) |
| 4 | Add the global project lens to every scoped space and prove that changing project preserves or intentionally clears URL-addressable selection and filters. | M | (filled at issue-open time) |
| 5 | Adopt one run-status oracle and windowed or virtualized history rendering across Mission Control, Fleet, and History; dead processes and spent one-shot schedules must not appear healthy or active. | L | (filled at issue-open time) |

## Alternatives considered

### Route per backend entity

This makes every API noun directly discoverable and lets each team build a small page. It
lost because operators must correlate multiple pages to understand one execution and the
rail becomes a database glossary. Backend nouns remain addressable inside owning spaces.

### Original three-surface design

Operations, Library, and System produced a very small rail and one unified operations
canvas. It bought simplicity and strong consolidation. It lost at later acceptance because
live attention and historical record needed distinct rooms, canvas authoring needed a peer
Designer, and schedules were operated too frequently to bury in Library. The last-in-time
canon makes the six-space amendment controlling.

### Four-destination checked-in rail as the new standard

Mission Control, Library, Schedules, and System are coherent and already implemented;
Fleet provides live depth. Adopting them would minimize work. It lost because it silently
abandons the accepted Designer and History responsibilities and assigns shortcuts that
conflict with the accepted registry. Code drift is evidence of incomplete work, not a
decision record.

### Fleet as a seventh peer space

A peer Fleet entry would make active orchestration immediately reachable and match its
standalone URL. It lost because Fleet is one projection of Mission Control's “what needs
attention now” job. A seventh peer would split the same question and weaken the six-space
mental model.

### Designer as a Library kind

This would keep all definitions in one place and reduce the rail. It lost because a canvas,
text synchronization, validation, and plan preview need an authoring workspace materially
different from catalog browsing.

### Invocation as a History tab

This would map directly to the current database and preserve existing deep links. It lost
because invocation is correlation plumbing: users investigate executions, not the internal
aggregation row. Redirect resolution can use invocation ids without presenting the noun.

### Slide-over as the sole detail presentation

The earlier design kept one canvas visible behind a right slide-over and made every state
shareable. The cockpit accepted master-detail panes instead. URL-addressability survives;
the specific slide-over constraint does not.
