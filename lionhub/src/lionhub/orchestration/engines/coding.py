# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Coding engine — Gated-Loop shape: plan → implement → test → [fix] → verify → record."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import subprocess
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any

from pydantic import Field

from lionagi.ln._json_dump import raise_if_non_finite
from lionagi.ln.concurrency import run_sync, sleep
from lionhub.agent.casts.emission import Verdict
from lionhub.tools._subprocess import _SHELL_CONTROL, _subprocess_sync
from lionhub.tools.command_env import normalize_command_env_allowlist
from lionhub.tools.command_env_metadata import command_environment

from .checkpoint import (
    CheckpointError,
    StageCheckpoint,
    path_digest,
    record_unit,
    workspace_moves,
)
from .engine import ChainEvent, ChainRun, Engine, EngineEvent, EngineRun

logger = logging.getLogger("lionagi.engines")

__all__ = (
    "CodingChainEvent",
    "WorkPlanned",
    "ChangeProposed",
    "TestsRan",
    "VerifyResult",
    "CodeResultRecorded",
    "AutoRepairApplied",
    "WorkAborted",
    "WorkerHeartbeat",
    "WorkerActivity",
    "CodingRun",
    "CodingEngine",
    "_lint_spec",
)


# --- Events — the pipeline vocabulary (eid prefixes W/P/T/V/K; no collision
# with hypothesis's F/Q/E/H/X/R/C/A); refs link each stage to its upstream one. ---


CodingChainEvent = ChainEvent


class WorkPlanned(EngineEvent, CodingChainEvent):
    """The implementation plan for a coding spec — what the implementer executes."""

    approach: str = Field(description="How the change will be made, in concrete steps.")
    files_to_touch: list[str] = Field(
        default_factory=list, description="The files expected to be created or modified."
    )
    test_strategy: str = Field(
        default="", description="How the change will be proven (which tests, what they assert)."
    )
    acceptance_criteria: list[str] = Field(
        default_factory=list, description="The conditions that mean the work is done and correct."
    )


class ChangeProposed(EngineEvent, CodingChainEvent):
    """A code change the implementer made via its tools; re-emitted once per fix round."""

    plan_ref: str = Field(default="", description="Id of the WorkPlanned this implements.")
    summary: str = Field(description="What was changed, stated concretely.")
    files_touched: list[str] = Field(
        default_factory=list, description="The files actually created or modified."
    )
    test_cmd: str = Field(
        default="",
        description="The command the implementer believes proves the change "
        "(advisory; the engine runs the spec's declared test_cmd as ground truth).",
    )


class TestsRan(EngineEvent, CodingChainEvent):
    """Ground truth: subprocess outcome of the declared test command. ``passed`` is the exit code, never a model claim."""

    # Not a pytest test class — the name starts with "Test" but it is an event.
    __test__ = False

    change_ref: str = Field(default="", description="Id of the ChangeProposed this tested.")
    cmd: str = Field(description="The exact command that was run.")
    passed: bool = Field(description="True iff the process exited 0 (and did not time out).")
    returncode: int = Field(
        default=0, description="The process exit code (-1 on timeout/spawn error)."
    )
    timed_out: bool = Field(default=False, description="True if the command exceeded the timeout.")
    round: int = Field(
        default=0, description="Fix-loop round this run belongs to (0 = first pass)."
    )
    output_tail: str = Field(
        default="",
        description="Tail of combined stdout+stderr; the full capture is written to the export dir.",
    )
    output_file: str = Field(
        default="", description="Path to the full captured output, when an export dir is set."
    )


class VerifyResult(Verdict, CodingChainEvent):
    """The critic's call on whether the change meets acceptance criteria — casts ``Verdict`` plus refs and unmet-criteria list."""

    change_ref: str = Field(default="", description="Id of the ChangeProposed being verified.")
    tests_ref: str = Field(default="", description="Id of the TestsRan that produced ground truth.")
    meets_acceptance: bool = Field(
        default=False, description="True only if every acceptance criterion is satisfied."
    )
    unmet: list[str] = Field(
        default_factory=list, description="Acceptance criteria not yet satisfied by the change."
    )


class CodeResultRecorded(EngineEvent, CodingChainEvent):
    """Terminal coding-run result shaped for hypothesis ingestion via ``CodingRun.to_hypothesis_seeds``."""

    passed: bool = Field(description="Whether the declared test command ultimately passed.")
    measurements: dict[str, Any] = Field(
        default_factory=dict, description="Structured outcome — counts, rounds, the final command."
    )
    caveats: list[str] = Field(
        default_factory=list, description="Conditions that limit what this result shows."
    )
    experiment_ref: str = Field(
        default="", description="Originating experiment eid when seeded from a hypothesis run."
    )
    verdict_ref: str = Field(default="", description="Id of the VerifyResult, if one was produced.")


_EVENT_PREFIX: dict[type, str] = {
    WorkPlanned: "W",
    ChangeProposed: "P",
    TestsRan: "T",
    VerifyResult: "V",
    CodeResultRecorded: "K",
}

_REF_ATTRS = (
    "verdict_ref",
    "tests_ref",
    "change_ref",
    "plan_ref",
)


# --- Worker observability events (abort + heartbeat + activity) ---


class WorkAborted(EngineEvent):
    """Emitted when a stage is aborted by the stage watchdog."""

    stage: str = Field(default="")
    reason: str = Field(default="")
    elapsed_s: float = Field(default=0.0)
    limit_reached_at: str = Field(
        default="", description="UTC instant the stage reached its wall-clock limit (ISO 8601)."
    )
    overrun_s: float = Field(
        default=0.0, description="Seconds the stage ran past its limit before it stopped."
    )


class WorkerHeartbeat(EngineEvent):
    """Periodic liveness ping emitted while a stage is running."""

    elapsed_s: float = Field(description="Seconds since the run started.")
    stage: str = Field(default="implement")


class WorkerActivity(EngineEvent):
    """Emitted when a file in the workspace is written during a stage."""

    path: str = Field(description="Workspace-relative path that changed.")
    elapsed_s: float = Field(description="Seconds since the run started.")


class AutoRepairApplied(EngineEvent):
    """Emitted when the harness auto-applies a repair command before a test gate;
    distinct from a worker fix round (the harness normalized the diff mechanically)."""

    cmd: str = Field(description="The auto-repair command that was run.")
    files: list[str] = Field(
        default_factory=list,
        description="Workspace-relative paths whose mtime changed after the command.",
    )
    round: int = Field(
        default=0, description="Fix-loop round this repair belongs to (0 = first pass)."
    )


# --- Spec lint ---

_RE_ACCEPTANCE = re.compile(r"acceptance.{0,20}criteria|acceptance:", re.IGNORECASE)
_RE_TEST_CMD = re.compile(r"test_cmd\s*:", re.IGNORECASE)
_RE_COUNT_ASSERT = re.compile(r"\d+\s*(test|case|item|assert|pass)", re.IGNORECASE)
_RE_FILE_PATH = re.compile(r"(?:^|[\s(\"'])(/[\w/.\-]+\.[\w]+)", re.MULTILINE)


def _lint_spec(
    spec: str | dict[str, Any],
    *,
    workspace: str | Path | None = None,
    strict: bool = False,
) -> list[str]:
    """Return a list of warning strings for common spec deficiencies.

    Pass *strict=True* to raise ValueError on the first warning instead.
    """
    text = spec if isinstance(spec, str) else json.dumps(spec)
    warnings: list[str] = []
    if not _RE_ACCEPTANCE.search(text):
        warnings.append("spec has no acceptance criteria — add an 'acceptance criteria:' section")
    if _RE_TEST_CMD.search(text) and not _RE_COUNT_ASSERT.search(text):
        warnings.append(
            "spec has a test_cmd but no count assertion (e.g. '3 tests pass') — hard to verify"
        )
    if workspace is not None:
        for m in _RE_FILE_PATH.finditer(text):
            candidate = Path(m.group(1))
            if candidate.is_absolute() and not candidate.exists():
                warnings.append(f"referenced path does not exist: {candidate}")
    if strict and warnings:
        raise ValueError(warnings[0])
    return warnings


# --- Spec normalization ---


