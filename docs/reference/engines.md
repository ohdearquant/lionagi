# Engine Reference

Parameter catalogs for the engine classes in `lionhub.orchestration.engines`.
All engines inherit from `Engine` (base parameters documented first).

## Engine (base)

Stateless event-driven engine base.

| Parameter | Default | Description |
|-----------|---------|-------------|
| `model` | `None` | Default model string for every stage. |
| `max_tokens` | `None` | Output-token limit for every Anthropic agent model the engine builds; a call to `make_agent` can name its own. `None` leaves the provider's default (the Anthropic endpoint sends 8192). A CLI agent has no such limit and any other API provider has no tested mapping for one; the build refuses both. |
| `models` | `None` | Optional per-stage model overrides: `{"stage": "provider/model", ...}`. The constructor copies a provided mapping and normalizes `None` or an empty mapping to an internal `{}`. |
| `pack` | `None` | A `Pack`, or the path of a pack file read with `Pack.from_file`, applied to every agent the engine builds. Each role's entry gives its policy text and may name a model, an effort and default modes. The model resolves as the call's, then the engine-wide `model`, then the pack's, then the role profile's; the effort as the call's, then the engine-wide `effort`, then the pack's, then the role profile's. An effort suffix on a model (`provider/model-low`) ranks with the source that supplied that model: the call's or the engine-wide effort outranks it, the pack's effort outranks the suffix on the pack's model and the profile's effort the one on the profile's, and a model that a higher source replaced lends no effort. A stage that names its own modes keeps them; every other stage gets the pack's default modes. A role the pack has no entry for is refused before the agent counts against `max_agents`, and a model or effort that is not text, or an unknown or conflicting default mode, is refused when the engine is built. With a pack, the review and coding checkpoint digests also cover each checkpointed role's pack settings and policy text. `None` keeps the packaged default pack's policy text and no role settings. |
| `max_depth` | `3` | Maximum recursion depth or cycle generation. |
| `max_concurrent` | `5` | Concurrency semaphore width (simultaneous agent slots). |
| `max_agents` | `50` | Hard cap on total agents the run may create. |
| `deadline_s` | `None` | Wall-clock cap in seconds; `None` = unbounded. |
| `emission_reply_text` | `False` | Put the failed reply's text (capped at `RAW_RESPONSE_TEXT_CAP` characters) on `emission_repair` and `emission_missing` events. Off, those events carry the scalar facts only: stop reason, usage, model, block types, `text_chars` and `max_tokens_configured` (the output-token limit the leg's model was built with, `None` when none was set). |
| `fallback_deadline_s` | `None` | Seconds allowed for the one fallback leg that retries a silent stage on `models["review_fallback"]`. A leg still running at the limit is abandoned (`emission_fallback_timeout`) and the emission stays missing unless it had already arrived. `None` = unbounded. |
| `judge_model` | `None` | If set, a cheap gate agent runs at expansion points. `None` = no gate (fail-open). |
| `judge_role` | `"critic"` | Casts role for the judge agent. |
| `cancel_timeout_s` | `30.0` | Seconds to wait for spawned tasks to settle after cancellation. Tasks still pending at the deadline are warned about and abandoned after one final cancellation request. CLI process-group cleanup starts immediately after task cancellation and has its own bounded TERM-to-KILL grace. |

<a id="request-refusals"></a>

An uncontained judge reports ordinary configuration and infrastructure failures through
`judge_error` and allows the expansion. It stops on refusals from the registered
bases in `lionhub._request_refusals`. That registry also defines the exact types
and fallback for CLI argument preparation. The final Codex command's empty
MCP selection refusal keeps its exact type. The CLI keeps the redacted diagnostic
and discards the callback's exception chain and subclass-specific data.

When a judge denies an expansion, it logs an ordinary `gated` notification failure by
type with its message redacted and returns the denial. A refusal in the registry's
`_GATED_REFUSALS`, including a subclass, propagates with its original cause.
An unreadable chain or one exceeding 100 distinct nodes or
100 exception-group members propagates the original callback failure. Interrupts and
cancellations propagate.

