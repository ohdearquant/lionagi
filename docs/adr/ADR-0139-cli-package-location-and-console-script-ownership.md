# ADR-0139: CLI package location and console-script ownership

- **Status**: Proposed; D1 is adopted with the CLI at `lionhub.serve.cli` (Amendment 5); D5 is adopted with a `cli` extra on the core distribution (Amendment 7); the 2.0 release date stays Proposed
- **Kind**: Aspirational
- **Implementation-status**: partial. The D2 step-3 module moves are complete. Step 6 moved the
  CLI to `lionhub.serve.cli`, with `li` targeting `lionhub.serve.cli.main:main` and
  `lionagi/_moved.py` recording the compatibility paths.
  `test_optional_command_feature_errors_are_unchanged` is in
  `lionhub/tests/lionhub_tests/serve/cli/test_cli_catalog_boundary.py`. D5 as amended by
  Amendment 7 is not yet implemented, and the 2.0 date remains open.
- **Area**: cli-surface
- **Date**: 2026-10-26
- **Relations**: resolves the CLI decisions deferred by ADR-0136 D7. Amendment 5 follows the
  `serve/cli` layout in ADR-0136 A4 item 6, B2 step 6 and D7. This record amends CLI location
  references in ADR-0062 D1–D5, specializes the optional base-launcher choice in ADR-0122 D8,
  and complements ADR-0138.

**Source HEAD**: `1717674a2140d3571fcb90e3f68204845048ef80`.

Line citations not attributed to a named revision are re-derived at `95b97d21f3ef78b69f8232ee23280dc6da911bce`.
The source-column citations in D2's seventeen-module step-3 move table retain
`327665f3966cb66987c726a6059470e9791e9cce` unless a row names another revision; they identify the source before relocation.
Destination paths, interfaces and tests below are requirements, not claims of existing implementation.
The decision takes effect only when adopted. ADR-0138 is also Proposed at this revision
(`docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:3`).

## Amendment 1 (2026-10-30) — two more modules relocate whole at step 3

Line citations not attributed to a named revision are re-derived at `5aaacb6d9bc4f95535c8761951ed404718df5c0b`.

Purpose: add two modules to D2's step-3 whole-module moves, so that no module moved at step 3 imports the retained CLI package and the schedule parsing that the CLI and Studio share has one owner.

**Context.** D2 has two gaps.

At `04e03ffef292f1dad08549cdbf23b53f9b1d5644`, first, `lionagi/cli/_logging.py` has no D2 row, yet two whole modules that D2 moves import it. `lionagi/cli/_providers.py` has twelve indented lazy imports inside functions: lines 163 and 267 import `progress`; lines 711, 783, 806, 823, 840, 853, 869, 972, 1088 and 1099 import `warn`. `lionagi/cli/_runs.py` has one indented lazy import at line 731, `from lionagi.cli._logging import warn`. The file is also listed as a residual CLI file in D2's step-6 list (line 251), so the list and the move set disagree. After step 3, `_providers` and `_runs` live in `lionhub.orchestration`. Without a row, their imports would resolve through the retained `lionagi.cli` parent row into the CLI package, which D2 exists to prevent.

Second, the in-place preparation creates a private module, `lionagi/cli/_schedule_parsing.py`. It does not exist at 04e03ffe. Its content is the shared schedule command parsing that ADR-0138's 'Shared command parsing' row allocates: flow-option declarations, the create-request builder, the schedule subparser, base-URL resolution, timeout wording, schedule reason normalization and flag suggestion. ADR-0138 places schedule services under `lionhub.orchestration.schedule`, and this parsing module is the first of them.

**Decision.**

1. `lionagi/cli/_logging.py` is a ninth complete source module. It moves during step 3 to `lionhub.orchestration.console`, under the same rules as the other eight: one exact old-module-prefix MOVED row, the first containing release as `deprecated_in`, `2.0.0` as `removed_in`, no forwarding file at the source path, and module identity kept. The module holds the channel names re-exported from core, the bare, error and warning formatters, the lazy stderr handler, channel setup, and `configure_cli_logging` with its library-logger list. It imports only the standard-library modules `logging` and `sys` and the core module `lionagi._log_channels`. It imports nothing from `lionagi.cli` or `lionhub.serve.cli`, so it carries no CLI dependency to its new location.

2. `lionagi/cli/_schedule_parsing.py` is created by the in-place preparation. This is a requirement, not a claim about the current tree: at 04e03ffe the file does not exist, and the parsing it will hold is still in `lionagi/studio/cli.py`. The module moves whole during step 3 to `lionhub.orchestration.schedule.parsing`, the first part of the `lionhub.orchestration.schedule` services. It takes one exact old-module-prefix row under the same rules as item 1.

3. The whole-module count becomes ten. The step-6 residual set falls from 38 files to 37 because `_logging.py` leaves it. The 46-file inventory partitions as nine existing whole modules plus 37 residual files. The created parsing module is not in that inventory.

4. Both rows gate step 3 only. The preparatory extractions happen in place first and are not changed by this amendment. The specific rows keep `lionagi.cli._logging` and `lionagi.cli._schedule_parsing` resolving to their new owners, not to nonexistent `lionhub.serve.cli` module paths.

5. The shared-closure bullet on formatter setup in D2 is revised, because the formatter configuration now moves whole rather than staying with the CLI (edit B6 below).

**What it guarantees.**

- Once rewritten, the moved modules import no `lionagi.cli` or `lionhub.serve.cli` code. The twelve lazy imports in `_providers.py` and the one in `_runs.py` use the new console path.
- Channel logger names, the library-logger names and their levels are unchanged.
- Module identity is kept, and one module owns `configure_cli_logging`. No facade copies bindings.

**What it does not guarantee.**

- It does not change formatting, channel behavior or output.
- It does not set release strings or change the step-6 parent row.
- It does not change the other importers of `_logging`. At 04e03ffe, 25 files under `lionagi/` import it: the two whole modules above and 23 files that stay in `lionagi/cli/` until step 6. Step 3 rewrites those 23 imports to the new path, as for the other whole modules (relocation and import rewrites only, line 86); nothing else in them changes.
- It does not change the preparatory extraction boundaries.
- It does not decide console-script ownership. D1 and D5 remain Proposed.

**Verification.** Each check fails without this change.

- Partition check, extended from the step-6 list test: fails if a file appears both in a whole-module row and in the residual list, or in neither. While `_logging.py` remains in the residual list, the nine rows and the 38-file list overlap on that file.
- Import boundary, extending `test_step3_shared_dependency_closure` to the ninth and tenth modules: a static check covering relative, local, type-only and literal dynamic imports. It requires that `lionhub/src/lionhub/orchestration/console.py` import only the standard library and `lionagi._log_channels`, and that `lionhub.orchestration.schedule.parsing` import no execution handler and no `lionagi.cli`, `lionhub.serve.cli` or `lionagi.studio` module.
- Moved-caller check: no module under `lionhub/src/lionhub/orchestration` imports `lionagi.cli._logging`, `lionhub.serve.cli._logging`, `lionagi.cli._schedule_parsing` or `lionhub.serve.cli._schedule_parsing`. The thirteen lazy import sites use `lionhub.orchestration.console` or the new parsing path. The check fails if any site keeps the old path.
- Rows and identity, extending `test_move_table_handles_module_and_package_rows`: in fresh processes, old-first and new-first imports of `lionagi.cli._logging` and `lionagi.cli._schedule_parsing` yield one module object each and one deprecation warning on the old path. Without the specific rows, the parent row would resolve `lionagi.cli._logging` to a nonexistent `lionhub.serve.cli._logging`, so the check fails.
- Logger names, in `test_preserved_logger_names`: the four channel logger names and the library-logger set are unchanged.
- Consumers, in `test_shared_state_has_one_owner`: `lionagi/studio/cli.py`, `lionagi/cli/machine_schedule.py` and `lionagi/cli/main.py` import the parsing declarations from the new path only. The check fails if a copy of any declaration remains in one of them.

## Amendment 2 (2026-11-03) — relocate the in-place orchestration parser as one module

**Context.** Amendment 1 describes the schedule parsing preparation as follows (`docs/adr/ADR-0139-cli-package-location-and-console-script-ownership.md:27`, `b9c6115a`):

> Second, the in-place preparation creates a private module, `lionagi/cli/_schedule_parsing.py`. It does not exist at 04e03ffe. Its content is the shared schedule command parsing that ADR-0138's 'Shared command parsing' row allocates: flow-option declarations, the create-request builder, the schedule subparser, base-URL resolution, timeout wording, schedule reason normalization and flag suggestion. ADR-0138 places schedule services under `lionhub.orchestration.schedule`, and this parsing module is the first of them.

The D2 whole-module table repeats that ownership (`docs/adr/ADR-0139-cli-package-location-and-console-script-ownership.md:220`, `b9c6115a`):

> | `lionhub/src/lionhub/orchestration/schedule/parsing.py` (created by the in-place preparation; absent at 04e03ffe) | `lionhub.orchestration.schedule.parsing` | Entire module: flow-option declarations, create-request builder, schedule subparser, base-URL resolution, timeout wording, schedule reason normalization and flag suggestion. Imports no execution handler. |

That allocation conflates two parsers. At `4af5b0a9`, the scheduler derives reserved **`li o flow`** option strings by importing `add_orchestrate_subparser` from `lionagi.cli._orchestrate_parsing` and selecting its flow parser (`lionhub/src/lionhub/orchestration/scheduler/subprocess.py::_reserved_flow_flags`). `lionagi/cli/_schedule_parsing.py` has no reference to `_orchestrate_parsing`, `add_orchestrate_subparser`, or `_reserved_flow_flags` at this revision. The orchestration parser and MCP option helper are already in a separate in-place file (`lionagi/cli/_orchestrate_parsing.py:7@4af5b0a9`, `lionagi/cli/_orchestrate_parsing.py:10@4af5b0a9`, `lionagi/cli/_orchestrate_parsing.py:41@4af5b0a9`, `lionagi/cli/_orchestrate_parsing.py:174@4af5b0a9`, `lionagi/cli/_orchestrate_parsing.py:398@4af5b0a9`–`lionagi/cli/_orchestrate_parsing.py:399@4af5b0a9`). The retained orchestration adapter reexports both helpers (`lionagi/cli/orchestrate/__init__.py:26@4af5b0a9`–`lionagi/cli/orchestrate/__init__.py:27@4af5b0a9`). The line numbers are at `4af5b0a9d16f20ea3328ef4555926af6b66b71ad`.