def _normalize_spec(spec: str | dict[str, Any]) -> tuple[str, str]:
    """Return (task_text, experiment_ref) for a string spec or a hypothesis-exported experiment dict."""
    if isinstance(spec, str):
        text = spec.strip()
        if not text:
            raise ValueError("coding spec is empty")
        return text, ""
    if isinstance(spec, dict):
        parts = []
        if procedure := str(spec.get("procedure", "")).strip():
            parts.append(f"- procedure: {procedure}")
        if dataset := str(spec.get("dataset", "")).strip():
            parts.append(f"- dataset / fixtures: {dataset}")
        if acceptance := str(spec.get("acceptance", "")).strip():
            parts.append(f"- acceptance: {acceptance}")
        if method := str(spec.get("method", "")).strip():
            parts.append(f"- method: {method}")
        if not parts:
            raise ValueError("coding spec dict has no procedure/acceptance/dataset/method")
        text = "Implement and validate this experiment:\n" + "\n".join(parts)
        return text, str(spec.get("eid", "") or "")
    raise TypeError(f"coding spec must be str or dict, got {type(spec)!r}")


# --- Instructions ---


def _plan_instruction(task_text: str, workspace: str) -> str:
    return (
        f"You are planning a coding task. Workspace: {workspace}\n\n"
        f"# Task\n{task_text}\n\n"
        "Inspect the workspace if needed, then emit a work_planned with: approach "
        "(the concrete steps to make the change), files_to_touch (the files you "
        "expect to create or modify), test_strategy (how the change is proven — "
        "which tests, what they assert), acceptance_criteria (the conditions that "
        "mean the work is done and correct). Do not write code yet — plan only."
    )


def _implement_instruction(plan: WorkPlanned, task_text: str, workspace: str) -> str:
    files = ", ".join(plan.files_to_touch) if plan.files_to_touch else "(decide as you go)"
    accept = "; ".join(plan.acceptance_criteria) if plan.acceptance_criteria else "(meet the task)"
    return (
        f"Implement the plan in the workspace ({workspace}). Use your coding tools — "
        "read files, edit them, run commands — across as many turns as you need.\n\n"
        f"# Task\n{task_text}\n\n"
        f"# Plan ({plan.eid})\n"
        f"- approach: {plan.approach}\n"
        f"- files to touch: {files}\n"
        f"- test strategy: {plan.test_strategy or '(use the task)'}\n"
        f"- acceptance: {accept}\n\n"
        "When the change is in place, emit a change_proposed with: summary (what you "
        "changed), files_touched (the files you actually created or modified), "
        f"test_cmd (the command that proves it), plan_ref='{plan.eid}'. Make the "
        "change real on disk before emitting — the engine runs the test command "
        "itself and trusts only its exit code."
    )


def _fix_instruction(t: TestsRan, plan: WorkPlanned, round_no: int, max_rounds: int) -> str:
    accept = "; ".join(plan.acceptance_criteria) if plan.acceptance_criteria else "(meet the task)"
    return (
        f"The test command failed (fix round {round_no}/{max_rounds}). Diagnose the "
        "failure from the output below, fix the code with your tools, then emit a "
        f"new change_proposed (summary, files_touched, test_cmd, plan_ref='{plan.eid}').\n\n"
        f"# Failing command\n{t.cmd}\n\n"
        f"# Output (exit {t.returncode}{', TIMED OUT' if t.timed_out else ''})\n{t.output_tail}\n\n"
        f"# Acceptance criteria\n{accept}\n\n"
        "Read the actual error before changing anything; do not retry the same edit "
        "blindly. Make the fix real on disk before emitting."
    )


def _verify_instruction(plan: WorkPlanned, change: ChangeProposed, t: TestsRan, diff: str) -> str:
    accept = (
        "\n".join(f"- {c}" for c in plan.acceptance_criteria)
        if plan.acceptance_criteria
        else "(none stated — judge against the task)"
    )
    diff_block = diff.strip() or "(no diff captured — the change may be untracked or empty)"
    return (
        "Review the implemented change against its acceptance criteria. Ground truth "
        f"is the test result, not the diff's appearance.\n\n"
        f"# Acceptance criteria\n{accept}\n\n"
        f"# Test outcome\ncommand: {t.cmd}\npassed: {t.passed} (exit {t.returncode})\n\n"
        f"# Change summary ({change.eid})\n{change.summary}\n\n"
        f"# Diff\n```diff\n{diff_block}\n```\n\n"
        "Emit a verify_result with: verdict (APPROVE | APPROVE-WITH-FIXES | "
        "REQUEST-CHANGES | REJECT), rationale, meets_acceptance (true only if every "
        "criterion is satisfied), unmet (criteria not yet satisfied), "
        f"change_ref='{change.eid}', tests_ref='{t.eid}'. A passing test with unmet "
        "acceptance is still APPROVE-WITH-FIXES at best."
    )


# --- Run context ---


class CodingRun(ChainRun):
    """Per-run state for a CodingEngine run: event store, eid counters, workspace, test command, and diff capture."""

    _chain_event_cls = CodingChainEvent
    _event_prefix_map = _EVENT_PREFIX  # filled after class definition below

    def __init__(self, engine: Engine, **kwargs: Any) -> None:
        super().__init__(engine, **kwargs)
        self.workspace: str = str(Path.cwd())
        self.test_cmd: str | list[str] = ""
        self.task_text: str = ""
        self.experiment_ref: str = ""
        self.diff: str = ""
        self.export_dir: Path | None = None
        self._test_runs: int = 0
        self._worker_command_env_names: frozenset[str] | None = None
        # Pre-implement workspace snapshot: path → porcelain XY status; None
        # means the snapshot could not be taken (non-git or spawn failure).
        self._ws_baseline: dict[str, str] | None = {}
        # Paths newly changed/added since the baseline (populated by _run).
        self._ws_delta: list[str] = []
        self._spec_lint_warnings: list[str] = []
        self._aborted: bool = False
        # One entry per stage that ran past its wall-clock limit, for the run's result.
        self._stage_overruns: list[dict[str, Any]] = []
        # Stage checkpoint (ADR-0034 Amendment 5), and the top of the workspace's repository
        # that its recorded paths are relative to.
        self._checkpoint: StageCheckpoint | None = None
        self._checkpoint_top: Path | None = None
        # The planner emitted nothing and the plan is the raw task.
        self._plan_degraded: bool = False
        # The change came from the checkpoint, so no implementer leg ran in this run.
        self._implement_reused: bool = False
        # Fix rounds that earlier runs of the checkpoint spent on the reused change.
        self._fix_rounds_spent: int = 0

    # -- typed overrides (narrower signatures than the Any base) ---------------

    def collect(self, event: CodingChainEvent) -> CodingChainEvent:
        return super().collect(event)  # type: ignore[return-value]

    def find(self, eid: str) -> CodingChainEvent | None:
        return super().find(eid)

    def last(self, event_type: type) -> Any | None:
        evs = self.store.get(event_type, [])
        return evs[-1] if evs else None

    def to_hypothesis_seeds(self) -> list[dict[str, Any]]:
        """Render each CodeResultRecorded as a ResultRecorded input dict for hypothesis ingestion."""
        seeds: list[dict[str, Any]] = []
        for k in self.events_of(CodeResultRecorded):
            # NaN in measurements would serialize into a durable artifact that
            # breaks for every reader but Python's own json module.
            raise_if_non_finite(k.measurements, default=str)
            seeds.append(
                {
                    "experiment_ref": k.experiment_ref,
                    "measurements": json.dumps(k.measurements, default=str, sort_keys=True),
                    "passed": k.passed,
                    "caveats": list(k.caveats),
                }
            )
        return seeds

    def export(self, dir_path: str | Path, *, report: str = "") -> dict[str, str]:
        """Write results.json and report.md to *dir_path*; returns paths dict. Full test output files are written separately during the run."""
        d = Path(dir_path)
        d.mkdir(parents=True, exist_ok=True)
        events = [e for evs in self.store.values() for e in evs]
        result = self.last(CodeResultRecorded)
        payload = {
            "root": self.root,
            "workspace": self.workspace,
            "agents_made": self.agents_made,
            "passed": bool(result.passed) if result else None,
            "events": [{"type": type(e).__name__, **e.model_dump()} for e in events],
            "refs": [[e.eid, _first_ref(e)] for e in events if _first_ref(e)],
            "hypothesis_seeds": self.to_hypothesis_seeds(),
        }
        results_path = d / "results.json"
        raise_if_non_finite(payload, default=str)
        results_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        md = _render_report(self, report)
        report_path = d / "report.md"
        report_path.write_text(md, encoding="utf-8")
        return {"results": str(results_path), "report": str(report_path)}