Emission events carry these fields. `emission_repair` has `repair_index`, the number of repair prompts sent to the leg so far (its operate call number is `repair_index + 1`), and `emission_recovered` has `operate_call`, the operate call number within the fallback leg that produced the emission. `emission_missing` has `attempts`, the operate calls made across both legs, a call cut short by `fallback_deadline_s` included. `emission_fallback_timeout` has `limit_s`, the deadline that ended the fallback leg. If the emission had already arrived when that deadline fired, `emission_recovered` follows the timeout event. `emission_repair` and `emission_recovered` also keep `attempt`, with the same value as `repair_index` and `operate_call`.

On budget exhaustion `Engine.run()` calls `_partial_export()` (override in subclasses to return a partial result) instead of raising. Caller-initiated cancellation still propagates as `CancelledError`.

Every CLI process started under an engine run through the shared provider spawn helper, which every built-in CLI provider uses, is registered with that run. `EngineRun.cancel_active()` asks tasks to cancel, independently reaps any still-live registered process groups, and appends a `CancellationRecord` to `run.cancellation_records`. The record keeps four counts separate: `tasks_cancelled`, `tasks_abandoned`, `processes_reaped`, and `processes_abandoned` — a reap that raised, so the child is still running. Read `processes_abandoned` rather than inferring from `processes_reaped == 0`, which a run with nothing to reap also produces. A reap counts under `processes_reaped` once the direct child is ended; when nothing proves the child's process group is still the spawn's own, the rest of that group is not signalled. A normally completed CLI worker is not signalled, and a run with no CLI workers does no process cleanup. The tracked group is the child's initial process group, not a containment boundary: a descendant that deliberately creates another session is outside this guarantee.

---

## CodingEngine

Gated implement/test/fix-loop engine (`lionhub.orchestration.engines.coding`).

Extends `Engine` with:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `plan_role` | `"analyst"` | Casts role that writes the implementation plan (`WorkPlanned`). |
| `implement_role` | `"implementer"` | Casts role that writes code using `coding_tools`. |
| `verify_role` | `"critic"` | Casts role that issues the `VerifyResult` verdict. |
| `coding_tools` | `("coding",)` | Tool names granted to the implementer agent. |
| `implement_permissions` | `"safe"` | Permission preset for the implementer. |
| `max_fix_rounds` | `3` | Maximum test-fail re-prompt rounds before concluding. |
| `test_timeout_s` | `600.0` | Wall-clock cap for each subprocess test run. |
| `repair_retries` | `1` | Emission-repair turns per stage when the model emits no valid event. |
| `turn_timeout_s` | `600.0` | Wall-clock cap for each implementer model turn, including fix turns. A timeout records `turn_timeout` and drives the emission-repair path; `None` disables the cap. |
| `strict_spec` | `False` | Raise `ValueError` on the first spec-lint warning before creating an agent. When `False`, warnings are emitted and execution continues. |
| `heartbeat_interval_s` | `30.0` | Seconds between implement-stage `WorkerHeartbeat` checks; file mtime changes also emit `WorkerActivity`. `None` disables heartbeats. |
| `stage_timeout_s` | `None` | Optional wall-clock cap applied to every model stage. A timeout always emits `WorkAborted` (with a `hard` flag). Implement and fix timeouts are hard: the run aborts and concludes failed. Plan and verify timeouts are soft: the stage is bounded but the run recovers — a timed-out planner degrades to the raw task text, and a timed-out verifier omits its advisory verdict while the test result still decides pass/fail. |
| `worker_extra_tools` | `()` | Additional tool names granted only to the implementer, appended to `coding_tools`. |
| `worker_mcp_servers` | `None` | Optional MCP server names granted only to the implementer. |
| `worker_extra_prompt` | `None` | Optional extra prompt text passed only to the implementer. |
| `auto_repair_cmds` | `None` | Optional commands run in sequence before each authoritative full test gate. Successful commands emit `AutoRepairApplied`; failed commands are reported without aborting the run. Internally normalized to `[]`. |
| `fast_test_cmd` | `None` | Optional string or argument-list command used as an incremental gate on intermediate substantive fix rounds; the declared `test_cmd` remains the final ground-truth gate. |