**Decision.**

1. Add an eleventh D2 whole-module row: `lionagi.cli._orchestrate_parsing` → `lionhub.orchestration.flow.parsing`. The whole module supplies orchestration parser construction, including `li o flow` option declarations and `_add_mcp_config_args`; command dispatch and execution stay in the adapter. This destination is the public owner already assigned to orchestration parsing by the existing shared-definition row (`ADR-0139:236`, `b9c6115a`), avoids a second owner and sits beside `lionhub.orchestration.flow.checkpoint`. Replace that shared-definition row with the whole-module row rather than allocating it twice.
2. Correct the two quoted allocations: the schedule parsing row owns the schedule parser, create-request builder, base-URL resolution, timeout wording, schedule reason normalization and flag suggestion. The orchestration parser owns the base `li o flow` declarations. The scheduler derives its reserved flag set from that one parser; no copied or hand-maintained flow flag table is introduced. The current scheduler is the consumer; this decision does **not** assert that `_schedule_parsing` currently imports it.
3. The new row follows the other whole-module moves: one exact old-module-prefix `MOVED` row, `deprecated_in` equal to the first release containing the move, `removed_in` `2.0.0`, no forwarding source file, one old/new module identity and one deprecation warning for an old-path import. Rewrite in-repository callers to the canonical destination in the move, including the scheduler and retained orchestration adapter, while keeping old adapter exports bound to the same function objects. The sole current cross-module dependency of `_orchestrate_parsing` is `._providers.add_common_cli_args` (`lionagi/cli/_orchestrate_parsing.py:7@e1a5568e`); rewrite it to the existing `lionhub.orchestration.spawn` owner when moved. Standard-library imports remain permitted.
4. Extend the D2 closure rule so `lionhub.orchestration.schedule.parsing` **may** import `lionhub.orchestration.flow.parsing`. This is an allowance, not a requirement to add an import. It still must not import execution handlers, `lionagi.cli`, `lionhub.serve.cli` or `lionagi.studio`; orchestration parsing likewise imports no execution handler or retained CLI/Studio adapter. The boundary test resolves relative, local, type-only and literal dynamic imports; a permitted edge must not become an allowance for arbitrary flow modules or adapters.
5. The complete-module count becomes eleven, not ten. Both `_orchestrate_parsing` and `_schedule_parsing` are products of in-place preparation and are absent at the historical 04e03ffe inventory; the historical partition remains nine original whole modules plus 37 original residual files. Catalog-first order, D1/D5's pending decisions and the other move rows are unchanged. The change is a record amendment; **no source move takes place until step 3**.

**Verification required with the step-3 move.**

- Extend `test_move_table_handles_module_and_package_rows` and `test_specific_cli_rows_survive_parent_move`: assert the exact new row precedes/overrides the eventual parent resolution, old-first and new-first imports return the same module and functions, one old-path warning, expected `deprecated_in`/`removed_in`, no old on-disk file, and unchanged reload/patch behavior. Exercise no parent row and the later parent row; a missing exact row must fail. Preserve existing persisted-name and class-path checks where applicable.
- Extend `test_step3_shared_dependency_closure` to admit the one named schedule-parsing → flow-parsing edge and reject an execution handler, old private CLI/Studio path, or an unapproved sibling. Cover static, relative, local, type-only and literal dynamic import forms; include a negative fixture for each forbidden category and a positive fixture for the permitted edge. Require flow parsing's only non-stdlib cross-module import to be `lionhub.orchestration.spawn`; no reverse dependency to scheduler or Studio.
- Prove scheduler's `_reserved_flow_flags` still derives the option strings from the moved flow parser, including helper-provided options, and rejects a colliding playbook argument; an added parser option must appear without another hand-maintained list. Keep the existing parser and adapter identity checks (`lionhub/tests/lionhub_tests/serve/cli/orchestrate/test_import_surface.py::test_orchestrate_parser_construction_lives_in_the_parsing_module`, `4af5b0a9`) adapted to the canonical path. Verify behavior on the old and new names without an actual network or launched process.
- Carry moved tests under the hub test layout, the import-graph/persisted-name findings, generated inventories, D6 move evidence, changelog, and any test-enforced citation repair required by ADR-0136 D6.

## Amendment 3 (2026-11-03) — relocate the in-place inspection module as one module

**Context.** D2 assigns the status constants and entity-resolution helpers in `lionagi/cli/status.py` to `lionhub.orchestration.inspection`, keeping presentation and command handling in the CLI adapter (`docs/adr/ADR-0139-cli-package-location-and-console-script-ownership.md:265`, `2a0253b1`). At this revision the in-place extraction is already complete: `lionagi/cli/_inspection.py:23@8ed68552`–`lionagi/cli/_inspection.py:38@8ed68552` owns the status values and exit codes, and `lionagi/cli/_inspection.py:44@8ed68552`–`lionagi/cli/_inspection.py:265@8ed68552` owns the resolution helpers. `lionagi/cli/status.py:17@8ed68552`–`lionagi/cli/status.py:29@8ed68552` imports the shared names and retains the status command implementation from `lionagi/cli/status.py:41@8ed68552` onward. This amendment changes the relocation unit, not those behaviors or the ownership allocation. The line numbers are at `8ed68552b364819efe66ba96f047294d746998bf`.

**Decision.**

1. Add a twelfth step-3 whole-module row: `lionagi.cli._inspection` → `lionhub.orchestration.inspection`. Move the entire in-place module, including its status values, exit codes, compiled run-ID pattern and lookup helpers. Its current relative dependency on `lionagi.cli._util` goes to the already allocated `lionhub.orchestration.job` owner. Keep `status.py` as the CLI adapter and keep every binding it exposes at the move base bound to the same objects. Do not reintroduce the earlier private helper aliases.
2. The move has one exact old-module-prefix `MOVED` row, deprecated in the first release containing the move and removed in 2.0.0; there is no forwarding source file. Old and new module imports name one object, including the pattern, constants and monkeypatchable bindings. Rewrite in-repository callers to the new path. Checkpoint resolution uses the moved inspection service rather than the retained CLI adapter; inspection must not import the CLI or Studio adapters or execution handlers.
3. Replace D2's `status.py` shared-definition extraction row with the whole `_inspection.py` row: the extraction named there is already done in place, and only the relocation remains. Keep `status.py` in the residual CLI set. `_inspection.py` is absent at both `1717674a` and `04e03ffe`, and the source-HEAD `1717674a` partition of nine original whole modules and 37 original residual files remains unchanged. Amendment 2 item 5's partition counts the 46 files at `1717674a`; `04e03ffe` also holds `lionagi/cli/_notify_outcomes.py`, created after the source HEAD as an inactive recorder, which joins the residual CLI set and moves with step 6. The runs move rewrites its `RunDir` import to the canonical runs owner; when notification routing is wired to the recorder, that change revisits the allocation. Amendment 2's eleven whole modules become twelve; catalog-first ordering, D1 and D5's pending decisions and the other move rows are unchanged.
4. This amendment does not change status behavior, exit codes, resolver precedence, class identities, state semantics, executable ownership or the 2.0 date. The actual move carries the checks and evidence required by ADR-0136 D6, including the tests moved into LionHub, compatibility and import graph, the applicable persisted-name fixtures, the changelog and any test-enforced citation repair.

**Verification required with the move.**

- Check the exact row and the longer-prefix rule with the later CLI parent row in either order; require no old file and exercise old-first/new-first fresh imports, warning, reload, function and module identity, and a patch made through the old name. Check the old pickled function reference using a synthetic fixture.
- Check that the retained `status` adapter's imported bindings are the same objects as the canonical inspection definitions, and that its former private aliases remain absent. Check `AmbiguousIdError` remains the job service's existing class and is caught by the status/wait/control paths.
- Check the moved module's import closure against the new package location, with static, relative, local, type-only and literal-dynamic import probes. Explicitly refuse retained `lionagi.cli`, `lionhub.serve.cli` and Studio adapter dependencies; show that the guard rejects a forbidden import and accepts the allowed job service. Relative probes must be resolved relative to `lionhub.orchestration`, not the old `lionagi.cli` package.
- Exercise lookup, ambiguous-prefix and status integration behaviors with their existing tests and move module-only tests to the LionHub test tree. Run the compatible predecessor stack and required gates before publication.

## Amendment 4 (2026-11-04) — allocate the in-place shared service modules

**Context.** At `8ed68552`, the step-3 D2 table assigns the kill, team, engine and mirror shared definitions to LionHub, leaving each command adapter in the CLI. By that revision these definitions had been extracted in place into five modules. Those modules are absent at both historical source revisions `1717674a` and `04e03ffe`; neither the original partition nor the current whole-module table allocates them. Allocate each explicitly before the step-6 residual CLI move. This changes the relocation units; service behavior is to be preserved, and the cold-import closure of each move is measured per the verification list below.

**Decision.**

1. Add these five whole-module step-3 rows. Their destinations are the existing D2 owners, except that the configuration-only mirror settings receive their own sibling module so importing settings does not initialize the mirror service:

   | Source module at `8ed68552` | Canonical step-3 destination | Scope and retained adapter |
   | --- | --- | --- |
   | `lionagi.cli._engine_definitions` | `lionhub.orchestration.engine_definitions` | All kind metadata and the class loader; retain `engine.py` command parsing and execution. |
   | `lionagi.cli._kill_service` | `lionhub.orchestration.kill` | The full process-identity, signalling, cancellation-persistence and degraded-run service; retain `kill.py` command selection, parsing and presentation. |
   | `lionagi.cli._mirror_service` | `lionhub.serve.mirror` | The full mirror implementation, its constants and state; retain `mirror.py` argument handling, `_run` and `run_mirror`. |
   | `lionagi.cli._mirror_settings` | `lionhub.serve.mirror_settings` | The stdlib-only mirror configuration and its import-time validation; it must not import either the mirror service or Studio. |
   | `lionagi.cli._team_service` | `lionhub.orchestration.team` | The full team JSON reader; retain other `team.py` command functions. |

2. Each row has one exact old-module-prefix `MOVED` entry, with the first release containing that move as `deprecated_in`, and `2.0.0` as `removed_in`; no forwarding source file remains. Old and canonical imports resolve to one module object. Keep the actual adapter bindings present at the move base bound to the corresponding original service objects; do not recreate previously removed private adapter aliases. Retained command adapters remain separate modules with their own patchable globals. Preserve the single engine `KIND_META` dictionary, mirror settings and mirror state, existing logger names, exception/class identity and service-side monkeypatch behavior.