def _first_ref(e: CodingChainEvent) -> str:
    for attr in _REF_ATTRS:
        ref = getattr(e, attr, "")
        if ref:
            return ref
    return ""


def _render_report(run: CodingRun, report: str) -> str:
    plan = run.last(WorkPlanned)
    result = run.last(CodeResultRecorded)
    verdict = run.last(VerifyResult)
    parts = [f"# Coding run\n\n- root: {run.root}\n- workspace: {run.workspace}"]
    if result is not None:
        parts.append(f"\n- passed: {result.passed}")
        if result.experiment_ref:
            parts.append(f"\n- experiment_ref: {result.experiment_ref}")
    if plan is not None:
        parts.append(f"\n\n## Plan ({plan.eid})\n{plan.approach}")
        if plan.acceptance_criteria:
            parts.append(
                "\n\n### Acceptance\n" + "\n".join(f"- {c}" for c in plan.acceptance_criteria)
            )
    parts.append(f"\n\n## Test runs ({len(run.events_of(TestsRan))})")
    for t in run.events_of(TestsRan):
        parts.append(f"\n- round {t.round}: `{t.cmd}` -> passed={t.passed} (exit {t.returncode})")
    if verdict is not None:
        parts.append(f"\n\n## Verdict ({verdict.eid})\n{verdict.verdict} — {verdict.rationale}")
        if verdict.unmet:
            parts.append("\n\n### Unmet criteria\n" + "\n".join(f"- {u}" for u in verdict.unmet))
    if report.strip():
        parts.append(f"\n\n---\n\n{report.strip()}")
    return "".join(parts) + "\n"


# --- Engine ---


# Stage checkpoint units (ADR-0034 Amendment 5).
_PLAN_UNIT = "plan"
_IMPLEMENT_UNIT = "implement"
# A workspace refusal names this many moved paths and counts the rest.
_MOVED_NAMED = 20