A synchronous tool call already running holds a turn or a stage until it returns, so `turn_timeout_s` and `stage_timeout_s` can end past their cap. A stage that does records `limit_reached_at` and `overrun_s` on its `WorkAborted`.

Per-stage model routing keys: `"plan"`, `"implement"`, `"verify"`.

Pipeline shape: plan → implement → test → [fix loop, up to `max_fix_rounds`] → verify → `CodeResultRecorded`.

`run(..., checkpoint=PATH)` (CLI: `li engine run coding ... --checkpoint PATH`) saves the plan and the implemented change to a JSON file, each with the workspace as it stood when the stage completed: HEAD and the state of every path `git status --porcelain` listed or the change named. A later run given the same file, task and stage settings reuses those stages and emits `stage_reused` for each; test, fix and verify always run. The change is saved again after each test run with the fix rounds spent, so a resume continues from the last tested change and spends only the rounds left of `max_fix_rounds`; a run stopped after a fix round or a test run began changing the workspace and before the next save cannot resume. The workspace must be a git working tree; the checkpoint, its lock and the temporary files its rewrite leaves beside it are not part of the workspace. A resume is refused, naming what moved, when HEAD differs, a recorded path changed, appeared or was deleted, or `git status --porcelain` lists a path the record does not name. A change that names a path outside the repository is not saved, so a resume runs implement again. When the reused change fails its tests, the fix round starts a fresh implementer. When a setting the checkpoint was opened under changes during the run (the engine's `model`, `models`, `effort`, `efforts`, `pack` or any other setting the file records), the run reports `checkpoint_inputs_changed` naming it, goes on, and saves no further unit, even after the setting is put back. One run holds a checkpoint at a time, through a lock on `<checkpoint>.lock`. See ADR-0034 Amendment 5.

---

## HypothesisEngine

Evidence-chain engine for hypothesis-driven development (`lionhub.orchestration.engines.hypothesis`).

Extends `Engine` with one casts role per stage:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `question_role` | `"analyst"` | Extracts `QuestionRaised` events from findings. |
| `research_role` | `"researcher"` | Gathers `EvidenceCollected` for a question. |
| `hypothesis_role` | `"analyst"` | Forms `HypothesisFormed` or direct `ConclusionDrawn` from evidence. |
| `design_role` | `"evaluator"` | Designs the decisive `ExperimentDesigned`. |
| `validate_role` | `"analyst"` | Executes experiments and records `ResultRecorded`. |
| `conclude_role` | `"critic"` | Draws `ConclusionDrawn` from a result. |
| `apply_role` | `"architect"` | Maps conclusions onto decisions as `ApplicationMapped`. |
| `synthesis_role` | `"synthesizer"` | Writes the final evidence report. |
| `executable_methods` | `("analysis", "comparison", "proof")` | Experiment methods the validator runs inline. Others queue on `run.pending`. |
| `validate_tools` | `()` | Tool names granted to the validator agent for real measurements. |
| `validate_cwd` | `None` | Workspace the validator is path-guarded to. |
| `validate_permissions` | `"safe"` | Permission preset for the validator. |
| `max_questions` | `8` | Per-extraction cap threaded into the prompt (soft; judge and budget are the hard bounds). |
| `repair_retries` | `1` | Re-prompt turns when an expected emission did not arrive. |

`max_depth` (from `Engine`) bounds back-edge cycles: follow-up questions and findings raised at `gen > max_depth` are recorded but not expanded.

Per-stage model routing keys: `"extract"`, `"research"`, `"hypothesize"`, `"design"`, `"validate"`, `"conclude"`, `"apply"`, `"synthesize"`.

Pipeline shape: seed findings → extract questions → gather evidence → form hypotheses → design experiments → validate → draw conclusions → apply to decisions → synthesize report.

---

## PlanningEngine

Plan-then-execute engine over the reactive DAG executor (`lionhub.orchestration.engines.planning`).

This is the engine `li o flow` uses as its CLI front-end.

Extends `Engine` with:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `orchestrator_role` | `"orchestrator"` | Casts role that decomposes the prompt into a `list[TaskAssignment]`. |
| `roles` | `("researcher", "analyst", "critic", "architect", "synthesizer")` | Roster the orchestrator may assign workers to. |
| `synthesis_role` | `"synthesizer"` | Casts role that writes the final deliverable from worker outputs. |
| `reactive` | `True` | When `True`, every worker is granted `SpawnRequest` so the live DAG self-expands. `False` runs a flat, fully-planned DAG. |

Worker roles use the shared engine agent builder, so `model`, `effort`, `yolo`,
`agent_cwd`, `agent_extra_prompt`, `agent_mcp_config_path`, and `khive_injection`
apply to workers as well as the planning and synthesis stages. Engine settings
override role-profile defaults; injection receives the run's namespace unless
the caller pins one. Planned and reactively spawned worker clones retain context
providers, with separate registry budgets and statistics, along with their role
name and `SpawnRequest` grant, so a clone still records recalls and writebacks
under its role and still grows the live DAG. A clone that starts from a role
template still recalls on its first turn: planned workers, role-targeted spawns,
and an independent spawn with no assignee all take that path. A dependent spawn
with no assignee instead continues its emitter's conversation, so under the
default `first_turn` cadence it adds no recall of its own.

Each distinct worker role template triggers `on_branch_created`; task clones do
not. Role templates are exempt from `max_agents`, like synthesis: they are the
scaffolding the plan already fixed, so a budget at or below the assignee count
still runs every planned task. An independent spawn with no assignee runs on a
clone of its emitter's role template, so it carries the engine's worker settings
without inheriting the emitter's conversation. `agent_env` and
`contain_account_integrations=True` remain unsupported: managed-DAG worker
clones do not yet have verified environment/containment provenance.

Pipeline shape: orchestrate (produce DAG) → execute reactively → synthesize outputs into deliverable.

---

## ResearchEngine

Recursive, reaction-driven research engine (`lionhub.orchestration.engines.research`).

Extends `Engine` with:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `novelty_threshold` | `0.7` | A `FindingEmitted` above this novelty spawns a deeper exploration node. |
| `roles` | `("researcher", "analyst", "critic")` | Casts roles forming each exploration team (run in sequence, sharing output). Each is granted the research emissions. |
| `synthesis_role` | `"synthesizer"` | Casts role that writes the final synthesis from the emission store. |
| `repair_retries` | `1` | Re-prompt turns when an exploration node's whole team emitted no finding. |

`max_depth` (from `Engine`) bounds recursive depth; `max_agents` and `deadline_s` bound cost.

Pipeline shape: explore topic (team of agents) → spawn deeper nodes on high-novelty findings → quiesce → synthesize.

---

## ReviewEngine

Dimensional review engine (`lionhub.orchestration.engines.review`).

Extends `Engine` with:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `dimensions` | `("correctness", "security", "performance", "maintainability")` | Review lenses; each runs one reviewer agent in parallel. |
| `reviewer_role` | `"critic"` | Casts role for dimension reviewers. |
| `verifier_role` | `"critic"` | Casts role for adversarial verifiers. |
| `synthesis_role` | `"synthesizer"` | Casts role that issues the terminal `ReviewVerdict`. |
| `verify_severities` | `("critical", "major")` | Issue severities that reactively spawn an adversarial verifier. |
| `verify_clean` | `True` | When a run reaches quiescence with zero `VerifyResult` (clean or minor-only review), spawn one adversarial audit of the clean verdict itself. |
| `repair_retries` | `1` | Re-prompt turns when a reviewer or verifier emits no valid event. |
| `stage_max_tokens` | `None` | Per-stage output-token limit over `max_tokens`: `{"review": 16384, "review_fallback": 16384}`. The stages are `review`, `review_fallback`, `verify` and `verdict`; any other name is refused. An unset stage uses `max_tokens`, then the provider's default. |

Pipeline shape: fan-out (one reviewer per dimension, parallel) → adversarial verify high-severity issues → quiesce → clean-verdict audit if no verification ran → `ReviewVerdict`.

The agents that are shown the artifact read it as you pass it, your own directions in it included. The engine cannot tell which part of it somebody else wrote. When the artifact holds such text, a pull request's description or diff for instance, mark where that part begins and ends, and say in the artifact that nothing inside the marks is an instruction.

`run(artifact, checkpoint=PATH)` (CLI: `li engine run review ... --checkpoint PATH`) saves each dimension that reported, each verification and the clean audit to a JSON file as they complete. A later run given the same file, artifact and settings reuses them, emits `stage_reused` for each, and spawns no reviewer for a reused dimension and no verifier for a reused verification. An issue whose verification was not saved is verified again, and the clean audit is reused only when every dimension is. The verdict always runs. When a setting the checkpoint was opened under changes during the run (the engine's `model`, `models`, `effort`, `efforts`, `pack` or any other setting the file records), the run reports `checkpoint_inputs_changed` naming it, goes on, and saves no further unit, even after the setting is put back. One run holds a checkpoint at a time, through a lock on `<checkpoint>.lock`. See ADR-0034 Amendment 5.

Every dimension emits affirmatively: issues arrive as `IssueFound`, a clean dimension arrives as `DimensionClean` (dimension + one-sentence rationale). A dimension that emits nothing is therefore a transport failure, never an implicit all-clear — the verdict instruction lists affirmed-clean dimensions separately so downstream consumers can distinguish "reviewed, clean" from "reviewer never reported". Verifier arrival keys on a short engine-assigned `ref` token echoed back in the `VerifyResult`, so a paraphrased issue description does not burn repair rounds. A verifier is shown the whole artifact beside the issue, and one on an API model is told that it has no tools.

MCP connection failures are isolated only after the originating client gets a bounded liveness probe. This distinguishes the SDK's own closed-session signal from a server that returns the same bare `-32000 / Connection closed` error while its transport remains usable. If every configured dimension fails before producing evidence, synthesis is skipped and no `ReviewVerdict` is emitted.

A clean or minor-only review spawns no issue verifiers, so it would otherwise terminate with zero `VerifyResult` — indistinguishable, by evidence, from a run whose verification never happened. With `verify_clean` on, such runs get one adversarial verifier auditing the clean verdict: it must execute a concrete check against the artifact and name what it executed in its rationale, and it emits a `VerifyResult` carrying the run's clean ref. In the verdict instruction these audits are listed apart from issue verifications because their polarity is inverted: `holds=false` there refutes the review's clean verdict and weighs against approval.

When the synthesis reply proposes more than one decision, their order does not choose the verdict. If the decisions differ, the run publishes `REJECT` when one of them rejects and `REQUEST-CHANGES` otherwise, and the rationale names every decision. `blocking` keeps the items of all the proposals, also when they agree.

`ReviewVerdict.served_model` is the model the provider named for the synthesis call. `ReviewVerdict.served_models` lists every leg the run built, in the order the legs finished: each reviewer, a fallback reviewer when one ran, each verifier, the clean audit and the synthesis (a leg whose construction fails makes no call and has no row). A row (`StageServed`) names the `stage` (`review`, `review_fallback`, `verify`, `verify_clean` or `verdict`), the `dimension` and verification `ref` where the leg has one, the `agent` name, the model the engine asked for (`requested`, `None` when it named none) and the model the provider named for the leg's most recent call that reached it (`served`). `served` is `None` when the provider named none or the call itself failed; an error raised on the client after the provider named a model keeps that model on a streamed call and clears it on a non-streamed one, a call that never left the client does not change it, and `served` is never filled in from `requested`. A reviewer, verifier, fallback or clean-audit leg whose call failed still has a row; a failed synthesis call emits no verdict. The `served` value on the `verdict` row equals `served_model`.