3. These rows replace the corresponding shared-definition relocation work for kill, team, engine and mirror in D2; they do not duplicate the functions or move their command adapters. Settings move before or with the mirror service. The mirror service rewrites its settings, console and lazy project imports to their canonical owners; the kill service rewrites console, job and lazy runs imports. These dependencies must be available in the compatible predecessor stack or the same change; preserve lazy import timing and exercise the resulting closure rather than assuming an independent release order. Rewrite all in-repository callers, including Studio, to canonical paths. No shared service may depend back on a retained CLI or Studio adapter.

4. The historical `1717674a` partition of nine original whole modules and 37 original residual files remains a historical count. Amendment 3's twelve step-3 whole modules become seventeen, including these five subsequently created modules. `_notify_outcomes` remains in the residual set under Amendment 3. The catalog remains first, and D1, D5, the other step order, CLI registration, ownership of `li`, behavior and the 2.0 date are unchanged. The historical evidence and its revision stay unchanged; D2 records the current allocation.

5. Each actual move carries ADR-0136 D6 evidence, the applicable persisted-name assessment, the repository's generated boundary and compatibility records, documentation, its changelog and any enforced citation repair. Service-only tests move into the LionHub test layout; mixed CLI and Studio integration tests stay with their callers and retain coverage. This amendment does not itself move source.

**Verification required at each move.**

- Exercise the exact specific `MOVED` row against the later CLI-parent row in both orders: old-first and new-first fresh imports, warning, reload, module and callable identity, patch propagation, and absence of an old source file. Use synthetic persisted old-path function/class references where applicable, including mirror `_FileState`; do not inspect user stores. Check every adapter's actual retained bindings and its separately patchable local names.
- Run static, relative, local, type-only and literal-dynamic import-closure checks resolved from each *new* package; show that the boundary guard rejects a forbidden CLI/Studio adapter edge. Verify the existing runs/kill interaction using the real compatible stack and synthetic state, including any cycles and lazy imports, not merely a static list of top-level imports.
- Also test each canonical import in a fresh process including every parent package initializer, with unavailable optional dependencies and initialization cycles where applicable. The existing `lionhub.orchestration` parent eagerly loads `patterns`, which imports agent, casts and operations and constructs a `FieldModel`; a leaf-only import scan cannot prove that moving a currently lightweight service preserves its cold-import behavior. Measure the before/after import closure and side effects. If preserving the current contract requires a lazy parent or other prerequisite, obtain a separate maintainer ruling and land that prerequisite without hiding it in the mechanical move.
- Engine/team: check shared `KIND_META` identity and mutations, loader identity, Studio and CLI callers, team reader locking/error behavior, and that removed engine aliases stay absent. Keep adapter-local loader patches distinct from service-module patches.
- Kill: check service exception identity in the Studio coordinator, old-name patches, refusal and process-identity behavior, persistence/degraded-run races, and both CLI and Studio cancellation paths, using synthetic fixtures and mocked processes.
- Mirror: check settings-only import does not load mirror or Studio, current default/zero/negative configuration behavior, the one shared preview setting, service state and logger name, CLI reexports, Studio lazy startup, and mocked transcript/database integration. Resolve the service's lazy project edge to the canonical owner. Update test source-location and defining-module assertions to reflect the move while retaining identity assertions.
- Establish focused test collection and moved-test parity, run the applicable predecessor stack and gates, and account for all changed call sites, persisted-name references and generated records in the move report. These are requirements, not claims that the future move has passed them.

## Amendment 5 (2026-11-13) — the CLI package is lionhub.serve.cli

**Status**: Accepted.

**Context.** ADR-0136 A4 item 6, B2 step 6 and D7 place the CLI with LionHub's other front ends
under `serve`. This amendment adopts that layout, with the CLI package at
`lionhub/src/lionhub/serve/cli/`.

Changing the path now costs nothing. At `ad5c45eb4` no part of the CLI body has moved: `lionagi/cli/`
still holds the command modules, and `li` still targets `lionagi.cli.main:main`. `lionhub.cli` holds
only the command catalog and the `studio` and `schedule` command adapters at that revision
(`lionhub/src/lionhub/cli/catalog.py`, `lionhub/src/lionhub/cli/schedule.py`,
`lionhub/src/lionhub/cli/studio.py`). No release contains them, because 0.37.0 was cut before the
catalog moved. Under ADR-0136 D6, a `lionhub` path becomes public with the first release that ships
it. Until that release the path can change with no compatibility row. After it, the same change would
cost one row for every module.

**Decision.**

1. The CLI's canonical package is `lionhub.serve.cli`, a package. The console target is
   `lionhub.serve.cli.main:main`, and the module command is `python -m lionhub.serve.cli`. Every
   canonical `lionhub.cli` path in this record is read as the same path under `lionhub.serve.cli`.
   This covers D1 to D7, the Tests section, Amendments 1 to 4 and the concern table, including the
   parent row and the two command adapters in D2, the D5 ownership table and the D7 citations. D1
   records the earlier rationale alongside the canonical commands.
2. The files under `lionhub/src/lionhub/cli/` move to `lionhub/src/lionhub/serve/cli/` in a change
   that lands before any release that contains them. That change rewrites every repository reference
   to the new path, including the five lazy forwards in `lionagi._auto`. They get no compatibility
   row, because no release will have shipped them. The same change adds a test that fails while
   `lionhub/src/lionhub/cli` exists. In `.github/workflows/release.yml`, the `deploy` job declares
   `needs: [source, test]`, so the tests must pass before the wheel can be published. This change
   may land before step 6.
3. The step-6 change moves the CLI body into `lionhub.serve.cli` and adds one row, `lionagi.cli` to
   `lionhub.serve.cli`, with its first release as `deprecated_in` and `2.0.0` as `removed_in`. The
   existing rows for named `lionagi.cli` modules keep their own destinations. The step-6 change tests
   each of them against the broad row in both import orders, as Amendment 4's verification list
   requires for the specific rows.
4. `serve` holds every front end through which lionagi is used from outside a Python program: the
   CLI, the daemon and the MCP server. D1 gave `lionhub.serve` a narrower, server-only meaning; that
   meaning no longer applies, and the change that moves the command catalog to `lionhub.serve.cli`
   makes `lionhub/src/lionhub/serve/__init__.py` state the wider one. D1
   counted a shorter module invocation for `lionhub.cli`; that is given up. In "Alternatives
   considered", "Keep the draft's lionhub.serve.cli destination" is the chosen form from this
   amendment on.
5. Every `li` start imports `lionhub/src/lionhub/serve/__init__.py`, so the serve package initializer
   imports nothing: no MCP server, no daemon and no other `serve` subpackage. A fresh-process test
   imports `lionhub.serve.cli.main` and asserts that no module under `lionhub.serve.mcp` and no daemon
   module is in `sys.modules` afterward. The change in item 2 adds this test for
   `lionhub.serve.cli.catalog`; the step-6 change extends it to `lionhub.serve.cli.main`.
6. ADR-0136 A4 item 6, B2 step 6 and D7 spell the destination `serve/cli`. Those spellings stand as
   written, and D1's amendment of them is withdrawn. Apart from the path, D2 to D7 and Amendments 1 to
   4 are unchanged, and D5 and the 2.0 date remain open.

**Failure tests:** `test_no_lionhub_cli_package_directory` (item 2) and
`test_serve_cli_import_loads_no_server` (item 5).

## Amendment 6 (2026-11-16) — share command declarations across front ends

**Status**: Accepted.

