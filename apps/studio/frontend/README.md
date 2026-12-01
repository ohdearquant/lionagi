# Lion Studio frontend

Vite 8 + React 19 single-page client for Lion Studio. It monitors active
orchestrations, explores run history, manages schedules and definitions, and
provides the Operator dock. The API is the FastAPI service in
`apps/studio/backend/src/lionagi_studio/`; the browser does not persist LionAGI state itself.

## Develop locally

From the repository root, start the API in one terminal:

```bash
uv run uvicorn lionagi_studio.app:app --reload --host 127.0.0.1 --port 8765
```

Then start the client in another:

```bash
cd apps/studio/frontend
npm ci --legacy-peer-deps
npm run dev
```

Open <http://localhost:5173>. Vite proxies `/api`, `/health`, and
`/openapi.json` to `127.0.0.1:8765`. Override that target for an isolated
daemon with `STUDIO_API_URL=http://127.0.0.1:<port>`.

For the normal product launch, use `li studio`; for the full source hot-reload
experience, use `li studio --dev`.

## Main spaces

| Route        | Purpose                                                    |
| ------------ | ---------------------------------------------------------- |
| `/fleet`     | Live orchestration and agent monitor, with run detail      |
| `/attention` | Work needing operator attention                            |
| `/mission`   | Attention, active work, recent history, pulse, and spend   |
| `/library`   | Browse reusable definitions and check or launch workflows  |
| `/schedules` | Calendar, schedule editing, and execution history          |
| `/system`    | Health, maintenance, definitions, engines, and engine runs |

