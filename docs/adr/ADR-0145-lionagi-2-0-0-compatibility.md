# ADR-0145: LionAGI 2.0.0 compatibility and migration

- **Status**: Proposed; D1, D2, D3 and Amendments 1 to 4 are accepted for 1.5.0; D4 is accepted in
  its 1.5.0 scope; D5, D6, D7 and every removal stay open
- **Kind**: Aspirational
- **Implementation-status**: partial: the 1.5.0 deprecation warnings of D3, and the D2 mapping
  and converter for Element JSON, JSON Lines and settings files (Amendment 4). The D2 database
  report, the D4 changes for 2.0.0 and every removal remain.
- **Area**: governance
- **Date**: 2026-12-13
- **Relations**: extends [ADR-0125](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0125-bringing-the-lion1-runtime-into-lionagi.md) D4, narrows its D5 installation guarantee,
  amends [ADR-0123](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0123-canonical-run-identity-and-execution-projections.md) scope, D1, D6 and D9 for chat, and ends the adapter deferral in
  [ADR-0093](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0093-external-memory-adapter-fidelity-contract.md) D5. Applies [ADR-0122](ADR-0122-feature-boundaries-and-optional-runtime-profiles.md) D7, [ADR-0136](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md) D1, D4, D5 and H3, [ADR-0138](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md) F7,
  [ADR-0139](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0139-cli-package-location-and-console-script-ownership.md) Amendment 7 and [ADR-0140](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0140-provider-discovery-contract.md) D1, D2 and D7.

Serves the plan to move lionagi 2.0 to the lion1 architecture.

## Amendment 1 (2026-12-17): hub spellings of `adapt_legacy_hook` and `log_tool_use`

The D1 row for `adapt_legacy_hook` also covers `lionhub.agent.gate.adapt_legacy_hook`, which
re-exports the same function; that spelling is removed with it in 2.0.0 and carries its own D3
warning test. The D1 row for `log_tool_use` also covers `lionhub.agent.hooks.log_tool_use`, the
hub's own deprecated function with the same replacement, `log_tool_call`; it is removed in 2.0.0
and carries its own D3 warning test.

## Amendment 2 (2026-12-17): two inert hub options leave in 2.0.0

D1 gains two removals. `CodingToolkit(notify_threshold=..., notify_max_tokens=...)` is removed in
2.0.0: both arguments are unread today and have no replacement on `CodingToolkit`.
`--resume-on-timeout` is removed from `li orchestrate` in 2.0.0, which carries out the omission
that [ADR-0062](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0062-cli-command-surface-ownership.md) row 4 allows for flow and fanout: it has
no replacement on that command, and `li agent` keeps it. Each removal carries its own D3 warning
test.

## Amendment 3 (2026-12-18): a flow's concurrent operations on one Branch

This amendment answers a case found while adding the D4 overlap warning in lionagi #5779: the
parallel root operations of a flow share one Branch, run at the same time on it, and are not
covered by that warning. No other request asked for it.

A root operation here has no predecessor, no `branch_id` and no `inherit_context`, and today runs
on the flow's Branch: the `branch=` argument, or `session.default_branch` when none is given.
In 2.0.0 a flow with one root operation, or one that cannot run operations at the same time
(`parallel=False`, or `max_concurrent=1`, which `parallel=False` sets), keeps its root operations
on its Branch as today; a flow with two or more root operations that can run at the same time
gives each of them its own clone of its Branch instead.

The placement is decided once, when the flow pre-allocates Branches and before any operation
starts, from the graph and those two arguments. It never depends on which operations happen to
overlap while the flow runs, so the same graph with the same arguments is placed the same way on
every run. Operations a reactive flow adds while it runs keep the placement they have today.

After such a flow, `operation_results` is unchanged. Each cloned root operation's messages are on
its clone, not on the flow's Branch. The clones are included in the Session, as the clones of
dependent operations are today. The flow's result gains `operation_branches`, which maps each
operation's ID to the ID of the Branch it ran on, so
`session.branches[result["operation_branches"][operation.id]]` reads an operation's messages.
That key ships in 1.5.0 with the warning below, so a caller can read through it before 2.0.0.
The flow does not set the operation's own `branch_id`: a set `branch_id` would make a second run
of the same graph a different placement.

A clone is a Branch other than the flow's, so each cloned root operation is its own Run under
ADR-0123 Amendment 2, as an operation on a dependent's clone is today; the operations the flow
runs on its own Branch still borrow the flow's Run.

An operation given an explicit `branch_id` stays on the Branch it names, because the caller named
it. The operations a flow runs on its own Branch without a `branch_id` are its root operations
when it keeps them there; a dependent operation or an `inherit_context` operation without a
`branch_id` runs on a clone, before and after 2.0.0. Two or more operations are on one Branch when
they are given the same `branch_id`, or when one is a root operation the flow keeps on its Branch
and the other's `branch_id` names that Branch. When the graph lets such operations run at the
same time (neither depends on the other, directly or through other operations, and the flow can
run operations at the same time), 2.0.0 runs them one at a time on that Branch, each finishing,
message recording included, before the next starts. Their order among themselves is not defined.
The placement of each operation is the same as without this rule. A flow with two or more root
operations that can run at the same time clones them, so an operation whose `branch_id` names the
flow's Branch is not on one Branch with any of them.