**Context.** D3 describes the CLI catalog delivered in step 3. MCP builds
parameter schemas by importing that catalog and realizing a CLI handler to obtain
its parser. [ADR-0122 D2](ADR-0122-feature-boundaries-and-optional-runtime-profiles.md#d2-composition-roots-own-selection-contracts-own-reuse)
assigns reusable argument parsing to contracts or authoring adapters. This
amendment supersedes D3's seed and token-index ownership and its MCP catalog
import. D3 continues to govern CLI startup and selected-handler realization.
At this revision, MCP projection still imports the CLI catalog and realizes a
CLI handler for its parser, with the supersession of D3's MCP catalog import
taking effect at the cutover in item 5.

**Decision.**

1. `lionhub.serve.commands` owns the ordered command seeds, one token index, the
   lookup functions and lazy parser bindings keyed by canonical seed name. This
   is the complete declaration package. The bindings cover every canonical seed
   exactly. Missing and extra keys are errors. Each parser body, default,
   converter and other dependency belongs to a named feature contract or
   authoring adapter below the composition roots. A default used by a handler
   and parser has one definition in that owner, including the runs, monitor and
   stats defaults. The implementation documents the owner and dependency closure
   for every seed factory (22 at this revision). Under Amendment 5 item 5, the
   `lionhub.serve` initializer remains import-free.
2. `lionhub.serve.cli.catalog` references the same token index and re-exports the
   same lookup function objects. The index is read-only in production and the
   declaration package exposes no mutation API. The boundary test inserts and
   removes a temporary alias through the CLI reference and observes each change
   from CLI main, machine classification and MCP projection. ADR-0122 D2 rule 6
   still requires separate work to compose two isolated applications with
   different feature sets in one process.
3. A seed's `module` string is opaque declaration data. Only the CLI loader
   resolves it. The declaration and MCP packages use the canonical seed key for
   parser selection and never import or resolve the handler locator. The CLI
   keeps its root parser options, `CliBuild`, decorated handlers, marker checks
   and registration cache. Each handler's marker uses the shared factory object.
   The public CLI catalog path and existing compatibility forwards preserve
   their identities and warning behavior.
4. The declaration package supplies names and syntax. The feature manifest
   listed in ADR-0122 D2 rule 5 determines which features are available in an
   installation. MCP keeps its own admission policy, including the distinction
   between discoverable parser paths and admitted operations.
5. Land this amendment before or with the first code slice. Cut MCP projection
   over after every enumerated command has a neutral parser factory and reusable
   playbook resolution and parser augmentation have moved below the CLI and MCP
   roots. MCP continues to own schema projection, playbook fingerprints and
   projection errors.

**Verification.**

- Test the opaque locator by refusing handler-locator resolution from
  `lionhub.serve.commands` and `lionhub.serve.mcp`. In a fresh installed MCP
  process, refuse imports of `lionhub.serve.cli` and `lionagi.cli` and their
  descendants before startup. Use the standalone request path for static, base
  flow and resolved playbook help. Enumerate every canonical parser path through
  `available_paths()`, preserve the existing mirror `--since` projection
  refusal, and assert both CLI prefixes are absent from `sys.modules`.
- Verify that inspecting seeds imports no parser factory or handler target.
  Selecting one seed imports only its parser dependency closure. Building its
  parser twice yields independent parser objects and equivalent syntax.
- Verify exact seed and binding coverage, the same factory object in each CLI
  marker, single registration per canonical seed, and refusal of duplicate and
  foreign-module markers. Preserve order, alias identity and visibility, legacy
  import identity and warning targets, and cold CLI help.
- Preserve the distinction among admitted, absent and fenced paths. A newly
  discoverable path does not grant a new MCP operation.

### Size assessment of Amendment 6

**Considered and declined as a way to reduce code size.** At
[854a02f4](https://github.com/ohdearquant/lionagi/commit/854a02f45c1966460dbf4dafb5b1109342d63d2d)
only 11 physical lines repeat across the four matching declarations in the
21 files examined. Extracting all four into helpers would add four lines.
Extracting only the one that saves space would remove two. This assessment
leaves the decision and verification requirements above in force.

| Scope | Files | Physical lines | Argument sites | Repeated lines | Uses | Groups | Net lines removed, all groups | Net lines removed, profitable groups only |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Command and launch paths | 21 | 16,605 | 74 | 11 | 11 | 4 | −4 | 2 |
| Including the flow and fanout parser | 22 | 17,152 | 122 | 26 | 15 | 6 | 5 | 11 |

The scan matches the complete argument lists, including order, defaults and
help, ignoring the receiving parser. It also checks 29 request fields, 18
query parameters and 10 inline MCP properties. Sixteen references already
use named declarations and earn no savings. The repeated arguments are
`--status`, `--machine`, `id` and `--notify-sender`. The second scope adds
`--pack` and `--output`.

For each group, retain the shortest declaration once, allow one line for the
helper definition and one call per use. Subtract those costs from the original
line count. The last column sums only positive results. These are optimistic
estimates for this extraction. They omit imports, spacing, relocation and
compatibility work. No product change follows from the size assessment.

#### Reproduce the counts

Run from a checkout containing the revision below with Git, uv and an installed
project-compatible Python. The script reads Git objects without importing the
package or switching branches. It prints the original amendment, both scans and
the source ranges for the launch paths. The [configuration proposal](https://github.com/ohdearquant/lionagi/issues/3288)
covers feature ownership.

```sh
rev=854a02f45c1966460dbf4dafb5b1109342d63d2d
doc=$(git ls-tree -r --name-only "$rev" docs/adr | grep '/ADR-0139-')
git show "$rev:$doc" | sed -n '209,277p'
uv run --offline --no-project python -I -B - "$rev" <<'PY'
import ast
import collections
import subprocess
import sys

H = "lionhub/src/lionhub/"
R = sys.argv[1]


def read(p):
    return subprocess.check_output(["git", "show", R + ":" + H + p + ".py"]).decode()


paths = """serve/cli/catalog serve/cli/invoke serve/cli/machine serve/cli/main serve/cli/registration
serve/mcp/config serve/mcp/dispatch serve/mcp/projection serve/mcp/verbs
serve/daemon/app serve/daemon/routes serve/daemon/services/admin
serve/daemon/services/engine_runs serve/daemon/services/invocations serve/daemon/services/launches
orchestration/mcp_config orchestration/spawn serve/cli/dispatch serve/cli/engine
serve/cli/orchestrate/__init__ serve/cli/orchestrate/fanout""".split()


def scan(files):
    groups = collections.defaultdict(list)
    total = 0

    def put(kind, name, signature, node):
        groups[kind, name, signature].append((p, node.lineno, node.end_lineno - node.lineno + 1))

    for p in files:
        text = read(p)
        total += len(text.splitlines())
        t = ast.parse(text)
        for n in ast.walk(t):
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "add_argument"
            ):
                key = ast.unparse(n.args[0]) if n.args else "*"
                put("arg", key, tuple(map(ast.dump, n.args + n.keywords)), n)
            if isinstance(n, ast.ClassDef) and "BaseModel" in map(ast.unparse, n.bases):
                for a in n.body:
                    if isinstance(a, ast.AnnAssign):
                        put("body", a.target.id, ast.dump(a), a)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                pairs = list(zip(reversed(n.args.args), reversed(n.args.defaults)))
                for a, v in pairs + list(zip(n.args.kwonlyargs, n.args.kw_defaults)):
                    if isinstance(v, ast.Call) and ast.unparse(v.func) == "Query":
                        put("query", a.arg, (ast.dump(a), ast.dump(v)), v)
            if p != "serve/mcp/verbs":
                continue
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "_own":
                d = n.args[0]
                req = ast.literal_eval(n.args[1]) if len(n.args) > 1 else []
            elif isinstance(n, ast.AnnAssign) and n.target.id.endswith("_SERVER_PARAMS"):
                d = n.value
                req = []
            else:
                continue
            for k, v in zip(d.keys, d.values):
                if k is not None:
                    tag = "reference" if isinstance(v, ast.Name) else "property"
                    put(tag, k.value, (k.value in req, ast.dump(v)), v)
    counts = collections.Counter()
    for (kind, _, _), sites in groups.items():
        counts[kind] += len(sites)
    print(len(files), total, counts)
    gross = uses = helpers = selective = 0
    for (kind, name, _), sites in groups.items():
        if len(sites) < 2:
            continue
        print(kind, name, sites)
        if kind == "reference":
            continue
        spans = [d for p, n, d in sites]
        gross += sum(spans) - min(spans)
        uses += len(sites)
        helpers += 1
        selective += max(0, sum(spans) - min(spans) - len(sites) - 1)
    print(
        "gross, uses, groups, all, positive groups",
        gross,
        uses,
        helpers,
        gross - uses - helpers,
        selective,
    )


scan(paths)
scan(paths + ["orchestration/flow/parsing"])

for p, spans in [
    ("serve/cli/catalog", "36,78;179,188"),
    ("serve/cli/invoke", "352,363"),
    ("serve/cli/dispatch", "399,421;599,638"),
    ("serve/cli/machine", "936,945;954,968;990,1003"),
    ("serve/cli/engine", "177,189"),
    ("serve/cli/orchestrate/__init__", "453,468;581,644"),
    ("orchestration/flow/parsing", "10,173;264,269;346,354"),
    ("orchestration/spawn", "781,942"),
    ("serve/cli/orchestrate/fanout", "167,185;404,421"),
    ("serve/mcp/verbs", "37,48;201,209;261,273;506,514;799,812;1021,1030"),
    ("serve/mcp/projection", "34,34;102,117;186,195;507,525"),
    ("serve/mcp/dispatch", "289,324;740,762;939,947;1344,1397"),
    ("serve/mcp/jobs", "88,93;1735,1748;1879,1879;2039,2043"),
    ("serve/daemon/services/launches", "49,51;91,129;159,180;214,227;250,264;630,665"),
    ("orchestration/scheduler/subprocess", "287,297;337,341;428,432"),
]:
    lines = read(p).splitlines()
    for span in spans.split(";"):
        lo, hi = map(int, span.split(","))
        print(p, span)
        for i in range(lo, hi + 1):
            print(i, lines[i - 1])
PY
```

## Amendment 7 (2026-11-29) — the hub owns li at 2.0, and lionagi[cli] installs it

**Status**: Accepted.

**Context.** D5 was Proposed pending a project decision. The project has decided that the hub
distribution owns `li` from 2.0, on the condition that the core distribution offers an extra that
installs it. As written, D5 names `python -m pip install lionhub` as the one install command for the
working CLI. A user who asks for the CLI by the package name they already know would then get a
core-only install, with nothing in that package's metadata that leads to `li`.

**Decision.**

1. D5 is adopted with the change in item 2. Its ownership table stands: from 2.0 only `lionhub`
   declares `li`, with the target `lionhub.serve.cli.main:main`, and a core-only install has no
   `li` and no stub.
2. From 2.0 the `lionagi` distribution declares an optional dependency group named `cli`. Its one
   requirement is `lionhub` at a version compatible with that `lionagi` release. The exact
   constraint belongs to ADR-0136 D1's distribution release record, like the other version
   constraints in D5. The extra adds no package files and declares no console script: the `li` it
   brings is the one `lionhub` owns. The documented install command for the working CLI is
   `pip install "lionagi[cli]"`. `pip install lionhub` stays correct and installs the same files.
3. The extra makes a metadata cycle: `lionagi[cli]` requires `lionhub`, and `lionhub` requires
   `lionagi`. That both supported installers resolve it is a test in item 5, not an assumption.
4. Nothing changes through 1.x. The one distribution still ships `lionhub` and declares `li`
   (ADR-0136 D1), and this amendment adds no `cli` extra to a 1.x release.
5. One pull request adds the extra, as part of the 2.0 split and before the 2.0 release, and it
   carries the installation tests for these rows, run with real wheels under pip and uv. They join
   D6's table and do not replace any of its rows.

   | Scenario | Required final result |
   | --- | --- |
   | Fresh `lionagi[cli]` 2.0 | Compatible core and hub installed; one hub-owned `li`; basic CLI works. |
   | `pip install -U "lionagi[cli]"` from bundled 1.x | Old script and bundled hub files removed; one hub-owned `li`; no core ownership claim. |
   | `lionagi[cli]` with a compatible hub already installed | Hub left as installed; still one script owner. |
   | Remove hub after installing `lionagi[cli]` | Script and hub files disappear; core remains usable. |

6. D6's row for `pip install -U lionagi` from bundled 1.x stands: that upgrade removes `li`. The
   2.0 release notes and the installation guide give `pip install "lionagi[cli]"` as the command
   that keeps it.

**Failure tests:** `test_cli_extra_installs_hub_owned_li`,
`test_cli_extra_declares_no_console_script` and `test_cli_extra_upgrade_from_bundled_1x`.

## Context

**P1. Code location and executable ownership are different contracts.**
The current project declares `li = "lionagi.cli.main:main"` and packages both import roots
(`pyproject.toml:81`, `pyproject.toml:284`).
ADR-0136 already requires one distribution through 1.x and a separate `lionhub`
distribution depending on core at 2.0. Its release record must establish exclusive
package-file and console-script ownership and test installation transitions
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:425`,
`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:469`).
It explicitly leaves the CLI path, script owner and core-only executable policy open
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:860`).

**P2. Relocating the CLI without extracting shared code preserves the wrong dependency.**
A static AST inventory at the source HEAD finds 46 Python files in `lionagi/cli`,
32 Studio-to-CLI import statements in 14 files, and 11 CLI-to-Studio statements in
four files. These match Amendment 1's counts
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:275`).
Representative edges include shared run persistence, scheduler parser construction,
and schedule declaration/export
(`apps/studio/backend/src/lionagi_studio/operator/coordinator.py::OperatorCoordinator._run_turn`,
`lionagi/studio/scheduler/subprocess.py:279@2a49c9fe`,
`lionhub/src/lionhub/serve/cli/machine_schedule.py::_validate`,
`lionhub/src/lionhub/serve/cli/machine_schedule.py::_export`).

There is additionally a literal dynamic import of the mixed Studio CLI module;
it is not one of the eleven static statements (the `_load_studio` helper at
`lionagi/cli/main.py:32-33@2a49c9fe`).
This paragraph's line numbers are at `2a49c9fe`.
The full 46-file partition is specified in D2.

**P3. Command declarations are not command discovery.**
The populated catalog currently contains 21 canonical commands and a token map;
a decorator only attaches metadata, and loading imports the module of an already
selected seed (`lionagi/_auto.py:143@2a49c9fe`, `lionhub/src/lionhub/serve/cli/catalog.py::_cli_seeds`,
`lionhub/src/lionhub/serve/cli/registration.py::auto_register`, `lionhub/src/lionhub/serve/cli/catalog.py::load_cli_command`).
This paragraph's line numbers are at `2a49c9fe`.
Moving only handlers or decorators would leave fresh startup dependent on a core
catalog or accidental import order. A4 already requires the populated catalog and
selection/loading entry points to leave core before the first command target moves
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:291`).

**P4. Import compatibility cannot establish installer correctness.**
The alias loader supports longest-prefix lookup, module identity and code loading,
but the current table has no CLI row
(`lionagi/_moved.py::MOVED`, `lionagi/_moved.py::_row`,
`lionagi/_moved.py::_AliasLoader.exec_module`, `lionagi/_moved.py::_AliasLoader.get_code`).
A working old script does not prove that an upgrade installed the intended new
entry point or left a single file owner.

**P5. A package move must not restore an older command snapshot.**
ADR-0062 records composition, routing, execution locus, parsing and output
contracts. The current implementation additionally has explicit machine-mode
routing and lazy selected-command construction
(`docs/adr/ADR-0062-cli-command-surface-ownership.md:66`,
`lionhub/src/lionhub/serve/cli/main.py::_run`).
This paragraph's line numbers are at `2a49c9fe`.
Relocation preserves the behavior at this HEAD and subsequent separately adopted
behavior changes.

| Concern | Decision |
| --- | --- |
| Public CLI location | D1 as amended by Amendment 5: `lionhub.serve.cli`, with `lionhub.serve.cli.main:main` as composition root. |
| Shared code and move form | D2: seventeen whole-module moves plus shared-function extraction in step 3; one residual CLI-package row in step 6. |
| Fresh command discovery | D3: `lionhub.serve.cli.catalog` owns the populated catalog and loading APIs. |
| 1.x executable and aliases | D4: `lionagi` remains script owner; its target changes at step 6; old imports survive through 1.x. |
| 2.0 executable and installation | D5, Proposed pending a project decision: `lionhub` alone owns `li`; core-only installs have no `li`. |
| Distribution transition | D6: prove metadata and file ownership across fresh installs, upgrades, removals and rollback. |
| Existing command contract | D7: amend ADR-0062's paths without replacing its behavioral decisions. |

Out of scope:

- Changing command spelling, parsing, output, status codes, execution locus,
  dependency defaults or optional-feature behavior. Actual moves remain relocation
  and import rewrites, as required by ADR-0136 D6 and B2
  (`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:159`,
  `docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:785`).
- The Studio attachment mechanism, application distribution and lifecycle
  corrections. ADR-0138 owns those boundaries; its attachment form remains Proposed
  (`docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:45`).
- A general third-party CLI discovery protocol. Automatic plugin bootstrap is
  expressly deferred (`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:351`).
- Exact release versions, compatibility constraints, platform/installer support and
  artifact publication. ADR-0136 D1's distribution release record owns them
  (`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:475`).

## Decision

### D1 — The public CLI package is lionhub.serve.cli

Amendment 5 adopts `lionhub.serve.cli` and supersedes the earlier choice of `lionhub.cli`. D5
and the 2.0 release date stay Proposed. Under D5, from 2.0 every script that calls `li` depends on
the hub distribution.

The canonical targets from step 6 are:

```text
lionhub/src/lionhub/serve/cli/
    __init__.py
    __main__.py
    main.py
    catalog.py
    schedule.py
    studio.py
    ... remaining command adapters ...

console target: lionhub.serve.cli.main:main
module command: python -m lionhub.serve.cli
```

```python
# Proposed canonical interface: lionhub/src/lionhub/serve/cli/main.py
def main(argv: list[str] | None = None) -> int: ...
```

`__main__` calls `main()` and exits with
its return code, preserving the existing launcher pattern
(`lionhub/src/lionhub/serve/cli/__main__.py::main`).

The CLI composes local commands, observation, launchers and service clients.
It does not require a running daemon merely because it is installed. This follows
ADR-0062's independent execution loci
(`docs/adr/ADR-0062-cli-command-surface-ownership.md:112`).
When D1 was written, `serve` described server processes
(`lionhub/src/lionhub/serve/__init__.py:4@ad5c45eb`). The earlier location gave the operator
surface a sibling package and a shorter module invocation. Amendment 5 now uses `serve` for
the CLI, daemon and MCP front ends.

Amendment 5 item 6 withdraws D1's earlier change to the `serve/cli` spelling in ADR-0136 D7,
A4 item 6 and B2 step 6. The adopted package remains under `lionhub/`, as required by D7's
generic-name rule for `lionhub/src/`.

**Failure tests:** `test_cli_canonical_target` and
`test_cli_module_invocations_in_fresh_processes` fail if the package, target,
relative imports, argument handling or exit propagation differs from this contract.

### D2 — Shared implementations leave before the remaining CLI package

Follow Amendment 2 B2's order. The catalog moves first within step 3.
Preparatory extraction is separate from each mechanical move; no service behavior
changes are hidden in a relocation. Steps 4 and 5 retain their scheduler and daemon
boundaries, and step 6 moves the remaining CLI
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:135`).

**Seventeen complete source modules move during step 3:**

| Source before relocation (line numbers are at `327665f3966cb66987c726a6059470e9791e9cce`) | Step-3 destination | Scope |
| --- | --- | --- |
| `lionagi/cli/_argtypes.py:23@327665f3` | `lionhub.orchestration.arguments` | Entire module, including both argument classes. |
| `lionagi/cli/_code_identity.py:55@327665f3` | `lionhub.serve.diagnostics` | Entire module, including its snapshot and diagnostic helpers. |
| `lionagi/cli/_engine_definitions.py:19@327665f3` | `lionhub.orchestration.engine_definitions` | Entire kind registry and class loader; retain engine command parsing and execution. |
| `lionagi/cli/_kill_service.py:42@327665f3` | `lionhub.orchestration.kill` | Entire process identity, signalling, cancellation and degraded-run service; retain kill command selection and presentation. |
| `lionagi/cli/_mirror_service.py:43@327665f3` | `lionhub.serve.mirror` | Entire mirror service and state; retain mirror command handling. |
| `lionagi/cli/_mirror_settings.py:16@327665f3` | `lionhub.serve.mirror_settings` | Entire stdlib-only mirror settings module; move before or with the mirror service. |
| `lionagi/cli/_team_service.py:16@327665f3` | `lionhub.orchestration.team` | Entire shared team JSON reader; retain other team commands. |
| `lionagi/cli/_inspection.py:1@327665f3` (created by the in-place preparation; absent at 1717674a and 04e03ffe) | `lionhub.orchestration.inspection` | Entire module, including status constants, exit codes and entity-resolution helpers; retain status command presentation in the CLI adapter. |
| `lionagi/cli/_logging.py:1@327665f3` | `lionhub.orchestration.console` | Entire module: the channel names re-exported from core, the bare, error and warning formatters, the lazy stderr handler, channel setup, and `configure_cli_logging`. Imports only the standard library and `lionagi._log_channels`. |
| `lionagi/cli/_mcp_resolve.py:22@327665f3` | `lionhub.orchestration.mcp_config` | Entire module and its resolution data type. |
| `lionagi/cli/_orchestrate_parsing.py:1@327665f3` (created by the in-place preparation; absent at 04e03ffe) | `lionhub.orchestration.flow.parsing` | Entire module: orchestration parser construction and its MCP-argument helper; retain command dispatch and execution wrappers. |
| `lionagi/cli/_project.py:19@327665f3` | `lionhub.orchestration.project` | Entire module and project-detection helper closure. |
| `lionagi/cli/_providers.py:184@327665f3` | `lionhub.orchestration.spawn` | Entire module: construction, profiles, and common argument declarations. |
| `lionagi/cli/_runs.py:37@327665f3` | `lionhub.orchestration.runs` | Entire module, including its sole run-allocation and persistence state. |
| `lionagi/cli/_schedule_parsing.py:1@327665f3` (created by the in-place preparation; absent at 04e03ffe) | `lionhub.orchestration.schedule.parsing` | Entire module: create-request builder, schedule subparser, base-URL resolution, timeout wording, schedule reason normalization and flag suggestion. Imports no execution handler. |
| `lionagi/cli/_util.py:14@327665f3` | `lionhub.orchestration.job` | Entire module: status codes, invocation state, process identity and entity lookup. |
| `lionagi/cli/orchestrate/_checkpoint.py:21@327665f3` | `lionhub.orchestration.flow.checkpoint` | Entire module and checkpoint state. |

Each row above becomes one exact old-module-prefix row in `MOVED`, with the first
release containing that move as `deprecated_in` and `2.0.0` as `removed_in`.
No forwarding file remains at those seventeen source paths. This preserves module
identity, including mutable globals: the current run allocation and invocation
state live in `_runs` and `_util`
(`lionhub/src/lionhub/orchestration/runs.py::_ALLOCATED_RUN_ID`, `lionhub/src/lionhub/orchestration/job.py::_allocation_lock`).
Copying these bindings into a facade is not equivalent.

**Shared definitions extracted from modules that retain CLI adapters:**

| Source at this HEAD | Step-3 public owner | Extraction; retained adapter |
| --- | --- | --- |
| `lionagi/cli/orchestrate/_orchestration.py:2137@1717674a` (at `1717674a`) | `lionhub.orchestration.runs` | `register_branch_hook` and its dependency on the same message-handler implementation; retain the orchestration execution adapter. |

This historical extraction has already happened in place: at the citation reference,
`register_branch_hook` is defined in `lionagi/cli/_runs.py:1922@feb2f032` and imported by the
orchestration adapter (`lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py::register_branch_hook`). It moves with the
whole `_runs` module above, not as a second extraction or a duplicate implementation.
The retained adapter keeps its binding to the same function after the move. The line numbers are at `feb2f0325c00cb1457f6a19514286af3744d6949`.

The table fixes ownership and the source groups, not new command semantics.
Extraction introduces public service names for private helpers used across the
boundary; old callable/class exports retained by a mixed module refer to the
same implementation. Mutable state has one service owner. CLI registration
decorators remain on the adapter functions defined in the catalog's selected
module: a reexported decorated handler is not a replacement for a correctly
defined adapter, because the existing loader checks the defining module and
exactly one matching marker (`lionhub/src/lionhub/serve/cli/catalog.py::load_cli_command`).

The shared dependency closure is part of step 3:

- `_runs` uses the moved MCP resolution type, project resolver, job utilities
  and shared process-identity helper
  (`lionagi/cli/_runs.py:24@5efc2c75`, `lionagi/cli/_runs.py:37@5efc2c75`,
  `lionagi/cli/_runs.py:1499@5efc2c75`, `lionagi/cli/_runs.py:2053@5efc2c75`,
  `lionagi/cli/_runs.py:2273@5efc2c75`). The line numbers are at `5efc2c754c0518bb1a0e3234a58f282c6ace53e3`.
- Checkpoint resolution uses public inspection services instead of the retained
  status adapter (`lionagi/cli/orchestrate/_checkpoint.py:242@2ced5e58`). The line numbers are at `2ced5e58fedc35c2b14eb03fa682f6d32569a64b`.
- Shared code and Studio use the existing neutral log emitters. Their identity
  already comes from `lionagi._log_channels`. The formatter configuration in
  `lionagi/cli/_logging.py` (lines 10 and 91 at 04e03ffe) moves whole to
  `lionhub.orchestration.console` during step 3 (row above); the CLI imports it from there.
- Mirror settings become wheel-owned before or with mirror extraction, preserving
  the current configuration value and defaults rather than importing application
  configuration (`lionagi/cli/_mirror_settings.py:16@feb2f032`;
  `lionagi/cli/_mirror_service.py:28@feb2f032`;
  `docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:168`). The line numbers are at `feb2f0325c00cb1457f6a19514286af3744d6949`.
- Shared parser construction must not import execution handlers. At `1717674a`, the scheduler
  reaches the full orchestration adapter for this parser
  (`lionagi/studio/scheduler/subprocess.py:279@1717674a`,
  `lionagi/cli/orchestrate/__init__.py:29@1717674a`, `lionagi/cli/orchestrate/__init__.py:425@1717674a`). The line numbers are at `1717674a2140d3571fcb90e3f68204845048ef80`.
  - At the citation reference it imports the in-place orchestration parser directly
  (`lionagi/studio/scheduler/subprocess.py:251@2ced5e58`); the parser and MCP argument helper live in
  `lionagi/cli/_orchestrate_parsing.py:42@2ced5e58` and `lionagi/cli/_orchestrate_parsing.py:10@2ced5e58`, and the adapter reexports them at
  `lionagi/cli/orchestrate/__init__.py:27-28@2ced5e58`. The line numbers are at `2ced5e58fedc35c2b14eb03fa682f6d32569a64b`. The scheduler continues to derive its reserved
  flow flags from that parser, and the retained adapter keeps those same function bindings.

In step 3, after catalog creation, extract the wheel-owned adapters
`lionhub.serve.cli.schedule` and `lionhub.serve.cli.studio` from the mixed
`lionagi.studio.cli` module and reseed their catalog targets. The former
uses public schedule parsing/validation/export services and daemon client helpers;
the latter alone selects the retained application. Their old exports remain
available in the retained Studio module through 1.x; there is no broad
`lionagi.studio` move row. Schedule/timezone/action-kind services follow
`lionhub.orchestration.schedule` and `lionhub.orchestration.scheduler`
as already allocated by the adjacent records
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:146`,
`docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:172`,
`docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:173`).
The implementation defines the detailed schedule-service API there.
Ordinary schedule handling must no longer use the dynamic mixed-module import
in the `_load_studio` helper (`lionagi/cli/main.py:32-33@2a49c9fe`).