The legacy `/designer` link opens the Workflow tab in the
[Library](../../../docs/reference/studio-surfaces.md#library).
Links to `/runs/:id`, `/playbooks/:name`, `/teams`, and `/admin/maintenance`
also redirect to their current space.

## Recorded usage

Skill and plugin details show recorded invocations only. Per-skill and per-plugin
tracking coverage is unknown; zero records display Not recorded for both count
and last use, without claiming that the skill or plugin has never been used.
Counts cover all matching records. Recorded success rate divides `completed`
records by all finished records (`completed`, `completed_empty`, `failed`,
`timed_out`, `aborted`, and `cancelled`); running records are excluded, and empty
completions and cancellations are not successes. No finished records, or an older
server missing their aggregate, display an unavailable rate.

The usage request asks the server for the recorded-usage aggregates explicitly
(`include_usage`); the Fleet and Mission Control polls omit that flag and read
only the recent rows, so they do not pay for aggregates they never show.

The recent list contains five records ordered by update time, with ages measured
from those updates. Failed usage requests show an unavailable state with a retry
action, without replacing failure with zero or an empty-history claim. Last
tracked use is the latest recorded start across all matching records, independent
of the recent list and later completion or cleanup; that includes a scheduled fire
that lost its claim and never launched, whose row keeps its start time. Older
servers without this aggregate show Unknown for nonempty results.

## Canvas layout

Small acyclic execution graphs use Dagre with exact ASAP ranks: a node's column
is its longest dependency path from a source. Before layout, the client counts
real nodes plus twice the sum of pinned rank spans over **distinct directed
endpoint pairs**, matching graphlib's non-multigraph edges. Unknown endpoints
do not contribute. Self-loops are charged conservatively. Graphs above 192 work
units or 128 nodes use placement within the same ranks, with siblings ordered
by node ID, instead of Dagre's crossing optimization. All original edge records
remain available, including parallel edges. Each node id takes one slot: when
several node records share an id, the first is laid out and the others are
dropped, so two cards are never placed on one position.

A known non-self edge that does not advance its computed rank also bypasses
Dagre: its cycle-breaking pass can reverse edges and invalidate the original
span estimate. Depth traversal uses sorted node and predecessor IDs so fallback
positions are stable by ID under input permutations. Cyclic ranks are a
defensive placement convention; they cannot describe a valid dependency order.

The limits are an empirical reference-host choice, not a wall-clock deadline.
The committed benchmark runs the full layout pipeline with one warm-up and
seven uninstrumented timing samples per fixed shape. A separate untimed pass
counts Dagre calls and normalization dummies by wrapping both in process; no
dependency or project file is written. Run it from this directory with Node 24
or newer:

```sh
node benchmarks/layout-budget.mjs
```

`--fixtures` times the committed module. `--sweep` runs all candidate boundary
families against an in-memory copy of it with only the two limits substituted;
`--chord-sweep` runs only the long-chord family that way.

The measured sweep paired work/node caps at 96/64, 144/96, 192/128 and 240/160.
The declared selection criterion was the largest pair whose sampled boundary
families all had a median at or below 20 ms on the reference host. Families
include chains, a long chord, isolated-node caps, node caps with chain edges,
fan-out, fan-in with many dummies, and complete two- and three-layer components.
Padding isolated nodes makes the work-bound fixtures reach each exact limit.

Node 26.7.0, Dagre 0.8.5, Darwin arm64, Apple M2 Max. Other machine load was
not controlled. These are sampled observations, not a universal worst-case
proof or a browser-frame measurement:

Each row is one pass except the last, which is the worst observation across the
two passes that measured it: the sweep alone gave it a largest median of
18.811 ms, repeating the same families in the fixture pass gave the 21.888 ms
three-layer median and 28.375 ms fan-out maximum.

| Work / node caps       | Largest family median | Largest sample | Decision        |
| ---------------------- | --------------------: | -------------: | --------------- |
| 96 / 64                |              9.168 ms |      14.074 ms | Qualified       |
| 144 / 96               |             14.550 ms |      19.487 ms | Qualified       |
| 192 / 128              |             16.158 ms |      17.156 ms | Selected        |
| 240 / 160 (two passes) |             21.888 ms |      28.375 ms | Did not qualify |

The spread between those two passes is 3.1 ms, and the margin from the selected
16.158 ms median to the 20 ms criterion is 3.8 ms, so the selected pair is not
separated from the rejected one by a wide gap. The 192/128 pair includes a
measured 128-isolated-node cap and exact 192-work cases. This does not imply
that node 129 is inherently slow, or independently optimize the two caps. An
additional 39-node long-chord control at work 191 had an 18.671 ms maximum,
further illustrating that the caps do not promise a 16 ms frame. The raw
per-sample timings are not committed; each row above is one printed summary,
except the 240/160 row, which is the worse of that pair's two printed summaries
(one from each pass).

Wrapping and folding were re-checked alongside admission and remain downstream
geometry choices. Seven fan-out siblings occupy one column (566 × 747 including
margins); eight wrap into three columns (1042 × 327). Their work is only 22 and
25 respectively, so both still use Dagre. Lowering the wrap threshold would
not avoid normalization work already paid before wrapping. The 111-node fan-in
instead bypasses Dagre before wrapping its wide rank. The `--fixtures` run reports
the seven- and eight-sibling fan-outs, chains of five and six cards, and chains
of twelve and thirteen cards. Each timing covers the complete layout; the same record
reports Dagre calls, dummies and final dimensions.

The 1500 px fold row admits six 210 px cards at the deep-rank minimum 48 px gap:
`6 × 210 + 5 × 48 = 1500`. With 56 px horizontal margins its width is 1556 px;
on a 1280 px panel the existing 15% fit padding gives zoom 0.715, above the
0.65 readability floor. Seven such cards need 1758 px before margins and would
fall below that floor. With the shallow 90 px gap, five cards occupy 1410 px;
the sixth crosses 1500 and starts another row. A row breaks only where the
boundary is a chain link — a single predecessor/successor link — and no other
edge crossing it would run backwards once folded: for every edge from a column
in the row to a column after the break, the target must land at or right of its
source's position in the row it lands in. A break no other edge crosses is
admissible by that rule. A row with no admissible break inside 1500 px runs on
to its first admissible break past the bound, and a row with no admissible
break at all stays whole and is left unfolded, because breaking it would draw a
real dependency as the row boundary. The chain link at each break actually taken
is marked as a continuation when the fold turns it around, meaning its target
lands left of its source; a break at a row's first column leaves both ends of
the link in the same column, so the link runs straight down and is not marked.
A chord is never marked, whatever it does on the canvas. Final correctness tests
retain the seven/eight sibling and five/six chain boundaries, along with folding
on the fallback path. Branch/join boundaries and tall graphs still prevent
folding. The two visual thresholds do not decide Dagre admission, and this work
leaves them as they were: they were re-checked for geometry, not re-derived from
measured layout time.

There is no hysteresis or position cache across graph changes. Crossing an
admission boundary can move many existing nodes, and Dagre can also reposition
nodes when a graph grows within the admitted range. Resize reuses stored bounds;
expanding a graph applies the same layout policy. Browser painting, input
latency, panning, and viewport culling are outside these measurements.

## Library catalogs

Each Library tab loads only its own catalog; Playbook loads both bundled templates
and custom playbooks. All loads the visible catalogs. Hidden workflow and engine
catalogs are loaded only for an explicit detail deep link on any tab except Hooks;
withheld tab names alone do not load them. A workflow detail opens the shared
workflow editor, whose engine picker needs the engine catalog, so that pane
fetches the engine catalog itself; a failure there leaves the editor usable and
reports the failure inline with its own retry. Hooks is a full-page configuration surface:
it owns its configuration requests and does not load a hidden Library detail.
Selecting or leaving a hidden detail does not reload the visible catalog.
Switching tabs loads the sources that tab has not fetched yet and renders a tab
already visited from what it fetched; a late response from the previous tab
cannot replace the active list or its errors. The create form belongs to the tab
that opened it and closes when the tab changes, and a tab change returns the
collapsed layout to its list. Create, delete, and clone completions refresh the
current tab even if navigation occurred while the change was pending, and drop
the completed kind's catalog so a tab that lists it fetches it again on its next
visit. They update selection only if the tab still matches the tab where the
action began: a create or clone writes a selection only while it has not moved
since the action began, and a delete clears it only while it still names the
deleted item. They do not navigate after the Library unmounts. Visible catalog failures are named
in the master banner; hidden failures and loading appear in their detail pane.
Retrying one pane does not reload the other pane's catalogs. Failed reloads clear
previously loaded agent and engine detail data. A missing engine is reported as
not found only after a successful catalog response. The
`tab` and `sel` query parameters remain the links to a tab and selected item.

Catalog-list request counts are one for Agent, Skill, Plugin or MCP; two for Playbook;
six for All; and zero for Hooks or a withheld tab name alone. In development React
StrictMode mounts each effect twice, so a tab's first load issues each of these requests
twice; the second request is a development artifact, not a duplicate the page issues in
production. An explicit hidden detail adds one request outside Hooks; a workflow detail
adds a second for the engine catalog its editor picks from, and retries only that catalog
when it fails. Row selection adds none; a tab already visited renders what it fetched
and requests nothing again, except a source that failed or one a completion dropped,
which are attempted again on the next visit. Retry requests only the sources that
failed. A completion refreshes the current tab's sources and any current hidden detail.
A workflow created on All loads six visible sources plus its workflow catalog, along
with the engine catalog its editor picks from.

## API resolution

The runtime chooses an API base in this order:

1. `window.__STUDIO_API_BASE__` (desktop and hosted runtime injection)
2. `VITE_STUDIO_API_BASE` (build-time override)
3. the local Vite development proxy
4. same-origin API for Docker and reverse-proxy deployments

If the desktop shell injects `window.__STUDIO_AUTH_TOKEN__`, the API client
adds it as a bearer token. Do not expose an unauthenticated daemon on a
non-loopback interface. See [HOSTING.md](./HOSTING.md) for the deployment and
authentication model.

## Checks

```bash
npm run typecheck
npm run lint
npm test
npm run build
npm run e2e
```

The Playwright suite builds the SPA and launches an isolated seeded daemon; it
does not use your normal `~/.lionagi/state.db`.

For the backend, desktop shell, and product-level instructions, see the
[Studio README](../README.md) and [Studio getting-started guide](../../../docs/guides/studio-getting-started.md).

## Translating Studio

English defines the message keys in `src/messages/en.json`. Each other locale
keeps its translations in the matching JSON file. A literal string stays fixed
when the English copy changes. Set a leaf to `null` to follow the English
wording for that key, including later edits.

Text retained across several locales is stored in
`src/messages/shared/fixed.json`. Each group names the locales that use its
fixed strings, indexed by the full message key. A locale can override a shared
entry with its own literal or an explicit English reference. An omitted key
needs a named fixed entry. Studio reports missing and unknown keys.

From this directory, export a complete nested ICU catalog for a translation
tool and import the edited file:

```sh
npm run --silent messages -- export fr > /tmp/studio-fr.json
npm run --silent messages -- import fr /tmp/studio-fr.json
```

Import preserves each unchanged source choice and writes changed translations
as local literals. Add new keys to English and provide a translation for every
supported locale. Run `npm test -- src/i18n` to check coverage and ICU rendering.