class CodingEngine(Engine):
    """Gated plan/implement/test/fix/verify engine (stateless config). See docs/reference/engines.md for parameter details."""

    run_context_cls: type[EngineRun] = CodingRun

    def __init__(
        self,
        *,
        plan_role: str = "analyst",
        implement_role: str = "implementer",
        verify_role: str = "critic",
        coding_tools: tuple[str, ...] = ("coding",),
        implement_permissions: str | None = "safe",
        max_fix_rounds: int = 3,
        test_timeout_s: float = 600.0,
        repair_retries: int = 1,
        turn_timeout_s: float | None = 600.0,
        strict_spec: bool = False,
        heartbeat_interval_s: float | None = 30.0,
        stage_timeout_s: float | None = None,
        # per-stage tool grants (worker only; judge/plan/verify excluded)
        worker_extra_tools: tuple[str, ...] = (),
        worker_mcp_servers: list[str] | None = None,
        worker_extra_prompt: str | None = None,
        # mechanical-repair efficiency
        auto_repair_cmds: list[str] | None = None,
        fast_test_cmd: str | list[str] | None = None,
        command_env_allowlist: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.plan_role = plan_role
        self.implement_role = implement_role
        self.verify_role = verify_role
        self.coding_tools = tuple(coding_tools)
        self.implement_permissions = implement_permissions
        self.max_fix_rounds = max_fix_rounds
        self.test_timeout_s = test_timeout_s
        self.repair_retries = repair_retries
        self.turn_timeout_s = turn_timeout_s
        self.strict_spec = strict_spec
        self.heartbeat_interval_s = heartbeat_interval_s
        self.stage_timeout_s = stage_timeout_s
        self.worker_extra_tools = tuple(worker_extra_tools)
        self.worker_mcp_servers = list(worker_mcp_servers) if worker_mcp_servers else None
        self.worker_extra_prompt = worker_extra_prompt
        self.auto_repair_cmds = list(auto_repair_cmds) if auto_repair_cmds else []
        self.fast_test_cmd = fast_test_cmd
        self.command_env_allowlist = normalize_command_env_allowlist(command_env_allowlist)

    # -- lifecycle ------------------------------------------------------------

    async def run(  # type: ignore[override]
        self,
        spec: str | dict[str, Any],
        *,
        test_cmd: str | list[str],
        workspace: str | None = None,
        export_dir: str | Path | None = None,
        checkpoint: str | Path | None = None,
        session: Any = None,
        on_event: Any = None,
        on_branch_created: Any = None,
    ) -> CodeResultRecorded:
        """Normalize *spec* exactly once before creating run state; raises ValueError/TypeError for malformed specs before session initialization.

        With *checkpoint*, the plan and the implemented change are saved to that file with
        the workspace as it stood, and a run that finds the file reuses them when the
        workspace has not moved (ADR-0034 Amendment 5). The change is saved again after
        each test run, with the fix rounds spent, so a resume continues from the last tested
        change with the rounds that remain. Test, fix and verify always run.
        """
        task_text, experiment_ref = _normalize_spec(spec)  # raises on bad input
        # Passed only when set, so an override of _run without the parameter still runs.
        extra: dict[str, Any] = {} if checkpoint is None else {"checkpoint": checkpoint}
        return await super().run(
            spec,
            test_cmd=test_cmd,
            workspace=workspace,
            export_dir=export_dir,
            **extra,
            _normalized=(task_text, experiment_ref),
            session=session,
            on_event=on_event,
            on_branch_created=on_branch_created,
        )

    async def _run(
        self,
        run: CodingRun,
        spec: str | dict[str, Any],
        *,
        test_cmd: str | list[str],
        workspace: str | None = None,
        export_dir: str | Path | None = None,
        checkpoint: str | Path | None = None,
        _normalized: tuple[str, str] | None = None,
    ) -> CodeResultRecorded:
        """Drive *spec* through plan -> implement -> test -> [fix loop] -> verify -> conclude; returns the terminal CodeResultRecorded."""
        if not test_cmd:
            raise ValueError("test_cmd is required — the engine needs ground truth to gate on")
        if _normalized is not None:
            task_text, experiment_ref = _normalized
        else:
            # Direct _run() call without the run() gate (e.g. tests): normalize here.
            task_text, experiment_ref = _normalize_spec(spec)
        run.task_text = task_text
        run.experiment_ref = experiment_ref
        run.test_cmd = test_cmd
        run.workspace = str(Path(workspace).expanduser()) if workspace else str(Path.cwd())
        run.root = task_text
        run.export_dir = Path(export_dir) if export_dir is not None else None
        if run.export_dir is not None:
            run.export_dir.mkdir(parents=True, exist_ok=True)

        # Collector first: stamps eids before anything reads them. The pipeline
        # is sequential (no reactive spawning), so the observer only stamps + stores.
        run.observe(CodingChainEvent, lambda e, _c: run.collect(e))

        lint_warnings = _lint_spec(task_text, workspace=run.workspace, strict=self.strict_spec)
        for w in lint_warnings:
            run.notify("spec_lint_warning", warning=w)
        if lint_warnings:
            run._spec_lint_warnings = lint_warnings

        if checkpoint is not None:
            # Read, locked and checked against the workspace before any agent is made.
            run._checkpoint = await self._open_checkpoint(run, checkpoint)
        try:
            return await self._run_stages(run)
        finally:
            if run._checkpoint is not None:
                run._checkpoint.close()

    async def _run_stages(self, run: CodingRun) -> CodeResultRecorded:
        store = run._checkpoint
        if store is not None and store.has(_PLAN_UNIT):
            plan = await self._reuse_plan(run)
        else:
            plan = await self._plan(run)
            if not run._plan_degraded:
                await self._record_workspace_unit(run, _PLAN_UNIT, [plan])
        if store is not None and store.has(_IMPLEMENT_UNIT):
            change = await self._reuse_implement(run)
        else:
            # Snapshot before the implementer runs so the post-implement check
            # computes a delta, not an absolute status read.
            run._ws_baseline = await self._capture_ws_baseline(run)
            change = await self._implement(run, plan)
            if run._aborted:
                return await self._conclude(run, passed=False, caveat="stage aborted by watchdog")
            if change is None:
                # Emission is metadata; the workspace delta is ground truth. Delta
                # non-empty -> proceed to test gate; empty -> no-change verdict.
                delta, check_failed = await self._workspace_changed(run)
                run._ws_delta = delta
                if check_failed:
                    # Cannot prove workspace unchanged — treat as unknown, not no-work.
                    run.notify("workspace_check_failed")
                    change = run.collect(
                        ChangeProposed(
                            summary="(synthesized — workspace check failed; test gate is authoritative)",
                            files_touched=[],
                            plan_ref=plan.eid,
                        )
                    )
                elif not delta:
                    return await self._conclude(
                        run, passed=False, caveat="implementer emitted no change"
                    )
                else:
                    # Work detected despite emission failure — synthesize a minimal
                    # ChangeProposed and proceed; treat the emission gap as a warning.
                    run.notify("metadata_missing", work_detected=True, files=delta)
                    change = run.collect(
                        ChangeProposed(
                            summary="(synthesized from workspace — implementer emitted no structured change)",
                            files_touched=delta,
                            plan_ref=plan.eid,
                        )
                    )
            await self._record_change(run, fix_rounds=0)

        tests = await self._test(run, change, round_no=0)
        await self._record_change(run, fix_rounds=run._fix_rounds_spent, again=True)
        change, tests = await self._fix_loop(run, plan, change, tests)
        if run._aborted:
            return await self._conclude(run, passed=False, caveat="stage aborted by watchdog")
        await self._verify(run, plan, change, tests)
        return await self._conclude(run, passed=tests.passed)

    # -- checkpoint -------------------------------------------------------------

    async def _open_checkpoint(self, run: CodingRun, checkpoint: str | Path) -> StageCheckpoint:
        """Lock and read *checkpoint* for this task, workspace and settings, or raise.

        The last unit the file holds must find the workspace as that unit recorded it: the
        same HEAD, every recorded path in the same state, and no path that ``git status``
        lists now and the record does not name.
        """
        top = await self._git_bytes(run, ["rev-parse", "--show-toplevel"])
        if not top or not top.strip():
            raise CheckpointError(
                f"checkpoint {checkpoint}: the workspace {run.workspace} is not a git working "
                "tree, so a reused plan or change could not be checked against it"
            )
        run._checkpoint_top = Path(os.fsdecode(top.rstrip(b"\n")))
        stages = ("plan", "implement")

        def inputs() -> dict[str, Any]:
            # Read again before each save and each agent build, so a setting changed
            # during the run stops the saves rather than being saved under this digest.
            return {
                "task": run.task_text,
                "experiment_ref": run.experiment_ref,
                "workspace": os.path.realpath(run.workspace),
                "roles": {"plan": self.plan_role, "implement": self.implement_role},
                "models": {stage: self.model_for(stage) for stage in stages},
                "efforts": {stage: self.effort_for(stage) for stage in stages},
                "implement": {
                    "tools": list(self.coding_tools + self.worker_extra_tools),
                    "permissions": self.implement_permissions,
                    "mcp_servers": self.worker_mcp_servers,
                    "extra_prompt": self.worker_extra_prompt,
                },
                **self._pack_digest((self.plan_role, self.implement_role)),
            }

        store = StageCheckpoint(
            checkpoint,
            engine="coding",
            inputs=inputs,
            event_types=(WorkPlanned, ChangeProposed),
        ).open()
        try:
            _check_units(store)
            if store.has(_IMPLEMENT_UNIT):
                await self._check_workspace(run, store, _IMPLEMENT_UNIT)
            elif store.has(_PLAN_UNIT):
                await self._check_workspace(run, store, _PLAN_UNIT)
        except BaseException:
            store.close()
            raise
        return store

    async def _check_workspace(self, run: CodingRun, store: StageCheckpoint, unit: str) -> None:
        """Refuse unless the workspace is as *unit* recorded it, naming what moved.

        A recorded path that is not inside the repository, in the form the guard writes,
        is refused before anything is read: the file is input, and its paths are stat'ed
        and hashed.
        """
        recorded = store.state(unit) or {}
        top = run._checkpoint_top
        if top is None:  # set by _open_checkpoint before any state is read
            raise RuntimeError("the workspace guard ran before the checkpoint was opened")
        paths = recorded.get("paths") or {}
        stray = sorted(name for name in paths if not _is_repo_key(top, name))
        if stray:
            named = ", ".join(repr(name) for name in stray[:_MOVED_NAMED])
            if len(stray) > _MOVED_NAMED:
                named += f" and {len(stray) - _MOVED_NAMED} more"
            raise CheckpointError(
                f"checkpoint {store.path} holds a {unit} unit that records paths outside "
                f"the repository: {named}"
            )
        current = await self._workspace_state(run, store, extra=paths)
        moved = workspace_moves(recorded, current)
        if current["head"] == recorded.get("head") and not moved:
            return
        parts = [f"checkpoint {store.path}: the workspace changed since the {unit} unit completed"]
        if current["head"] != recorded.get("head"):
            parts.append(
                f"HEAD is {current['head'] or 'unborn'} where the unit recorded "
                f"{recorded.get('head') or 'unborn'}"
            )
        if moved:
            named = ", ".join(moved[:_MOVED_NAMED])
            if len(moved) > _MOVED_NAMED:
                named += f" and {len(moved) - _MOVED_NAMED} more"
            parts.append(f"moved: {named}")
        raise CheckpointError("; ".join(parts))

    async def _git_bytes(self, run: CodingRun, args: list[str]) -> bytes | None:
        """Whole, undecoded stdout of one git command in the workspace, or None when it fails.

        The workspace guard reads every path git lists, so its reads are never truncated.
        """
        env = command_environment(
            declared_names=run._worker_command_env_names,
            command_env_allowlist=self.command_env_allowlist,
        )

        def call() -> bytes | None:
            try:
                done = subprocess.run(  # noqa: S603 — fixed "git" argv, no shell
                    ["git", *args],  # noqa: S607 — git resolves from PATH, as the other reads do
                    cwd=run.workspace,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            return done.stdout if done.returncode == 0 else None

        return await run_sync(call)

    async def _workspace_state(
        self, run: CodingRun, store: StageCheckpoint, *, extra: Iterable[str] = ()
    ) -> dict[str, Any]:
        """HEAD, the paths ``git status`` lists, and the state of those and of *extra*.

        Paths are relative to the top of the workspace's repository. The checkpoint, its
        lock and the run's export directory are the run's own files and never counted.
        """
        top = run._checkpoint_top
        if top is None:  # set by _open_checkpoint before any state is read
            raise RuntimeError("the workspace guard ran before the checkpoint was opened")
        listing = await self._git_bytes(
            run, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
        )
        if listing is None:
            raise CheckpointError(
                f"checkpoint {store.path}: git status failed in the workspace {run.workspace}, "
                "so its state could not be read"
            )
        head = await self._git_bytes(run, ["rev-parse", "--verify", "--quiet", "HEAD"])
        entries = _porcelain_entries(listing)
        untracked = {path for status, path in entries if status == b"??"}
        own = _own_files(top, store, run.export_dir, untracked)
        listed = sorted(path for _, path in entries if not own(path))
        names = sorted(set(listed) | {path for path in extra if not own(path)})
        return {
            "head": os.fsdecode(head).strip() or None if head else None,
            "listed": listed,
            "paths": await run_sync(_path_states, top, names),
        }

    async def _record_workspace_unit(
        self,
        run: CodingRun,
        unit: str,
        events: list[Any],
        *,
        extra: Iterable[str] = (),
        more: Mapping[str, Any] | None = None,
    ) -> bool:
        """Save *unit* with the workspace as it stands now, and say whether it was saved.

        Nothing is saved without a checkpoint. *extra* names files the stage said it
        touched, relative to the workspace or absolute, so a file that ended clean or
        ignored is still guarded. A unit that names a path outside the repository is not
        saved, because the guard cannot read that path; it is reported as
        ``checkpoint_unit_skipped``, so a resume runs the stage again. A workspace that
        cannot be read is reported as ``checkpoint_write_failed`` and the unit is not saved.
        """
        store = run._checkpoint
        top = run._checkpoint_top
        if store is None or top is None:
            return False
        extra = list(extra)
        names = [_repo_path(top, path, run.workspace) for path in extra]
        outside = [os.fspath(path) for path, name in zip(extra, names, strict=True) if name is None]
        if outside:
            run.notify("checkpoint_unit_skipped", unit=unit, outside_repository=outside)
            return False
        try:
            current = await self._workspace_state(
                run, store, extra=[name for name in names if name is not None]
            )
        except CheckpointError as exc:
            run.notify("checkpoint_write_failed", unit=unit, error=str(exc))
            return False
        state = {"head": current["head"], "paths": current["paths"], **(more or {})}
        return record_unit(run, unit, events, state=state)

    async def _record_change(self, run: CodingRun, *, fix_rounds: int, again: bool = False) -> None:
        """Save the implement unit: every change so far, the workspace now, the rounds spent.

        A change is saved only on top of the plan it implemented. After a test run
        (*again*) the unit is saved only when one was saved before, so a change that was
        never recorded, such as one naming a path outside the repository, stays unrecorded.
        When the unit cannot be saved, the one an earlier record saved is dropped: it holds
        an older change and fewer rounds than were spent, so a resume must not reuse it.
        When the file cannot be rewritten to drop it, the file is removed, so a resume
        starts again from the plan; when it cannot be removed either, this raises
        :class:`CheckpointError` and the run stops.
        """
        store = run._checkpoint
        if store is None or not store.has(_PLAN_UNIT):
            return
        if again and not store.has(_IMPLEMENT_UNIT):
            return
        changes = run.events_of(ChangeProposed)
        saved = await self._record_workspace_unit(
            run,
            _IMPLEMENT_UNIT,
            changes,
            extra=[path for c in changes for path in c.files_touched],
            more={
                "baseline": run._ws_baseline,
                "delta": list(run._ws_delta),
                "fix_rounds": fix_rounds,
            },
        )
        if not saved and store.has(_IMPLEMENT_UNIT):
            try:
                store.discard([_IMPLEMENT_UNIT])
            except CheckpointError as exc:
                run.notify("checkpoint_write_failed", unit=_IMPLEMENT_UNIT, error=str(exc))
                # The file still holds the older unit. Removing it needs no new space, so
                # it can succeed where the rewrite failed; it raises when it cannot.
                store.remove()
                run.notify("checkpoint_removed", path=str(store.path))

    async def _reuse_plan(self, run: CodingRun) -> WorkPlanned:
        store = run._checkpoint
        assert store is not None
        for event in store.events(_PLAN_UNIT):
            await run.emit(event)
        plan = run.last(WorkPlanned)
        if plan is None:
            raise RuntimeError("the reused plan was not collected by the run")
        run.notify("stage_reused", stage="plan")
        return plan

    async def _reuse_implement(self, run: CodingRun) -> ChangeProposed:
        store = run._checkpoint
        assert store is not None
        for event in store.events(_IMPLEMENT_UNIT):
            await run.emit(event)
        change = run.last(ChangeProposed)
        if change is None:
            raise RuntimeError("the reused change was not collected by the run")
        state = store.state(_IMPLEMENT_UNIT) or {}
        baseline = state.get("baseline")
        run._ws_baseline = dict(baseline) if isinstance(baseline, dict) else None
        run._ws_delta = list(state.get("delta") or [])
        run._fix_rounds_spent = state.get("fix_rounds", 0)
        run._implement_reused = True
        run.notify("stage_reused", stage="implement")
        return change

    # -- stages ---------------------------------------------------------------

    async def _plan(self, run: CodingRun) -> WorkPlanned:
        emits = (WorkPlanned,)
        async with run._sem:
            agent = await run.make_agent(
                self.plan_role,
                name="plan",
                model=self.model_for("plan"),
                emits=emits,
            )
            stage_coro = run.operate_with_repair(
                agent,
                _plan_instruction(run.task_text, run.workspace),
                arrived=lambda: bool(run.events_of(WorkPlanned)),
                emits=emits,
                retries=self.repair_retries,
            )
            # Soft watchdog: a hung planner is bounded but not fatal — the
            # missing-plan branch below degrades to the raw task, so plan
            # timeout must not poison run._aborted (which would fail the run).
            await self._run_stage_with_watchdog(run, stage_coro, "plan", hard=False)
        plan = run.last(WorkPlanned)
        if plan is None:
            # Degrade rather than crash: implement against the raw task.
            run._plan_degraded = True
            plan = run.collect(WorkPlanned(approach=run.task_text))
            run.notify("plan_missing", eid=plan.eid)
        return plan

    async def _make_implementer(self, run: CodingRun) -> Any:
        """Build the implementer leg wrapped in the turn timeout; the caller holds ``run._sem``."""
        all_worker_tools = self.coding_tools + self.worker_extra_tools
        worker_names: frozenset[str] | None = None

        def receive_worker_names(names: frozenset[str]) -> None:
            nonlocal worker_names
            worker_names = names

        agent = await run.make_agent(
            self.implement_role,
            name="implement",
            model=self.model_for("implement"),
            tools=all_worker_tools,
            permissions=self.implement_permissions if all_worker_tools else None,
            cwd=run.workspace,
            emits=(ChangeProposed,),
            mcp_servers=self.worker_mcp_servers,
            extra_prompt=self.worker_extra_prompt,
            command_env_allowlist=self.command_env_allowlist,
            _command_env_names_out=receive_worker_names,
        )
        if worker_names is not None:
            run._worker_command_env_names = worker_names
        return self._wrap_turn_timeout(agent, run)

    async def _implement(self, run: CodingRun, plan: WorkPlanned) -> ChangeProposed | None:
        emits = (ChangeProposed,)
        before = len(run.events_of(ChangeProposed))
        async with run._sem:
            wrapped = await self._make_implementer(run)
            heartbeat_task = self._start_heartbeat(run, stage="implement")
            try:
                stage_coro = run.operate_with_repair(
                    wrapped,
                    _implement_instruction(plan, run.task_text, run.workspace),
                    arrived=lambda: len(run.events_of(ChangeProposed)) > before,
                    emits=emits,
                    retries=self.repair_retries,
                )
                await self._run_stage_with_watchdog(run, stage_coro, "implement")
            finally:
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat_task
        run._implementer = wrapped  # reused by the fix loop — same branch, more turns
        return run.last(ChangeProposed)

    async def _apply_auto_repairs(
        self, run: CodingRun, *, round_no: int
    ) -> list[AutoRepairApplied]:
        """Run each auto_repair_cmd in sequence, emitting AutoRepairApplied per command; a failed command is notified, never raised."""
        if not self.auto_repair_cmds:
            return []
        applied: list[AutoRepairApplied] = []
        ws = Path(run.workspace)
        for raw_cmd in self.auto_repair_cmds:
            # Snapshot mtimes before running so we can report changed files.
            before_mtimes: dict[str, float] = {}
            try:
                for p in ws.rglob("*"):
                    if p.is_file():
                        before_mtimes[str(p)] = p.stat().st_mtime
            except Exception:  # noqa: BLE001
                logger.debug("auto_repair mtime snapshot failed", exc_info=True)
            cmd, shell = _resolve_cmd(raw_cmd)
            result = await run_sync(
                _subprocess_sync,
                cmd,
                shell,
                120.0,
                run.workspace,
                env=command_environment(
                    declared_names=run._worker_command_env_names,
                    command_env_allowlist=self.command_env_allowlist,
                ),
            )
            if int(result.get("returncode", -1)) != 0:
                run.notify(
                    "auto_repair_failed",
                    cmd=raw_cmd,
                    returncode=result.get("returncode"),
                    round=round_no,
                )
                continue
            changed: list[str] = []
            try:
                for p in ws.rglob("*"):
                    if p.is_file():
                        key = str(p)
                        if before_mtimes.get(key) != p.stat().st_mtime:
                            rel = str(p.relative_to(ws)) if p.is_relative_to(ws) else key
                            changed.append(rel)
            except Exception:  # noqa: BLE001
                logger.debug("auto_repair changed-file scan failed", exc_info=True)
            ev = AutoRepairApplied(cmd=raw_cmd, files=sorted(changed), round=round_no)
            await run.emit(ev)
            applied.append(ev)
        return applied

    async def _run_subprocess_gate(
        self,
        run: CodingRun,
        change: ChangeProposed,
        cmd_source: str | list[str],
        *,
        round_no: int,
        notify_event: str,
    ) -> TestsRan:
        """Run cmd_source as a subprocess and emit a TestsRan; shared by _test and _fast_test."""
        cmd, shell = _resolve_cmd(cmd_source)
        cmd_str = cmd_source if isinstance(cmd_source, str) else " ".join(cmd_source)
        run.notify(notify_event, change=change.eid, round=round_no, cmd=cmd_str)
        result = await run_sync(
            _subprocess_sync,
            cmd,
            shell,
            self.test_timeout_s,
            run.workspace,
            env=command_environment(
                declared_names=run._worker_command_env_names,
                command_env_allowlist=self.command_env_allowlist,
            ),
        )
        combined = (result.get("stdout", "") + result.get("stderr", "")).rstrip()
        returncode = int(result.get("returncode", -1))
        timed_out = bool(result.get("timed_out", False))
        passed = returncode == 0 and not timed_out
        output_file = self._write_output(run, combined)
        tests = TestsRan(
            change_ref=change.eid,
            cmd=cmd_str,
            passed=passed,
            returncode=returncode,
            timed_out=timed_out,
            round=round_no,
            output_tail=_tail(combined),
            output_file=output_file,
        )
        await run.emit(tests)
        return run.last(TestsRan)

    async def _test(self, run: CodingRun, change: ChangeProposed, *, round_no: int) -> TestsRan:
        """Run the declared test command as a subprocess; passed is the process exit code, never a model claim."""
        await self._apply_auto_repairs(run, round_no=round_no)
        return await self._run_subprocess_gate(
            run, change, run.test_cmd, round_no=round_no, notify_event="testing"
        )

    async def _fast_test(
        self, run: CodingRun, change: ChangeProposed, *, round_no: int
    ) -> TestsRan | None:
        """Run fast_test_cmd as an incremental gate; None if unconfigured. Auto-repair does NOT run here — only in _test(), the authoritative leg."""
        if self.fast_test_cmd is None:
            return None
        return await self._run_subprocess_gate(
            run, change, self.fast_test_cmd, round_no=round_no, notify_event="fast_testing"
        )

    async def _fix_loop(
        self, run: CodingRun, plan: WorkPlanned, change: ChangeProposed, tests: TestsRan
    ) -> tuple[ChangeProposed, TestsRan]:
        """Re-prompt the implementer on failure and re-test, bounded by max_fix_rounds.
        Mechanical rounds (auto-repair alone) skip the judge gate; substantive ones go through."""
        agent = getattr(run, "_implementer", None)
        # A reused change continues the round count of the runs before this one.
        spent = getattr(run, "_fix_rounds_spent", 0)
        if (
            agent is None
            and getattr(run, "_implement_reused", False)
            and not tests.passed
            and spent < self.max_fix_rounds
        ):
            # The change came from the checkpoint, so no implementer ran in this run. A fix
            # round starts a fresh one, which sees the fix instruction and not the earlier
            # implement turns.
            async with run._sem:
                agent = await self._make_implementer(run)
            run._implementer = agent
            run.notify("implementer_started", reason="implement_reused")
        round_no = spent
        while not tests.passed and round_no < self.max_fix_rounds and agent is not None:
            round_no += 1
            # Mechanical iff auto-repair is configured and the failure looks pure fmt/lint.
            is_mechanical = bool(self.auto_repair_cmds) and _looks_mechanical(tests)
            if is_mechanical:
                run.notify("fix_mechanical", round=round_no)
            else:
                subject = (
                    f"fix round {round_no}: test `{tests.cmd}` failed (exit {tests.returncode})"
                )
                if not await self.judge(run, f"fix-{round_no}", subject):
                    run.notify("fix_gated", round=round_no)
                    break
            before = len(run.events_of(ChangeProposed))
            if is_mechanical:
                # auto_repair_cmds already corrected the workspace — re-test directly.
                pass
            else:
                async with run._sem:
                    stage_coro = run.operate_with_repair(
                        agent,
                        _fix_instruction(tests, plan, round_no, self.max_fix_rounds),
                        arrived=lambda n=before: len(run.events_of(ChangeProposed)) > n,
                        emits=(ChangeProposed,),
                        retries=self.repair_retries,
                    )
                    await self._run_stage_with_watchdog(run, stage_coro, f"fix-{round_no}")
                if run._aborted:
                    break
                new_change = run.last(ChangeProposed)
                if new_change is change:
                    run.notify("fix_no_change", round=round_no)
                    break
                change = new_change
            # fast_test_cmd gates intermediate substantive rounds; the full
            # test_cmd always runs as the final ground-truth leg.
            if (
                not is_mechanical
                and self.fast_test_cmd is not None
                and round_no < self.max_fix_rounds
            ):
                fast = await self._fast_test(run, change, round_no=round_no)
                if fast is not None and not fast.passed:
                    # Not yet the authoritative result — only feeds the fix instruction.
                    tests = fast
                    await self._record_change(run, fix_rounds=round_no, again=True)
                    continue
            tests = await self._test(run, change, round_no=round_no)
            await self._record_change(run, fix_rounds=round_no, again=True)
        if not tests.passed:
            run.notify("fix_exhausted", rounds=round_no, passed=False)
        return change, tests

    async def _verify(
        self, run: CodingRun, plan: WorkPlanned, change: ChangeProposed, tests: TestsRan
    ) -> VerifyResult | None:
        run.diff = await self._capture_diff(run)
        emits = (VerifyResult,)
        async with run._sem:
            # exempt: the verdict must report even if the fix-round budget is spent.
            agent = await run.make_agent(
                self.verify_role,
                name="verify",
                model=self.model_for("verify"),
                emits=emits,
                exempt=True,
            )
            stage_coro = run.operate_with_repair(
                agent,
                _verify_instruction(plan, change, tests, run.diff),
                arrived=lambda: bool(run.events_of(VerifyResult)),
                emits=emits,
                retries=self.repair_retries,
            )
            # Soft watchdog: verify is advisory (the test result is the real
            # verdict), so a hung verifier is bounded but must not set run._aborted.
            await self._run_stage_with_watchdog(run, stage_coro, "verify", hard=False)
        return run.last(VerifyResult)

    async def _conclude(
        self,
        run: CodingRun,
        *,
        passed: bool,
        caveat: str = "",
    ) -> CodeResultRecorded:
        """Emit the terminal CodeResultRecorded shaped for hypothesis ingestion."""
        tests = run.events_of(TestsRan)
        last_test = tests[-1] if tests else None
        verdict = run.last(VerifyResult)
        caveats: list[str] = []
        if caveat:
            caveats.append(caveat)
        if last_test is not None and last_test.timed_out:
            caveats.append(f"test command timed out after {self.test_timeout_s}s")
        if verdict is not None and verdict.unmet:
            caveats.extend(f"unmet: {u}" for u in verdict.unmet)
        measurements = {
            "passed": passed,
            "fix_rounds": last_test.round if last_test is not None else 0,
            "test_cmd": last_test.cmd if last_test is not None else "",
            "returncode": last_test.returncode if last_test is not None else None,
            "test_runs": len(tests),
            "files_touched": sorted(
                {f for c in run.events_of(ChangeProposed) for f in c.files_touched}
            ),
        }
        if run._spec_lint_warnings:
            measurements["spec_lint_warnings"] = run._spec_lint_warnings
        if run._stage_overruns:
            measurements["stage_overruns"] = list(run._stage_overruns)
        # Worker grants only (judge context excluded) so outcome correlates with them.
        if self.worker_extra_tools or self.worker_mcp_servers:
            measurements["worker_grants"] = {
                "extra_tools": list(self.worker_extra_tools),
                "mcp_servers": self.worker_mcp_servers or [],
            }
        auto_repairs = run.by_type(AutoRepairApplied)
        if auto_repairs:
            measurements["auto_repair_rounds"] = len(auto_repairs)
        result = CodeResultRecorded(
            passed=passed,
            measurements=measurements,
            caveats=caveats,
            experiment_ref=run.experiment_ref,
            verdict_ref=verdict.eid if verdict is not None else "",
        )
        await run.emit(result)
        result = run.last(CodeResultRecorded)
        run.notify("concluded", passed=passed, experiment_ref=run.experiment_ref)
        if run.export_dir is not None:
            report = verdict.rationale if verdict is not None else ""
            paths = run.export(run.export_dir, report=report)
            run.notify("exported", **paths)
        return result

    # -- worker helpers -------------------------------------------------------

    def _wrap_turn_timeout(self, agent: Any, run: CodingRun) -> Any:
        """Return a proxy whose operate() is bounded by turn_timeout_s; on timeout it notifies and returns None, driving operate_with_repair into the fix path."""
        if self.turn_timeout_s is None:
            return agent
        timeout_s = self.turn_timeout_s

        class _Proxy:
            name = getattr(agent, "name", "")
            chat_model = getattr(agent, "chat_model", None)
            capabilities = getattr(agent, "capabilities", None)

            async def operate(self_, *, instruction: str, **kw: Any) -> Any:
                try:
                    return await asyncio.wait_for(
                        agent.operate(instruction=instruction, **kw),
                        timeout=timeout_s,
                    )
                except TimeoutError:
                    run.notify("turn_timeout", stage=self_.name, timeout_s=timeout_s)
                    return None  # operate_with_repair sees arrived()=False → fix path

        return _Proxy()

    def _start_heartbeat(self, run: CodingRun, *, stage: str) -> asyncio.Task | None:
        """Start a background task emitting WorkerHeartbeat on interval and WorkerActivity on file mtime changes; None if heartbeat_interval_s is unset."""
        if self.heartbeat_interval_s is None:
            return None
        t0 = run._t0
        ws = Path(run.workspace)
        # Snapshot existing files so only NEW writes trigger WorkerActivity.
        last_mtime: dict[str, float] = {}
        try:
            for p in ws.rglob("*"):
                if p.is_file():
                    last_mtime[str(p)] = p.stat().st_mtime
        except Exception:
            logger.debug("heartbeat baseline snapshot failed", exc_info=True)

        async def _loop() -> None:
            while True:
                await sleep(self.heartbeat_interval_s)
                elapsed = round(monotonic() - t0, 1)
                run.notify("WorkerHeartbeat", elapsed_s=elapsed, stage=stage)
                try:
                    for p in ws.rglob("*"):
                        if p.is_file():
                            key = str(p)
                            mt = p.stat().st_mtime
                            prev = last_mtime.get(key)
                            if prev != mt:
                                rel = str(p.relative_to(ws)) if p.is_relative_to(ws) else key
                                run.notify("WorkerActivity", path=rel, elapsed_s=elapsed)
                                last_mtime[key] = mt
                except Exception:
                    logger.debug("heartbeat mtime poll failed", exc_info=True)

        return asyncio.ensure_future(_loop())

    async def _run_stage_with_watchdog(
        self, run: CodingRun, stage_coro: Any, stage_name: str, *, hard: bool = True
    ) -> bool:
        """Run *stage_coro* bounded by stage_timeout_s.

        On timeout, emit a WorkAborted notification and return True. When
        *hard* (the default, for implement/fix rounds) the timeout also sets
        run._aborted, which concludes the run as failed. A *soft* stage
        (hard=False, for plan/verify) is bounded but recoverable: the caller
        degrades gracefully (raw-task plan, or a missing advisory verdict)
        rather than failing the whole run.

        The limit is enforced when the stage's in-flight tool call returns. A
        tool call that runs in a worker thread finishes before the stage stops,
        so a stage can end later than its limit. The instant the limit was
        reached and the seconds past it are recorded in the WorkAborted
        notification, in the run's result measurements and in one log line.
        """
        if self.stage_timeout_s is None:
            await stage_coro
            return False
        t0 = monotonic()
        started_at = datetime.now(UTC)
        try:
            await asyncio.wait_for(stage_coro, timeout=self.stage_timeout_s)
            return False
        except TimeoutError:
            elapsed_raw = monotonic() - t0
            elapsed = round(elapsed_raw, 1)
            limit_reached_at = (started_at + timedelta(seconds=self.stage_timeout_s)).isoformat()
            overrun_s = round(max(0.0, elapsed_raw - self.stage_timeout_s), 3)
            reason = f"stage '{stage_name}' exceeded {self.stage_timeout_s}s wall-clock limit"
            run._stage_overruns.append(
                {"stage": stage_name, "limit_reached_at": limit_reached_at, "overrun_s": overrun_s}
            )
            logger.warning(
                "coding stage %r reached its %ss limit at %s and stopped %.3fs later",
                stage_name,
                self.stage_timeout_s,
                limit_reached_at,
                overrun_s,
            )
            run.notify(
                "WorkAborted",
                stage=stage_name,
                reason=reason,
                elapsed_s=elapsed,
                limit_reached_at=limit_reached_at,
                overrun_s=overrun_s,
                hard=hard,
            )
            if hard:
                run._aborted = True
            return True

    async def _partial_export(
        self, run: CodingRun, *args: Any, **kwargs: Any
    ) -> CodeResultRecorded:  # type: ignore[override]
        """Write results.json and report.md even when the run is aborted mid-stage."""
        return await self._conclude(run, passed=False, caveat="run aborted")

    # -- ground-truth helpers -------------------------------------------------

    async def _capture_ws_baseline(self, run: CodingRun) -> dict[str, str] | None:
        """Snapshot git status --porcelain as {path: xy}, or None on failure (unknown state); taken before the implement stage and again by _workspace_changed."""
        result = await run_sync(
            _subprocess_sync,
            ["git", "status", "--porcelain"],
            False,
            30.0,
            run.workspace,
            env=command_environment(
                declared_names=run._worker_command_env_names,
                command_env_allowlist=self.command_env_allowlist,
            ),
        )
        if int(result.get("returncode", -1)) != 0:
            return None
        return _parse_porcelain(result.get("stdout", ""))

    async def _workspace_changed(self, run: CodingRun) -> tuple[list[str], bool]:
        """Return (delta_paths, check_failed) comparing current git status to the pre-implement baseline; check_failed=True when either capture failed."""
        if run._ws_baseline is None:
            # Baseline capture failed before _implement — state is unknown.
            # Do not run the post-status call; return check_failed immediately.
            return [], True
        after = await self._capture_ws_baseline(run)
        if after is None:
            return [], True
        delta = [
            path
            for path, xy in after.items()
            if path not in run._ws_baseline or run._ws_baseline[path] != xy
        ]
        return sorted(delta), False

    async def _capture_diff(self, run: CodingRun) -> str:
        """Combine git diff (tracked) with --no-index diffs for untracked candidates; covers emission-failure writes and fix-round additions."""
        result = await run_sync(
            _subprocess_sync,
            ["git", "diff"],
            False,
            30.0,
            run.workspace,
            env=command_environment(
                declared_names=run._worker_command_env_names,
                command_env_allowlist=self.command_env_allowlist,
            ),
        )
        tracked = result.get("stdout", "") if int(result.get("returncode", -1)) == 0 else ""

        # Candidate set: union of the workspace delta and every file any ChangeProposed
        # claimed to touch, normalized to workspace-relative POSIX before intersecting.
        raw_candidates: set[str] = set(run._ws_delta)
        final_change = run.last(ChangeProposed)
        if final_change is not None:
            raw_candidates.update(final_change.files_touched)
        ws = Path(run.workspace)
        candidate_paths: set[str] = set()
        for p in raw_candidates:
            try:
                rel = Path(p)
                if rel.is_absolute():
                    rel = rel.relative_to(ws)
                else:
                    rel = Path(os.path.normpath(ws / rel)).relative_to(ws)
                candidate_paths.add(rel.as_posix())
            except ValueError:
                pass  # absolute path outside workspace — drop

        # Intersect with currently-untracked files: skip paths later staged/committed.
        untracked_result = await run_sync(
            _subprocess_sync,
            ["git", "ls-files", "--others", "--exclude-standard"],
            False,
            30.0,
            run.workspace,
            env=command_environment(
                declared_names=run._worker_command_env_names,
                command_env_allowlist=self.command_env_allowlist,
            ),
        )
        untracked_set: set[str] = set()
        if int(untracked_result.get("returncode", -1)) == 0:
            untracked_set = set(untracked_result.get("stdout", "").splitlines())

        untracked_candidates = sorted(candidate_paths & untracked_set)
        parts = [tracked] if tracked else []
        for rel_path in untracked_candidates:
            abs_path = str(Path(run.workspace) / rel_path)
            r = await run_sync(
                _subprocess_sync,
                ["git", "diff", "--no-index", "--", "/dev/null", abs_path],
                False,
                30.0,
                run.workspace,
                env=command_environment(
                    declared_names=run._worker_command_env_names,
                    command_env_allowlist=self.command_env_allowlist,
                ),
            )
            # --no-index exits 1 when files differ (always true here) — normal, not an error.
            content = r.get("stdout", "")
            if content:
                parts.append(content)
        return "\n".join(parts)

    def _write_output(self, run: CodingRun, output: str) -> str:
        """Write full captured test output to the export dir and return the path; the event carries only a tail."""
        if run.export_dir is None:
            return ""
        run._test_runs += 1
        path = run.export_dir / f"test_output_{run._test_runs}.txt"
        path.write_text(output, encoding="utf-8")
        return str(path)


# Patterns that suggest a test failure is purely mechanical (fmt/lint).
_RE_MECHANICAL = re.compile(
    r"(?:rustfmt|cargo fmt|black|ruff format|clang-format|gofmt|prettier|"
    r"isort|yapf|autopep8|scalafmt|ktlint)\b.*(?:would reformat|check|error|diff)",
    re.IGNORECASE,
)


def _looks_mechanical(tests: TestsRan) -> bool:
    """True when the test failure output looks like a pure fmt/lint failure (heuristic, used to skip the judge gate; test_cmd exit code stays authoritative)."""
    if tests.passed:
        return False
    tail = tests.output_tail
    if not tail:
        return False
    lines = tail.splitlines()
    # If every non-empty line matches a formatter/linter pattern, call it mechanical.
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return False
    return all(_RE_MECHANICAL.search(ln) for ln in non_empty)


def _parse_porcelain(output: str) -> dict[str, str]:
    """Parse git status --porcelain into {path: xy}; for renames, records the destination path."""
    mapping: dict[str, str] = {}
    for line in output.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        rest = line[3:]
        path = rest.split(" -> ", 1)[-1].strip()
        if path:
            mapping[path] = xy
    return mapping


def _check_units(store: StageCheckpoint) -> None:
    """Refuse a coding checkpoint whose units this engine did not write in this shape."""

    def refuse(reason: str) -> CheckpointError:
        return CheckpointError(f"checkpoint {store.path} {reason}")

    for unit in store.units():
        if unit not in (_PLAN_UNIT, _IMPLEMENT_UNIT):
            raise refuse(f"names a unit {unit!r}, which the coding engine does not write")
        state = store.state(unit)
        paths = state.get("paths") if state is not None else None
        if (
            state is None
            or not isinstance(paths, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in paths.items())
            or not (state.get("head") is None or isinstance(state.get("head"), str))
            or "head" not in state
        ):
            raise refuse(f"holds a {unit} unit without the workspace it found")
    if store.has(_PLAN_UNIT):
        events = store.events(_PLAN_UNIT)
        if len(events) != 1 or not isinstance(events[0], WorkPlanned):
            raise refuse("holds a plan unit that is not one WorkPlanned event")
    if store.has(_IMPLEMENT_UNIT):
        if not store.has(_PLAN_UNIT):
            raise refuse("holds an implement unit without the plan it implemented")
        events = store.events(_IMPLEMENT_UNIT)
        state = store.state(_IMPLEMENT_UNIT) or {}
        baseline = state.get("baseline")
        delta = state.get("delta")
        fix_rounds = state.get("fix_rounds", 0)
        if (
            not events
            or not all(isinstance(event, ChangeProposed) for event in events)
            or not (
                baseline is None
                or (
                    isinstance(baseline, dict)
                    and all(isinstance(k, str) and isinstance(v, str) for k, v in baseline.items())
                )
            )
            or not (isinstance(delta, list) and all(isinstance(p, str) for p in delta))
            or not (type(fix_rounds) is int and fix_rounds >= 0)
        ):
            raise refuse("holds an implement unit that is not a change this engine recorded")


def _porcelain_paths(listing: bytes) -> list[str]:
    """Every path in ``git status --porcelain=v1 -z`` output, both sides of a rename or copy.

    Git lists an untracked directory it does not enter, such as a nested repository, with
    a trailing slash; the slash is dropped so the path has the form the guard records.
    """
    return [path for _, path in _porcelain_entries(listing)]


def _porcelain_entries(listing: bytes) -> list[tuple[bytes, str]]:
    """Each path of :func:`_porcelain_paths` with its two-letter status.

    The original path of a rename or copy has no status of its own and comes with ``b""``,
    so it is never read as untracked.
    """
    entries = listing.split(b"\0")
    paths: list[tuple[bytes, str]] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        paths.append((status, os.fsdecode(entry[3:]).rstrip("/")))
        if b"R" in status or b"C" in status:
            # -z writes the original path as the next entry, with no status of its own.
            if i < len(entries) and entries[i]:
                paths.append((b"", os.fsdecode(entries[i])))
            i += 1
    return paths


def _path_states(top: Path, names: Iterable[str]) -> dict[str, str]:
    return {name: path_digest(top / name) for name in names}


def _repo_path(top: Path, path: str | os.PathLike[str], base: str) -> str | None:
    """*path*, relative to *base* unless absolute, as a path under the repository *top*.

    None when it lies outside the repository. The parent is resolved and the last part kept,
    so a link names itself rather than its target.
    """
    full = os.path.normpath(os.path.join(base, os.fspath(path)))
    parent, name = os.path.split(full)
    if not name:
        return None
    rel = os.path.relpath(os.path.join(os.path.realpath(parent), name), os.path.realpath(top))
    if rel == os.curdir or rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return None
    return Path(rel).as_posix()


def _is_repo_key(top: Path, name: str) -> bool:
    """Whether *name* is a path as the guard records it: relative, normalised, inside *top*.

    Checked by its text first, so a path that leaves the repository is never resolved.
    """
    pure = PurePosixPath(name)
    if not name or pure.is_absolute() or pure.as_posix() != name or ".." in pure.parts:
        return False
    return _repo_path(top, name, os.fspath(top)) == name


def _own_files(
    top: Path, store: StageCheckpoint, export_dir: Path | None, untracked: Collection[str]
) -> Any:
    """A test for the run's own files: the checkpoint, its lock, its temporary files and the
    export directory.

    A rewrite of the checkpoint goes through a temporary file beside it
    (:attr:`StageCheckpoint.temp_affixes`), which a hard kill can leave behind. Only an
    *untracked* file of that shape in the checkpoint's own directory counts, so a tracked
    workspace file with such a name is still guarded.
    """
    cwd = os.getcwd()
    checkpoint = _repo_path(top, store.path, cwd)
    names = {checkpoint, _repo_path(top, store.lock_path, cwd)}
    names.discard(None)
    prefix = _repo_path(top, export_dir, cwd) if export_dir is not None else None
    temp: tuple[str, str] | None = None
    if checkpoint is not None:
        folder = checkpoint.rpartition("/")[0]
        lead, tail = store.temp_affixes
        temp = (f"{folder}/{lead}" if folder else lead, tail)

    def own(path: str) -> bool:
        if path in names:
            return True
        if temp is not None and path in untracked:
            lead, tail = temp
            middle = path[len(lead) : len(path) - len(tail)]
            if (
                path.startswith(lead)
                and path.endswith(tail)
                and len(path) > len(lead) + len(tail)
                and "/" not in middle
            ):
                return True
        return prefix is not None and (path == prefix or path.startswith(prefix + "/"))

    return own


def _resolve_cmd(test_cmd: str | list[str]) -> tuple[str | list[str], bool]:
    """Return (cmd, shell): lists run shell=False; strings with shell-control characters run in a shell; plain strings are shlex-split."""
    if isinstance(test_cmd, (list, tuple)):
        return list(test_cmd), False
    if _SHELL_CONTROL.search(test_cmd):
        return test_cmd, True
    return shlex.split(test_cmd), False


def _tail(text: str, *, lines: int = 40, max_chars: int = 4000) -> str:
    """Last *lines* lines of *text*, bounded to *max_chars* — for event display."""
    tail = "\n".join(text.splitlines()[-lines:])
    if len(tail) > max_chars:
        tail = "…" + tail[-max_chars:]
    return tail