**The step-6 residual set includes these 37 files from the source-HEAD inventory, plus the later
notification recorder.** The list uses full destination paths. Mixed files contain their retained
adapters after extraction.
At `1717674a`, the nine original whole-module files and the 37 original residual files partition the 46-file AST inventory. Eight whole modules created by in-place preparation are outside that inventory; the notification recorder is an additional residual file created after that source HEAD.
Each source citation below identifies the module header. Step 6 kept every file name, so each citation names the file at its path under `lionhub/src/lionhub/serve/cli/`.

- `lionhub/src/lionhub/serve/cli/__init__.py`
- `lionhub/src/lionhub/serve/cli/__main__.py`
- `lionhub/src/lionhub/serve/cli/_agent_depth.py`
- `lionhub/src/lionhub/serve/cli/_api_usage.py`
- `lionhub/src/lionhub/serve/cli/_context_from.py`
- `lionhub/src/lionhub/serve/cli/_notify_outcomes.py` `# Copyright (c) 2023-2026`
- `lionhub/src/lionhub/serve/cli/agent.py`
- `lionhub/src/lionhub/serve/cli/dispatch.py`
- `lionhub/src/lionhub/serve/cli/doctor.py`
- `lionhub/src/lionhub/serve/cli/engine.py`
- `lionhub/src/lionhub/serve/cli/hooks.py`
- `lionhub/src/lionhub/serve/cli/invoke.py`
- `lionhub/src/lionhub/serve/cli/kill.py`
- `lionhub/src/lionhub/serve/cli/machine.py`
- `lionhub/src/lionhub/serve/cli/machine_schedule.py`
- `lionhub/src/lionhub/serve/cli/main.py`
- `lionhub/src/lionhub/serve/cli/mcp.py`
- `lionhub/src/lionhub/serve/cli/mirror.py`
- `lionhub/src/lionhub/serve/cli/monitor.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/__init__.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_common.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_control.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_finalize.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_harvest.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_manifest.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_notify.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_quiescence.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/_round_records.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/fanout.py`
- `lionhub/src/lionhub/serve/cli/orchestrate/flow.py`
- `lionhub/src/lionhub/serve/cli/plugin.py`
- `lionhub/src/lionhub/serve/cli/skill.py`
- `lionhub/src/lionhub/serve/cli/state.py`
- `lionhub/src/lionhub/serve/cli/stats.py`
- `lionhub/src/lionhub/serve/cli/status.py`
- `lionhub/src/lionhub/serve/cli/team.py`
- `lionhub/src/lionhub/serve/cli/wait.py`