D1's behavior inventory gains both changes, and D3 applies to them. 1.5.0 emits one
`FutureWarning` per flow, when it pre-allocates Branches, if the graph has either case: two or
more root operations that 2.0.0 clones, or two or more operations on the same Branch, as defined
above, that can run at the same time. The warning names the 2.0.0 change and both ways to keep
the placement: give each operation its own `branch_id`, or pass `parallel=False`. A flow with
neither case emits nothing: every flow with `parallel=False`, and a flow with one root operation
and no two operations on the same Branch that can run at the same time. D3's tests show the
warning firing once for each case, the second case both for a shared `branch_id` and for a root
operation beside an operation naming the flow's Branch, and both of those flows staying silent.

## Amendment 4 (2026-12-19): the D2 converter's formats, records and load check

D2's converter ships in 1.5.0 as the package `lionagi.migration`, run as
`python -m lionagi.migration`. It imports only the standard library, so it also runs as its one
file beside its mapping. The mapping is package data named by its target release
(`mapping-2.0.0.json`), generated from the D1 tables, and the converter refuses it unless its
bytes match the digest published with the converter. The package and every published mapping
version stay in the 2.0 wheel.

It converts three formats: Element JSON and JSON Lines (each `lion_class` in a `metadata` object,
and a serialized Pile's `item_type`), and a `.lionagi/settings.yaml` file (each `module:callable`
reference outside a comment, which covers the `hooks:` entries and the `notify.on_terminal`
python adapter `ref`). A settings file is rewritten as text, keeping its comments and layout.
`trusted_hook_modules` is an argument of `create_agent` and `apply_hooks_from_settings`, never
stored, so it changes with the caller's code. Engine `cls_path` values and pickles are not
converted; the pickle procedure in D2 is documented with the converter. Each converted copy is
written with a record beside it naming the converter version, the mapping and its digest, the
digests of the original and the copy, and every rewrite, and the command's report names the same
converter version and digest.

The converter neither reads nor writes a state database. For a SQLite or PostgreSQL state store
the lionhub command `li state report-old-names` opens the configured store read-only and reports
each column that holds an old name, with the number of messages carrying it there:
`message_types.lion_class`, and the `lion_class` inside the `messages.node_metadata` JSON column.
Rewriting those rows is the state store's own 2.0 schema step, driven by the same mapping.

D2 item 4 asks for a load in a clean 2.0 environment, which cannot run at 1.5.0 because no 2.0
package exists until the 2.0 candidate is built. In 1.5.0 the check loads converted output in a fresh process from which the
moved-module finder, the old-name rewrite of `lion_class` and every old prefix on the class
allow-list are removed, and requires the unconverted original to fail to load in the same
process. The 2.0 candidate repeats the load on the published fixtures (D6 step 3).

## Amendment 5 (2026-12-27): a settings file is converted to TOML

This changes Amendment 4, by which a settings file was rewritten as text with its comments and layout. The converter that ships with
2.0.0 writes `settings.yaml` as `settings.toml`, which is what 2.0.0 reads
([ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) D7), and a plugin's `plugin.yaml` as `plugin.toml`.
The references of a settings file are changed as before. Those of a manifest are not: it names files of its own folder, and the trust
in a plugin is a hash of its manifest's values. The comments are not carried over, and a key without a value is left out and named in
the record and the report, since TOML has no null. The `enabled` of a plugin is the exception. 1.x reads it without a value as off, and
leaving it out would turn the plugin on, so it is written as `false`. A file whose values do not read back equal is refused. It needs PyYAML to read the
old file, imported when the first YAML file is given and nowhere else, so the converter still runs as its one file without it for the
other formats. The record names converter version 3.

The converter of 1.5.0 and 1.6.0 goes on writing YAML, which is what 1.x reads.

## Context