Step 6 relocates that residual package to `lionhub.serve.cli` with one parent row:

```python
Moved("lionagi.cli", "lionhub.serve.cli", first_cli_move_release, "2.0.0")
```

Here `first_cli_move_release` means the actual release string established when
step 6 ships, not a new runtime variable. Keep the seventeen more-specific whole-module rows:
`lionagi.cli._runs` must still resolve to `lionhub.orchestration.runs`,
rather than a nonexistent `lionhub.serve.cli._runs`.
The loader already selects the longest matching prefix and supports non-package
specs (`lionagi/_moved.py::_row`, and the comment in `lionagi/_moved.py::_MovedFinder.find_spec`
that begins "Describe the old name the way the new module is described").

The move-test enumerator accepts a module target without `__path__`
(`tests/test_moved_modules.py::_module_pairs`).
The `_mirror_settings` row needs a data-only accommodation in the pickle-coverage
test because the module defines no picklable object; keep pickle coverage unchanged
for every other row (`tests/test_moved_modules.py::test_objects_are_shared_and_pickles_naming_the_old_path_load`).
Enumerate every specific row and the residual package, test each import order,
and retain stale-file detection. This does not permit replacing the alias loader
or weakening identity requirements.

Preserve logger names when implementations move. The source includes
`logging.getLogger("lionagi.cli")` in the run module
(`lionhub/src/lionhub/orchestration/runs.py::_log`).
The existing source checker admits old logger strings only when its resolved
destination contains the current module; split destinations require a narrow
original-logger-ownership check, not renaming the logger or ignoring arbitrary
old strings (`tests/test_moved_modules.py::_old_references`).

The progress, hint, warn, and error channels keep their `lionagi.cli.*` logger
names so existing logging configuration still routes them. Under ADR-0136 D5,
the 2.0 split's release notes record any channel rename. The `MOVED` row sets
the 2.0.0 expiration for the old Python import path.

**Failure tests:** `test_step3_shared_dependency_closure`,
`test_move_table_handles_module_and_package_rows`,
`test_specific_cli_rows_survive_parent_move`,
`test_shared_state_has_one_owner`, and `test_preserved_logger_names`.
The first requires zero Studio imports of private CLI modules and zero shared
service imports of CLI adapters, including relative, local, type-only and literal dynamic imports.
Local schedule validation/export also runs with application imports blocked.

### D3 — The CLI owns its populated catalog and startup

Step 3 creates `lionhub.serve.cli.catalog`. It owns the populated seed tuple,
token index, realized-command cache and these existing API shapes:

```python
def iter_cli_seeds() -> tuple[CliSeed, ...]: ...
def seed_for(command_name_or_alias: str) -> CliSeed | None: ...
def command_exists(command_name_or_alias: str) -> bool: ...
def load_cli_command(seed: CliSeed) -> Registration: ...
def build_cli_parser(selected: CliSeed | None) -> CliBuild: ...
```

These signatures and their current lazy behavior are at
`lionhub/src/lionhub/serve/cli/catalog.py::iter_cli_seeds`, `lionhub/src/lionhub/serve/cli/catalog.py::load_cli_command`,
and `lionhub/src/lionhub/serve/cli/catalog.py::build_cli_parser`.
The composition root imports this catalog directly before selection.
MCP projection and machine-command classification use the same catalog, not copies
(`lionhub/src/lionhub/serve/cli/main.py` `from lionhub.serve.cli.catalog import build_cli_parser, seed_for`, `lionhub/src/lionhub/serve/cli/main.py::_run`,
`lionhub/src/lionhub/serve/cli/machine.py::_run_machine_command`,
`lionhub/src/lionhub/serve/mcp/projection.py` `from lionhub.serve.cli.catalog import build_cli_parser, iter_cli_seeds, seed_for`).

Keep command names, aliases, order, help metadata, special routing and error behavior
unchanged. Root discovery does not import every command implementation. Selection
loads the explicitly cataloged implementation and enforces the existing marker
contract. Unknown tokens remain unknown; duplicate tokens and missing or duplicate
markers remain errors
(`lionhub/src/lionhub/serve/cli/catalog.py::_build_seed_by_token`, `lionhub/src/lionhub/serve/cli/catalog.py::seed_for`,
`lionhub/src/lionhub/serve/cli/catalog.py::load_cli_command`, `lionhub/src/lionhub/serve/cli/catalog.py::build_cli_parser`).

Built-in commands implemented outside core, including scheduling and plugin
management, are discoverable because their declarations are in the hub-owned
catalog. They need neither an earlier hub import nor caller registration.
`casts`, `studio` and `schedule` are included; update targets as their owners
move, including later waves (`lionhub/src/lionhub/serve/cli/catalog.py` `CliSeed("casts",`,
`lionhub/src/lionhub/serve/cli/catalog.py` `_cli_seed("studio",`, `lionhub/src/lionhub/serve/cli/catalog.py` `_cli_seed("schedule",`).
Do not invent third-party command discovery: the current plugin capability schema
has no CLI-command field (`lionagi/plugins/manifest.py::Capabilities`).
The step-3 implementation chooses internal compiler factoring and fixtures;
a later extension protocol must separately define external contributions,
selection, conflicts, authorization and compatibility.

`lionagi._auto` remains importable through 1.x with permitted hub-neutral
declaration types/decorator machinery. It contains no populated CLI target list,
catalog state or forwarding loader that imports the hub. This follows A4 and the
retained-module requirement in ADR-0138
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:294`,
`docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:188`).
Unused HTTP machinery is handled in step 5, not converted into CLI discovery.

Note (2026-11-26): by the maintainer's decision of 2026-11-26, `lionagi._auto` has left the core
(ADR-0136 Amendment 9). The declaration types and the registration decorator now live at
`lionhub.serve.cli.registration`, the module the catalog already reads. The old path stays
importable through 1.x as a deprecated alias of that module, removed in 2.0.0, and like every other
moved hub module it resolves only when lionhub is installed: without it, `import lionagi._auto`
fails as the other hub rows of `lionagi/_moved.py` do. The paragraph above describes the module as it
was before this move.

**Failure tests:** `test_fresh_cli_catalog_discovery`,
`test_catalog_loading_stays_lazy`, `test_cli_projection_uses_one_catalog`,
and `test_core_contains_no_cli_targets`. Run the discovery cases in fresh
processes with no preliminary import or registration.

### D4 — The 1.x script changes target without changing distribution owner

Before step 6, the current target remains. From step 6 through the final 1.x release,
the sole `lionagi` project declaration is:

```toml
[project.scripts]
li = "lionhub.serve.cli.main:main"
```

There is still no separately published hub distribution during this window
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:446`).
All repository import callers use canonical moved paths. External old imports
continue to resolve through the table until 2.0; each row carries its own first
deprecation release and the common removal version
(`docs/adr/ADR-0136-moving-non-core-packages-into-lionhub.md:638`).

A saved older generated wrapper importing `lionagi.cli.main` must continue to
work against a post-move 1.x installation using the aliases. This does not promise
to repair a stale interpreter path, shell command cache, or a wrapper in a different
environment. The installed replacement wrapper must actually target the new entry;
an old wrapper that merely still runs is insufficient.

Both `python -m lionagi.cli` and `python -m lionhub.serve.cli` work throughout the
post-move 1.x window. Compare argument delivery, package-relative imports, stdout,
stderr and process status in fresh subprocesses. Permit only the specified
deprecation diagnostics on the old path. At 2.0 the old module invocation fails.

Rewrite executable module strings, not just imports: the background launch names
the old CLI at `lionagi/cli/orchestrate/__init__.py:725@ad5c45eb`, the MCP fallback names it at `lionhub/src/lionhub/serve/mcp/config.py:116@ad5c45eb`,
and the diagnostic probe names it at `lionagi/cli/doctor.py:28@ad5c45eb`. The line numbers are at `ad5c45eb4b4f6e07e1da5a00dce6f85a8199c400`, before step 6 rewrote them.
Update the dynamic adapter load at
`lionhub/src/lionhub/serve/mcp/projection.py::_orchestrate` as well.
Self-recognition must accept both canonical and compatibility spellings during 1.x,
rather than silently dropping old subprocess recognition. Its current module/script
sets and path-tail comparison are at
`lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py::_CLI_MODULES` and
`lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py::_is_job_control_server`.
Old spellings retained solely for recognition are compatibility data, never import
or launch targets. The existing old-reference checker distinguishes imports/call
arguments from set data (`tests/test_moved_modules.py::_old_references`); keep canonical
execution targets and test both recognition forms explicitly.

ADR-0136 Amendment 3 C2 and Amendment 5 G4 govern the D2 exemption set. The CLI leaves
it at step 6. The remaining entries expire at the steps recorded there, and the set is
empty at 2.0. Any new CLI facade that depends on the hub belongs in `lionhub`.

**Failure tests:** `test_1x_upgrade_replaces_li_target_once`,
`test_saved_1x_wrapper_uses_alias`,
`test_cli_module_invocations_in_fresh_processes`,
`test_background_cli_target_and_compatibility_recognition`,
and the existing D2/D4 boundary and removal guards.

### D5 — The hub distribution owns li at 2.0

Proposed, pending the same project decision as D1; the date of the 2.0 release is also a project
decision, which this record does not set. Amendment 7 adopts this decision with a `cli` extra on
the core distribution.

From the 2.0 core/hub split:

| Distribution | Package ownership relevant here | Declares `li` |
| --- | --- | --- |
| `lionagi` | Core `lionagi` only | No |
| `lionhub` | `lionhub`, including CLI and wheel services | Yes: `lionhub.serve.cli.main:main` |
| Extracted Studio application | Its separately specified application files | No |

A core-only install has neither a CLI script nor a dependency-free stub.
The supported installation command for the working CLI is:

```text
python -m pip install lionhub
```

The hub distribution declares a compatible core dependency that excludes bundled
pre-2.0 releases. Exact version constraints belong to the distribution release
record; this decision does not assign a version series to the hub.
CLI availability does not promise every optional command prerequisite or the
separately installed Studio application. Preserve existing feature selection and
actionable missing-capability behavior; document required optional installations
with the release matrix.

ADR-0122 D8 permits a base-owned diagnostic launcher; it does not require one
(`docs/adr/ADR-0122-feature-boundaries-and-optional-runtime-profiles.md:446`).
This decision selects absence for core-only 2.0. During any earlier window in
which a base wheel still owns the script while CLI dependencies become optional,
D8's dependency-free diagnostic requirement still applies. Moving the script
owner does not authorize eager optional imports or a new dependency-error policy.

A direct core launcher importing `lionhub` would violate D2. A neutral activation
protocol is possible, but would add a second composition boundary solely to retain
a core-owned executable. A diagnostic stub and a hub-owned script cannot both own
the same `li` file. Ownership by the distribution containing the CLI avoids both
problems.

**Failure tests:** `test_core_only_has_no_li`,
`test_hub_owns_exactly_one_li`, and
`test_optional_command_feature_errors_are_unchanged`.

### D6 — Installation transitions prove both declaration and file ownership

The CLI requirements below are inputs to ADR-0136 D1's distribution release record.
A passing command alone is insufficient: inspect `console_scripts` metadata and
the normalized installed-file records for every distribution. Require one owner
of each installed `li` launcher file and zero in a core-only installation.
Account for the launcher's actual platform-specific representation.

| Scenario | Required final result |
| --- | --- |
| Fresh pre-move 1.x | One `lionagi`-owned script with the old target. |
| Fresh post-move 1.x | One `lionagi`-owned script with the new target; old/new module invocation works. |
| Earlier 1.x to post-move 1.x upgrade | One replaced script with new metadata; saved old wrapper still works separately. |
| Fresh core-only 2.0 | No `li`, no hub files, no retained application files. |
| Fresh hub installation, or compatible core then hub | One hub-owned script; compatible core installed; basic CLI works. |
| Both compatible split distributions upgraded | One hub-owned script; no core ownership claim. |
| `pip install -U lionagi` from bundled 1.x to core-only 2.0 | Old script and bundled hub files removed; no CLI remains. This is the documented core-only result, not a missing-script defect. |
| Hub installed after a completed core-only upgrade | One hub owner only, after prior bundled ownership is gone. |
| Remove hub while retaining core | Script and hub files disappear; core remains usable. |
| Remove core while retaining hub | Hub files and its script remain owned by hub, but the declared core dependency is missing. Do not claim the CLI still works; dependency validation must report the break. |
| Reinstall compatible core after its removal | The same hub-owned script works again; no second script owner appears. |
| Remove both distributions in either order | No orphan launcher or shared package file remains. |
| Repair/reinstall the same supported installation | Correct target and exactly one owner remain. |
| Resolver request pins bundled pre-2.0 core together with a separate hub | Fails resolution before installation because the constraints are incompatible. |
| Rollback from split installation | Return to the preserved complete 1.x environment; no file overlay downgrade is assumed safe. |

Adopt a new environment as the documented 2.0 migration path, retaining the
previous complete environment for rollback. This aligns with ADR-0138's proposed
transition (`docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:214`).
Exercise the core-only upgrade and sequential hub-install cases as explicit
installer tests; do not promise arbitrary in-place overlay or downgrade sequences.
Installing hub into an existing 1.x environment may cause a resolver to select a
core upgrade; compatible-version metadata alone does not prove that install sequence
safe. Treat it as unsupported until the release record tests the complete transfer.
Exact supported in-place procedures, if any, require evidence in that record. Never run old and new schedulers concurrently against the same state.