Source locations refer to [the examined tree](https://github.com/ohdearquant/lionagi/tree/a11bb2b264ec547d097e014cdd9271a74dcbbd5e).
Numbers after each ADR identifier give the lines in that revision of the linked record.
Source links point to the same revision.

**P1. What changes for an existing program?** ADR-0125:556–573 preserves imports, call shapes,
returns and observable behavior until a versioned decision names each loss. The move table can
enumerate import paths. It cannot describe the new timing of overlapping calls or the result of
upgrading a bundled installation ([`lionagi/_moved.py`:46–59][src-01], [`pyproject.toml`:85–86][src-02], [L291–305][src-03]).

**P2. What survives an upgrade?** A stored class name can require the old resolver even after
the program has changed its imports ([`lionagi/protocols/generic/element.py`:174–190][src-04], [L223–228][src-05]).
A Session can also carry a CLI run directory key ([`lionhub/src/lionhub/serve/cli/monitor.py`:289–295][src-06]).
Rewriting both as if they were import paths would corrupt the second.

**P3. Who creates an attempt?** ADR-0123:189–191,250–253 requires durable storage for Run
semantics. ADR-0125:591–598 preserves in-memory Branch use. An independently admitted chat
needs one identity even when its caller has no store.

| Concern | Decision |
|---|---|
| Compatibility boundary | D1 closes the list of removals, replacements and retained uses. |
| Persisted names | D2 publishes a converter while 1.x still resolves the original names. |
| Warning evidence | D3 requires a released 1.x warning for each loss. |
| Chat and readers | D4 assigns one Run per admission and preserves Session readers. |
| Persistence | D5 keeps Branch in memory by default and separates store installation. |
| Distribution | D6 orders the cutover and specifies the installation and rollback tests. |
| Maintenance | D7 proposes six months of restricted 1.x fixes. |

This record authorizes only the listed differences for 2.0.0. Unlisted public behavior retains
ADR-0125 D4 protection. A new loss requires an amendment and its own D3 evidence. No change here
to the public Agent schedule, the Studio installation channel, storage formats beyond D2, or
the unrelated decisions in the linked records.

## Decision

### D1. Closed inventory for 2.0.0

Use two inventories together. Generate the first from the last supported 1.x source and compare
it to the frozen set below. Maintain the second by hand. Require a disposition, replacement,
warning witness and acceptance test for each loss. A difference in either list stops the cutover
until reconciled. The 2.0.0 entries below depend on D3.

#### Moved paths

Read `MOVED` as `(old, new, deprecated_in, removed_in)` records. The following counts are
grouped by `deprecated_in` across all calls to `_moves`. Every `removed_in` is `2.0.0`
([`lionagi/_moved.py`:46–245][src-07]). Keep the original first-release labels in the migration data.

| Declared deprecated_in | Rows to remove |
|---|---:|
| 0.37.0 | 12 |
| 0.38.0 | 63 |
| 1.0.0 | 21 |
| 1.1.0 | 1 |
| 1.5.0 | 2 |
| Total | 99 |

The two `ATTRIBUTE_FORWARDING_ROWS` are members of those 99 ([`lionagi/_moved.py`:247–254][src-08]).
Expand them to the precise old symbol uses before removing the forwarding. The five names in
`_PERSISTENCE_HANDLER_NAMES` move from `lionagi.hooks.builtins` to
`lionhub.orchestration.run_persistence`. The 33 names in `_MODEL_SPEC_NAMES` move from
`lionagi.service.providers` to `lionhub.providers.model_spec`. Preserve the other names in
both source modules ([`lionagi/hooks/builtins.py`:22–51][src-09], [`lionagi/service/providers.py`:15–32][src-10], [L81–130][src-11],
[`lionagi/_moved.py`:206–229][src-12]). Test each exported spelling independently of the module count.

#### Behavior, distribution and storage

| Remove in 2.0.0 | Replacement or retained guarantee | Evidence |
|---|---|---|
| Implicit hub discovery for provider selection and context windows, automatic global publication of registrations and plugin contributions | The caller supplies an endpoint or composes a catalog from explicit fragments. Preserve plugin trust checks, collision diagnostics and independent catalogs. | [`lionagi/service/connections/_provider_compat.py`:71–120][src-13], ADR-0140:23–35,79–81,141–148 |
| Automatic first-use registration of the PostgreSQL Node adapter | Register the hub adapter explicitly before using `lionagi_async_pg` in either direction. Keep the adapter and key. This pertains to Node conversion only. **Void**: a Node has no adapters ([ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) Amendment 12). | [`lionagi/protocols/graph/node.py`:54–76][src-14], [L213–238][src-15], ADR-0136:199–210 |
| Three compatibility parents `lionagi.studio`, `lionagi.studio.services`, `lionagi.studio.operator` and the last parent's three forwarded names | Apply D2's longest matching path. Daemon modules stay with the hub. Studio code uses its application namespace. | [`lionagi/_moved.py`:121–171][src-16], [`lionagi/studio/operator/__init__.py`:3–39][src-17], ADR-0136:545–563 |
| One distribution carrying three package roots, Studio package data and playbooks | Core and hub are separate distributions. Neither wheel includes the Studio application, its data or its playbooks. Keep the daemon independent of Studio. | [`pyproject.toml`:291–305][src-03], ADR-0136:1174–1186, ADR-0138:63,75–79 |
| The core distribution's `li` launcher and the bundled store installation | Install `lionagi[cli]` for the hub-owned command. Install the hub for the SQLite store. D5 and D6 specify the two transitions. | [`pyproject.toml`:85–86][src-02], [L291–305][src-03], ADR-0139:290–316, ADR-0136:480–488 |

D4 also replaces overlap on a single Branch with serialized chat admission. D3 applies to that
timing change and to losses reached through installation, stored data and implicit behavior,
including programs with no old import.

#### Warnings outside the table

The following dispositions apply to the exact entry points shown. Retaining an entry
through 2.0.0 sets no later removal date.

| Affected use | 2.0.0 disposition and migration | Evidence |
|---|---|---|
| Nine lazy names on `lionagi` in `_LAZY_MAP` | Remove the root exports `LNDLOutput`, `LNDLError`, `MissingLvarError`, `MissingFieldError`, `TypeMismatchError`, `InvalidConstructorError`, `get_lndl_system_prompt`, `extract_lndl_blocks` and `normalize_lndl_text`. Import each from `lionhub.lndl`. Record each symbol mapping in D2. Capture a D3 warning for each root import in a fresh process, including after loading the destination first. The `lionagi.lndl` module row already counts toward 99. | [`lionagi/__init__.py`:85–94][src-48], [L107–119][src-49], [L146–180][src-50], [`lionagi/_moved.py`:69][src-51], [`lionhub/src/lionhub/lndl/__init__.py`:51–100][src-52] |
| Five `lionagi._auto` catalog forwards in `_DEPRECATED_ALIASES` | Remove the forwards for `build_cli_parser`, `command_exists`, `iter_cli_seeds`, `load_cli_command` and `seed_for`. Import each from `lionhub.serve.cli.catalog`. Expand all five as exact D2 symbol mappings before the broader module move to `lionhub.serve.cli.registration`. For each old attribute, capture the warning naming the symbol, its catalog target and 2.0.0. | [`lionagi/_moved.py`:229][src-53], [`lionhub/src/lionhub/serve/cli/registration.py`:168–198][src-54], [`lionhub/src/lionhub/serve/cli/catalog.py`:22–28][src-55] |
| `Step.request_operative` with `parse_kwargs`, `exclude_fields`, `field_descriptions`, `config_dict`, `doc`, `new_model_name`, `parameter_fields` or `request_params` | Remove these eight ignored arguments. Omit them. Correct the stale `v0.29.0` warning in 1.x. Retain `operative_name` and `field_models`. | [`lionagi/operations/operate/step.py`:18–86][src-18] |
| `log_tool_use` | Remove. Await `log_tool_call` with the same tool name, action and arguments. | [`lionagi/hooks/builtins.py`:82–112][src-19] |
| `lionagi.ln.to_uuid` | Keep through 2.0.0. Raw IDs and objects exposing `id` need different migration advice, respectively `lionagi.protocols.ids.to_uuid` and `lionagi.protocols.ids.canonical_id`. Do not mechanically rename calls. | [`lionagi/ln/_utils.py`:430–450][src-20], [`lionagi/protocols/ids.py`:19–33][src-21] |
| Unknown provider inferred to be OpenAI-compatible from `base_url` | Remove implicit selection. Request `openai_compatible=True` explicitly. A missing or broken declared provider must still fail. | [`lionagi/service/connections/registry.py`:662–699][src-22], ADR-0140:112 |
| `CLIEndpoint` via `lionagi.service.connections.cli_endpoint` or `lionagi.service.connections` | **Superseded by [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) Amendment 5:** both names leave in 2.0.0. Keep both names through 2.0.0. Import `AgenticEndpoint` from `lionagi.service.connections` to migrate. Verify both old import forms. The warnings name no date. Apply D3 in 1.5.0 or a later 1.x release with the first minor release after 2.0.0 that follows the shipped warning as the removal target. | [`lionagi/service/connections/cli_endpoint.py`:7–18][src-23], [`lionagi/service/connections/__init__.py`:43–58][src-24] |
| Free `create_message`, imported as `lionagi.create_message`, `lionagi.protocols.messages.create_message` or `lionagi.protocols.messages.manager.create_message` | Remove all three spellings. Call `MessageManager.create_message`. Capture a D3 warning for each spelling in a fresh process. | [`lionagi/protocols/messages/manager.py`:302–320][src-25], [L594–627][src-26], [`lionagi/__init__.py`:76][src-62], [`lionagi/protocols/messages/__init__.py`:9][src-63] |
| `adapt_legacy_hook` | Remove. Use `adapt_tool_hook(control, hook)`. | [`lionagi/protocols/action/gate.py`:112–123][src-27] |
| `SessionObserver.bind_db_persistence` without `db` or with `db=None` | Require an open store in 2.0.0. Reject both forms before changing a binding. Pass `db=store` with an open `lionhub.state.db.StateDB`. Through 1.x each form binds no sink and logs one WARNING. Capture both cases and add the 2.0.0 deadline to the released warning. **Void**: the observer left ([ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) D5). | [`lionagi/session/observer.py`:517–536][src-56], [L545–561][src-57], ADR-0136:480–488 |
| Filtering emitted events through a Session gate | Keep through 2.0.0. The event stays in the flow even when dispatch is suppressed. Require equivalent observation and failure behavior before a later change to route predicates or subscribers. | [`lionagi/session/observer.py`:405–430][src-28] |
| `Session.remove_branch(delete=...)` and `exclude_clone` or `exclude_load` on `Session.to_df` and `Session.concat_messages` | Remove those five inert argument uses. Omit the arguments. | [`lionagi/session/session.py`:246–253][src-29], [L327–350][src-30], [L462–470][src-31] |
| Existing `lionagi` extras `sqlite`, `postgres`, `mcp`, `studio` and `all` | Keep all five spellings. Each installs compatible `lionhub`. `sqlite` provides the hub store, SQLAlchemy asyncio and aiosqlite. `postgres` adds `pydapter[postgres]` and asyncpg for PostgreSQL. `mcp` includes the client and hub server dependencies FastMCP, MCP and Starlette. `studio` provides the daemon dependencies FastAPI, Uvicorn, Starlette and croniter. `all` combines these four with `ollama`, `rich`, `graph`, `xml` and `ag2`. Neither `studio` nor `all` includes the application. In both 1.x environments exercise the bundled Studio launch and capture the D3 warning naming the separate application installation and 2.0.0. | [`pyproject.toml`:30–40][src-58], [L100–112][src-59], [L122–134][src-60], [L148–165][src-61], ADR-0136:480–503, ADR-0138:63,75–79 |
| `Branch` constructor arguments `system_template` and `system_template_context` | Keep both inert inputs through 2.0.0. Omit them and render any intended content before the call. The warnings name no date. Apply D3 in 1.5.0 or a later 1.x release with the first minor release after 2.0.0 that follows the shipped warning as the removal target. | [`lionagi/session/branch.py`:160–180][src-32], [L191–213][src-33] |

Reject removed arguments by name and reject obsolete positional forms. Never shift an existing
argument into a different slot or swallow a removed name through `**kwargs`.

`FieldModel` and `OperableModel` leave in 2.0.0
([ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) Amendment 11). This record
first kept them through 2.0.0, because 1.x uses them in
[`lionagi/operations/ReAct/ReAct.py`:273–293][src-34] and
[`lionagi/adapters/spec_adapters/pydantic_field.py`:67–69][src-35].

### D2. Convert stored references before removing their resolver

Publish a fixed mapping and a standalone converter while the mapped source and a working 1.x
reader are still available. Ship both in 1.5.0. Preserve the exact version used for each
conversion. ADR-0136:1394–1436,1452–1476 covers the existing class-path restrictions and
conversion obligations. [`lionagi/_moved.py`:275–296][src-36] chooses the longest matching module prefix.

The mapping has a format version, source release, target release `2.0.0`, the D1 rows with
all four fields, and separate old and new qualified names for forwarded symbols. Enumerate the
supported input formats and their reference fields. Record the digest of the published mapping
with the converter release. A later 1.x correction publishes a new version and keeps earlier
versions available. The converter runs independently of the 2.0 packages.

1. Read only files the caller selected. Validate the input format, its version and the mapping
   before writing. Keep originals unchanged and write converted copies separately. An empty
   selection yields an empty report.
2. Visit nested `lion_class` metadata and each declared class, type and callable field. Apply
   an exact symbol mapping first. For a module path choose the longest match ending at the
   name or a dot and retain the suffix. For example, `lionagi.studio.operator.redact` maps to
   `lionhub.serve.daemon.services.redact` even though the shorter `lionagi.studio` maps to
   `lionagi_studio` ([`lionagi/_moved.py`:121–126][src-37], [L166–205][src-38]). Leave ordinary strings, prompts,
   IDs and already canonical paths alone. Keep the class allow-list independent of rewriting.
3. Never import or execute a value to discover what it means. Report an unsupported format,
   ambiguous mapping or unresolved reference by file and field. Leave that file unconverted.
   Report manual changes for application configuration and third-party entry points outside
   the covered formats. Publish a complete output only after that file passes validation.
4. For each supported format prove `convert(convert(x)) == convert(x)`. Compare the second
   output with the first, require zero additional rewrites, and load it in a clean 2.0
   environment with the required packages and no old resolver. Include nested names, shared
   prefixes, a lookalike prefix, mixed old and new input, conflicts and an interrupted write.
   Restart from the originals. An unresolved required reference blocks that migration.

The converter never opens arbitrary pickles. Re-serialize trusted legacy pickles in a preserved
1.x environment into a supported data format, then convert and compare the resulting objects.
Keep the original environment and data for rollback. The mapping remains published as data
after the runtime aliases disappear. No permanent runtime rewrite or import hook is added.

### D3. Evidence for every change in 1.x

Use 1.5.0 as the common warning and migration release. An earlier `deprecated_in` value stays
unchanged. The move warning already names the source, destination and removal version
([`lionagi/_moved.py`:420–437][src-39]). Its presence in a checkout alone proves nothing about the
released artifact. The stale date in [`lionagi/operations/operate/step.py`:69–72][src-40] shows why
counting warnings alone fails.

Keep one evidence row per affected spelling, behavior or installation path. Record the use,
replacement, removal target (`2.0.0`, or the release D1 names for a use it keeps through 2.0.0), first released 1.x artifact containing the correct warning, its
digest, a reproducible trigger, the observed warning and the corresponding 2.0 test. Capture
the warning from an installed release in a fresh process with warnings visible. Exercise both
old imports and forwarded attributes, implicit discovery, first use of the adapter, bundled
capabilities, ignored arguments and overlapping chat. For an install loss, exercise the
formerly bundled capability and include the replacement command in the upgrade guide.
A release note alone cannot stand in for the shipped warning.

If an item misses 1.5.0, ship its warning in a later 1.x release before removal or keep that
use through 2.0.0. For an indivisible change in D6, delay the entire cutover until every
required warning has shipped. Never publish a candidate with a partial move table. Record
each retention explicitly. A warning cannot on its own add an item to D1.

### D4. Chat admission, overlap and reader compatibility

Amend ADR-0123 in four places for independently admitted chats and a flow counted on its root
Branch. All other execution paths keep their existing contracts. Bind the repository below the
public chat adapter and retain the repository and lifecycle boundaries in ADR-0123:417–432.

| Clause | Change for chat |
|---|---|
| Scope, ADR-0123:189–191 | Allow a Branch-scoped in-memory `RunRepository` for chat without a durability claim. An ordinary low-level turn does not itself start a Run. A flow counted on its root Branch is one such Run, and the operations it dispatches there borrow it. |
| D1, ADR-0123:223–234,250–253 | Create exactly one Run after invocation admission allows the request and before any compilation, provisioning or execution. Use the selected repository even for an ephemeral chat. |
| D6, ADR-0123:514–540 | Nested model turns, parse repair, tools and delegated work within the admitted chat borrow its identity. Give each operation its own attempt identity. Only an independent admission starts another Run. Preserve the delegation edge for an independently governed child. |
| D9, ADR-0123:596–617 | An explicit continuation of a named parent Run creates a new Run with an immutable `RunLineage(child_run_id, parent_run_id, "resume")` edge. Never reopen the terminal parent. Same-Session reuse cannot supply the child ID. |

```text
independent call -> wait for Branch -> check requested store -> admission
  refused or cancelled before admission -> no Run
  allowed -> repository.create -> compile -> execute -> terminal outcome
                                    |           |
                                    +-----------+-- failure belongs to that Run
```

Serialize independent chats on one Branch from admission through finalization, including
message recording. A waiting call cannot compile against an unfinished predecessor. Release
the Branch on completion, error or cancellation. A nested call reuses its existing execution
context and never waits on its own outer call. Separate Branches need no common lock. Warn in
1.5.0 on same-Branch overlap that 2.0.0 serializes it. Recommend awaiting completion or using
separate Branches for independent concurrent work. Amendment 3 decides where a flow runs operations
that would otherwise run at the same time on one Branch.

The next independent chat call on a Branch starts a new Run. It rebuilds its context by
replaying the Branch's recorded conversation. With the in-memory repository, the Branch's
own conversation is the record replayed. This requires no checkpoint and never reopens a
parent. The call records no lineage edge because it is an independent admission. Replaying
conversation history does not execute the previous definition and inputs again under the
D9 `replay` relation. Only an explicit continuation of a named parent Run records the
`resume` edge.

Admission refusal creates no Run. A failed repository creation prevents compilation and effects.
A later compilation failure terminalizes the created Run. An explicit continuation of a named
parent Run requires a verified parent in the selected repository. Missing history fails
explicitly. No identity is inferred from a Branch, a Session, a path or a timestamp.

Preserve the public return and message behavior of [`lionagi/session/branch.py`:1017–1080][src-41].
`chat` appends no public message. `chat_and_record` delegates within the same admission and
on success adds the instruction followed by the response once, through the hooked path.
Internal Run bookkeeping adds no turn to either public history. Test a nested repair and
delegation, concurrent independent calls, cancellation while waiting, a failed compilation
and a continuation after completion. Count Run creations, terminal writes, messages and
observer notifications separately.

Keep existing Session readers on their v1 projections. Add versioned Run summary and detail
projections beside them, keyed by canonical Run ID (ADR-0123:619–632,660–687). A legacy Session
without a recorded attempt remains readable as a Session. Preserve `sessions.run_id` as CLI
provenance, including its nullable v1 representation (ADR-0123:115–121). The monitor falls back to the Session ID for a null legacy key
([`lionhub/src/lionhub/serve/cli/monitor.py`:289–295][src-06]). Never backfill a chat Run ID into that
column. Test two Runs sharing a Session, a legacy null key, a distinct CLI key and a Session
without a Run against both versions.

### D5. Storage and the installation guarantee

A Branch without requested persistence gets a private in-memory `RunRepository`. A core-only
chat needs no file, database, service, khive package or external binary. In-memory attempts
have no recovery guarantee after the Branch is gone. Installing another distribution never
changes the storage of an existing Branch.

Amend only the installation assurance in ADR-0125:575–580,589–609. The SQLite store stays
available in `lionhub` from 2.0.0, as specified by ADR-0136:480–503. A core-only installation
does not include it. Keep the configured-store selection, explicit persistence request,
migration and failure rules. An installed adapter can satisfy a request without SQLite. The Node conversion hook in D1 has no role in selecting a Run
store.

End the deferral in ADR-0093:355–365 by adopting khive as an optional, explicitly configured
persistence adapter. Keep its external package boundary and fidelity requirements. Its
implementation must publish a source-verified manifest for operations, fields, defaults,
identity lookup, ranked recall and loss. Installing the package or enabling prompt enrichment
alone never selects persistence. Verify the adapter against its declared capabilities.

Check a requested durable store before accepting work. Missing installation, unavailable
service, incompatible schema and missing continuation are distinct errors.
For a missing profile, raise `MissingFeatureError` naming the profile, dependency and
installation option (ADR-0125:599–609). No silent memory fallback, fresh replacement continuation, model call or
tool effect on those failures. Test core-only chat in isolation and each selected store both
available and unavailable.

### D6. Release order and installation matrix

The version guard parses the three leading integers and requires the running release to be
strictly earlier than each removal release ([`tests/test_moved_modules.py`:70–73][src-42], [L1356–1363][src-43]).
For this guard `2.0.0rc1` and `2.0.0` both give `(2, 0, 0)`. Waiting until the final
version would leave the first candidate in violation.

1. Complete D2 and D3. Freeze the 1.x mapping and the released warning evidence. Test the
   converter against original data and preserve an independently usable rollback environment.
2. Prepare evidence for the seven split conditions of ADR-0122:416–429. Require a clean import boundary
   with versioned contracts, stable minimal and extra wheel tests over a documented window,
   coordinated publication and rollback, no duplicated implementation authorities, a measured
   packaging benefit, and migration instructions for source, editable, plugin, typing, documentation
   and downstream users. Measure shipped bytes separately from source removed.
3. While still on the development version, remove **in one change** every row, the entire `lionagi/_moved.py` module
   including the finder, its install call, reverse lookup, old Element resolution, all three Studio parents, expiring
   exports and tests coupled to the live table. See [`lionagi/_moved.py`:275–345][src-44], [L403–505][src-45],
   [`lionagi/__init__.py`:8–13][src-46], [`lionagi/protocols/generic/element.py`:14][src-47], [L223–228][src-05] and
   ADR-0136:1387–1392. Replace those tests with failures for every old spelling and successful
   reads of converted data using the published fixtures. Never relax the version comparison.
4. Finish the remaining D1 changes and D4 reader checks. Verify the seven conditions and run
   the matrix below on isolated builds of the intended split. Only then number the first
   candidate. Repeat the matrix on the exact artifacts to publish. The first public
   candidate contains **both** the split and Studio's exclusion. Publish no intermediate combination. The release
   notes include the migration command, manual exceptions and rollback. Repeat the import
   table and installation changes in the changelog's Removed section (ADR-0136:1387–1392).

The 2.0.0 core distribution owns `lionagi`. The hub distribution owns `lionhub` and the single
`li = lionhub.serve.cli.main:main` entry point. The core's `cli` extra adds only the compatible
hub requirement. The hub requires compatible core. Neither distribution may claim a file owned
by the other. Publish the tested version constraints with the pair. Exclude all bundled pre-2.0
cores from the hub requirement. Test the extra's dependency cycle and reject unsupported pairs
during resolution (ADR-0136:1174–1186, ADR-0139:290–316,813–845).

Use built wheels outside the checkout under both pip and uv. Verify installed distribution
metadata, normalized file ownership including platform launchers, import origins, basic command
behavior and dependency checks. Check for Studio files and data after each transition. Keep
the full ADR-0139 D6 matrix, including these cases.

| Scenario | Required result |
|---|---|
| Fresh 1.x before and after the CLI move, then upgrade between them | One core-owned launcher with the applicable target. Test both module invocation paths after the move. Verify the saved wrapper separately. |
| New 2.0 core, or plain core upgrade from bundled 1.x | Core alone. No hub, Studio or `li` stub. Old bundled files and launcher gone. |
| Fresh hub, hub after completed core upgrade, or compatible core then hub | One hub-owned launcher and working CLI. |
| Fresh `lionagi[cli]`, upgrade from bundled 1.x with that extra, or extra with compatible hub present | Same installed ownership as a hub install. No second launcher. Preserve an already compatible hub. |
| Fresh install and upgrade from bundled 1.x for each of `lionagi[sqlite]`, `lionagi[postgres]`, `lionagi[mcp]`, `lionagi[studio]` and `lionagi[all]` | Verify the D1 dependencies and each capability, one hub-owned launcher and no Studio application. For `studio` and `all` check that a missing application produces the installation diagnostic before startup. |
| Upgrade both split packages or repair the supported pair | One compatible pair, one script owner. |
| Remove hub and keep core | Hub files and launcher gone. Core-only chat works. |
| Remove core and keep hub, then restore core | Dependency check detects the missing core. Restoring it repairs CLI use without acquiring its launcher. |
| Uninstall both in either order | No orphan package file or launcher. |
| Require a bundled core together with a separate hub | Dependency resolution fails before installation. |
| Roll back | Return to the preserved complete 1.x environment and compatible original data. Keep only one scheduler active. |

Recommend a new environment. To retain the CLI, run `pip install "lionagi[cli]"`.
A plain core upgrade intentionally drops the command. Treat untested overlays, including adding hub
directly to a bundled 1.x environment, and in-place downgrades as unsupported. Stop publication on any failure. If a published pair is unusable,
withdraw the affected pair together and return to the tested rollback procedure.

### D7. 1.x maintenance

For six months after the final 2.0.0 release, the proposed 1.x maintenance line accepts
security, data-integrity, severe-regression, installation and migration fixes only. No new
features or changed defaults. Test a correction on the bundled line and the affected upgrade
paths. Publish the end date with 2.0.0 once the duration is settled. The window starts at the
final release so users can migrate against stable artifacts.

## Open questions

- **Public Agent.** Leave the release choice open. Options are to keep Branch and Session in
  2.0.0 and deliver Agent in 2.1, to introduce Agent in 2.0.0 with an amendment to ADR-0125
  D2 and a minimum output contract independent of LNDL, or to replace Branch and Session.
  Replacement needs an explicit change to D1 and a migration for both APIs. The existing
  sequence places LNDL at step 3 and Agent at step 5 (ADR-0125:147–157). This record leaves
  ADR-0125's alternatives unchanged.
- **Studio.** The installation channel and owner after 2.0 are open. Neither wheel claims the
  application. A package split cannot decide how users obtain Studio.
- **Maintenance.** Six months is a proposal. Confirm the duration before advertising an end date.

## Consequences

Callers can validate stored data before changing environments and keep the old reader available.
They must choose dependencies explicitly and budget for migration. A saved legacy name outside
the conversion formats can still block an upgrade. Restoring one runtime alias would require a
new compatibility decision and could reintroduce competing identities.

A single Branch has a clear call order. A slow call can delay a later one, and an ephemeral
repository loses its records with the Branch. Reversing serialization requires a new rule for
message order and nested work. Keeping two reader versions costs tests and avoids changing
the meaning of historical rows.

## Alternatives considered

### Leave aliases in the runtime

Old files would load without a conversion pass, but the finder and old parent packages would
remain dependencies of new readers. That violates the removal condition in ADR-0136:1387–1392.
A fixed converter keeps migration available without changing normal import resolution.

### Create a Run for every model call

This would simplify turn instrumentation but split one admitted chat across repair attempts
and nested calls. A failure before the first model invocation would have no attempt to finish.
Creation immediately after admission covers that failure and preserves the caller's boundary.

### Publish the split in stages

Releasing a second owner for a bundled path first would ease independent packaging work.
Uninstalling either owner could then remove the other's files. Test ownership in isolation
and publish the complete candidate only after the split and Studio exclusion pass together.

[src-01]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L46-L59
[src-02]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/pyproject.toml#L85-L86
[src-03]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/pyproject.toml#L291-L305
[src-04]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/generic/element.py#L174-L190
[src-05]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/generic/element.py#L223-L228
[src-06]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionhub/src/lionhub/serve/cli/monitor.py#L289-L295
[src-07]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L46-L245
[src-08]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L247-L254
[src-09]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/hooks/builtins.py#L22-L51
[src-10]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/service/providers.py#L15-L32
[src-11]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/service/providers.py#L81-L130
[src-12]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L206-L229
[src-13]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/service/connections/_provider_compat.py#L71-L120
[src-14]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/graph/node.py#L54-L76
[src-15]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/graph/node.py#L213-L238
[src-16]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L121-L171
[src-17]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/studio/operator/__init__.py#L3-L39
[src-18]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/operations/operate/step.py#L18-L86
[src-19]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/hooks/builtins.py#L82-L112
[src-20]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/ln/_utils.py#L430-L450
[src-21]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/ids.py#L19-L33
[src-22]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/service/connections/registry.py#L662-L699
[src-23]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/service/connections/cli_endpoint.py#L7-L18
[src-24]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/service/connections/__init__.py#L43-L58
[src-25]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/messages/manager.py#L302-L320
[src-26]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/messages/manager.py#L594-L627
[src-27]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/action/gate.py#L112-L123
[src-28]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/observer.py#L405-L430
[src-29]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/session.py#L246-L253
[src-30]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/session.py#L327-L350
[src-31]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/session.py#L462-L470
[src-32]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/branch.py#L160-L180
[src-33]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/branch.py#L191-L213
[src-34]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/operations/ReAct/ReAct.py#L273-L293
[src-35]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/adapters/spec_adapters/pydantic_field.py#L67-L69
[src-36]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L275-L296
[src-37]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L121-L126
[src-38]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L166-L205
[src-39]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L420-L437
[src-40]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/operations/operate/step.py#L69-L72
[src-41]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/branch.py#L1017-L1080
[src-42]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/tests/test_moved_modules.py#L70-L73
[src-43]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/tests/test_moved_modules.py#L1356-L1363
[src-44]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L275-L345
[src-45]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L403-L505
[src-46]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/__init__.py#L8-L13
[src-47]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/generic/element.py#L14
[src-48]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/__init__.py#L85-L94
[src-49]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/__init__.py#L107-L119
[src-50]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/__init__.py#L146-L180
[src-51]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L69
[src-52]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionhub/src/lionhub/lndl/__init__.py#L51-L100
[src-53]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/_moved.py#L229
[src-54]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionhub/src/lionhub/serve/cli/registration.py#L168-L198
[src-55]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionhub/src/lionhub/serve/cli/catalog.py#L22-L28
[src-56]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/observer.py#L517-L536
[src-57]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/session/observer.py#L545-L561
[src-58]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/pyproject.toml#L30-L40
[src-59]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/pyproject.toml#L100-L112
[src-60]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/pyproject.toml#L122-L134
[src-61]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/pyproject.toml#L148-L165
[src-62]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/__init__.py#L76
[src-63]: https://github.com/ohdearquant/lionagi/blob/a11bb2b264ec547d097e014cdd9271a74dcbbd5e/lionagi/protocols/messages/__init__.py#L9