The release record must prove fresh installation, upgrade, uninstall and rollback
with real built wheels in isolated environments outside the checkout. Its evidence
must include package-file ownership as well as the script; this CLI record does
not discharge the seven distribution-split conditions in ADR-0122 D7
(`docs/adr/ADR-0122-feature-boundaries-and-optional-runtime-profiles.md:416`).

**Failure tests:** `test_cli_distribution_transition_matrix`,
`test_console_script_metadata_matches_file_owners`,
`test_mixed_bundled_and_split_install_is_rejected`, and
`test_cli_environment_rollback`.

### D7 — ADR-0062 keeps its behavioral decisions

Amend ADR-0062 in place as each destination becomes canonical:

| Decision | Amendment | What remains unchanged |
| --- | --- | --- |
| D1 | Cite `lionhub.serve.cli.main:main`, its catalog and relocated registration adapters. Distinguish composition ownership from distribution ownership. | One `li` namespace and `main(argv) -> int`; top-level composition still owns discovery/routing. |
| D2 | Update pre-parser helper anchors to their moved files. | Ordered interception and rewriting, including later separately established routing. |
| D3 | Cite `lionhub.serve.cli.schedule`, `lionhub.serve.cli.studio` and the public services those adapters call. | Command spelling remains independent of local, observational, launcher or HTTP-client execution. |
| D4 | Update parser/helper anchors. | Sentinel handling, argument folding, diagnostics and exit behavior. |
| D5 | Update output-handler anchors. | Each explicit output contract, including the current machine surface; no renderer redesign. |

The source decisions are at
`docs/adr/ADR-0062-cli-command-surface-ownership.md:66`,
`docs/adr/ADR-0062-cli-command-surface-ownership.md:139`,
`docs/adr/ADR-0062-cli-command-surface-ownership.md:193`,
`docs/adr/ADR-0062-cli-command-surface-ownership.md:260`, and
`docs/adr/ADR-0062-cli-command-surface-ownership.md:294`.
None is superseded behaviorally by this record.

The source HEAD, not the older illustrative command tree, is the characterization
baseline. Preserve early machine routing, invocation accounting, missing-module
handling and command-specific errors
(`lionhub/src/lionhub/serve/cli/main.py::_run`, `lionagi/cli/main.py:370@2a49c9fe`,
`lionhub/src/lionhub/serve/cli/main.py::main`).
This paragraph's line numbers are at `2a49c9fe`.

`li --version` continues reporting the core version. Its current source is
`lionagi.version.__version__`; independent hub version reporting requires a
separate behavior decision (`lionhub/src/lionhub/serve/cli/catalog.py::_cli_version`).

**Failure tests:** `test_cli_move_preserves_behavior` and
`test_cli_version_source_is_unchanged`.

## Consequences

- CLI imports and module invocation gain one permanent public hub path; distribution
  ownership can change at 2.0 without another Python-path migration.
- Shared run state, process identity and parser declarations acquire public owners.
  The migration requires seventeen exact module rows and module-aware compatibility
  tests, rather than pretending that all 46 unchanged files move together.
- The alias table temporarily contains both specific CLI-module rows and a parent
  package row. Removal at 2.0 deletes all of them together; the release must publish
  the mapping and retain persisted-name conversion obligations from ADR-0136 D5.
- Core-only users must install the hub to regain `li`. A bare core upgrade does
  not leave a diagnostic executable. This trades discoverability for a simpler
  dependency and file-ownership contract.
- Removing core underneath hub leaves an invalid dependency installation. Keeping
  the script file is correct ownership behavior, not a promise of operation.
- Fresh-process catalog tests become necessary alongside import-boundary tests.
  A command working after an unrelated hub import is not sufficient.
- Reversing D1 after publication costs another public-path transition. Reversing
  D5 costs another console-script ownership migration. Changing shared-service
  placement must preserve the one implementation and state owner.

## Alternatives considered

### Keep the draft's lionhub.serve.cli destination

Amendment 5 item 4 adopts this location. It groups all public front ends with the daemon
and MCP server. D1 originally preferred a sibling package because `serve` then described
server processes and the sibling gave the CLI a shorter module command. Amendment 5
broadens `serve` to cover all three front ends.

### Move all 46 files unchanged with only one row

This minimizes compatibility-table entries and fits the current test enumerator.
It loses because it leaves the Studio/shared-command cycle and the core catalog
in place, contrary to A4 step 3. It becomes viable only if an independently completed
extraction has already removed those dependencies; it is not the source HEAD.

### Extract definitions but retain every old helper file

Thin adapters can be appropriate in mixed command modules, and this decision uses
them there. Retaining emptied helper modules would add redundant forwarding
surfaces and risk copied mutable state. Exact module aliases preserve both module
and object identity for the seventeen complete moves. A demonstrated requirement for
old on-disk module enumeration would require changing ADR-0136's stale-file rule,
not silently retaining those files.

### Core-owned dependency-free launcher

This keeps `li` discoverable after a core-only upgrade and after hub removal,
avoids transferring script ownership, and can print the hub install command.
It is permitted by the prior records. A working CLI behind that launcher needs a
core-neutral activation interface with absence and broken-target semantics;
a second hub-owned script is forbidden. The added bootstrap mechanism and
separation of script ownership from implementation are not justified here.
An explicit requirement for core-only executable discovery plus a tested,
dependency-free, D2-compliant activation contract would reverse the decision.

### Third distribution for the executable

This gives the CLI an independent dependency and release boundary, but a core-plus-hub
installation would still need a third install to obtain `li`. It adds another
ownership transition and release contract without evidence that the CLI deserves
a separate distribution. A measured benefit satisfying ADR-0122 D7's split
conditions could justify it later.

### Automatic discovery of third-party CLI declarations

This could allow independently installed command extensions. It requires new
conflict, selection and activation contracts and is not supplied by today's marker
decorator or plugin schema. The fixed hub-owned catalog solves current fresh-process
discovery without deciding that separate feature.

### Overlay a split installation onto the bundled environment

This can save environment setup, but a single visible `li` does not establish
exclusive ownership of the launcher or the bundled hub package files. It remains
unsupported without a tested installer sequence in the distribution release record.
The new-environment migration has a clear rollback target.

## Tests

The following are proposed acceptance tests, not results from executed tests.
Place packaging cases in
`tests/packaging/test_cli_distribution_ownership.py`, relocation behavior cases in
`tests/packaging/test_cli_relocation.py`, and extend existing moved-module and
catalog suites.

1. **Canonical targets and module execution (D1, D4):**
   `test_cli_canonical_target`,
   `test_cli_module_invocations_in_fresh_processes`.
   Invoke actual installed scripts and old/new `python -m` paths with help,
   version, unknown arguments, sentinel cases and deterministic machine commands.
   Check stdout, stderr, exit status, package-relative imports and environment paths.
   The existing alias test uses `run_name="not_main"`, so it is not this proof
   (`tests/test_moved_modules.py::test_an_old_package_with_a_main_module_still_runs_as_a_script`).

2. **Shared closure, identity and rows (D2):**
   `test_step3_shared_dependency_closure`,
   `test_move_table_handles_module_and_package_rows`,
   `test_specific_cli_rows_survive_parent_move`,
   `test_shared_state_has_one_owner`,
   `test_preserved_logger_names`.
   Exercise old-first/new-first imports, one warning, real specs, reload, patched
   state, pickle/class paths where applicable, absent stale files, and the specific
   rows before and after the parent row. Reject new shared-to-adapter edges.
   Retain all existing D2, D4 and persisted-name checks.

3. **Fresh catalog composition (D3):**
   `test_fresh_cli_catalog_discovery`,
   `test_catalog_loading_stays_lazy`,
   `test_cli_projection_uses_one_catalog`,
   `test_core_contains_no_cli_targets`.
   Compare all 21 canonical seeds, aliases, order and help metadata; exercise
   scheduling, plugin-management and casts selection with no earlier import.
   Preserve duplicate-token/marker failures and selected-only loading.
   Existing catalog tests provide characterization fixtures
   (`lionhub/tests/lionhub_tests/serve/cli/test_command_catalog.py::test_cli_seeds_are_fixed_in_order`,
   `lionhub/tests/lionhub_tests/serve/cli/test_command_catalog.py::test_build_cli_parser_with_no_selection_registers_every_seed_as_stub`).

4. **1.x upgrade and subprocess targets (D4):**
   `test_1x_upgrade_replaces_li_target_once`,
   `test_saved_1x_wrapper_uses_alias`,
   `test_background_cli_target_and_compatibility_recognition`.
   Save the actual old wrapper before upgrading, inspect new metadata and file
   ownership, invoke the environment's script directly without PATH fallback or
   a skip-on-missing branch, then separately run the saved wrapper.
   Assert background argv uses the canonical module and self-recognition accepts
   the old supported forms through 1.x.

5. **2.0 ownership and lifecycle (D5, D6):**
   `test_core_only_has_no_li`,
   `test_hub_owns_exactly_one_li`,
   `test_cli_distribution_transition_matrix`,
   `test_console_script_metadata_matches_file_owners`,
   `test_mixed_bundled_and_split_install_is_rejected`,
   `test_cli_environment_rollback`.
   Cover every D6 row using real wheels, both uninstall orders, dependency
   validation, platform launcher artifacts, and deliberate stale/duplicate
   ownership fixtures that the checks must reject.

6. **Behavior and feature parity (D5, D7):**
   `test_cli_move_preserves_behavior`,
   `test_optional_command_feature_errors_are_unchanged`,
   `test_cli_version_source_is_unchanged`.
   Characterize pre-parser order, sentinel safety, machine output, environment
   failures and per-command statuses without starting execution services.
   Reuse the adjacent record's proposed
   `test_fresh_wheel_schedule_validate_and_export_without_backend` with application
   imports refused during 1.x and the application physically absent at 2.0
   (`docs/adr/ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md:139`).

## Notes

**UNVERIFIED:** future generated wrappers, installer deletion/order behavior,
platform launcher representation and the proposed wheel transition results have
not been executed. After implementing these tests and preparing the required wheels,
run:

```text
python -m pytest tests/packaging/test_cli_distribution_ownership.py tests/packaging/test_cli_relocation.py
python -m pytest tests/test_moved_modules.py tests/contracts/test_auto_registry.py lionhub/tests/lionhub_tests/serve/cli tests/contracts/test_cli_catalog_compatibility.py
```

These commands are acceptance procedures; the two proposed packaging files do not
exist at the source HEAD. The source inventory and dependency counts are static
observations, not a claim that the proposed relocation already works.
