# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""ADR-0070 schedules service — backs /api/schedules endpoints."""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import time
import unicodedata
from datetime import datetime
from functools import partial as _partial
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError as SAIntegrityError

from lionagi.ln import json_dumps, short_id
from lionhub.orchestration.flow.spec import normalize_flow_spec_keys as normalize_flow_spec_keys
from lionhub.orchestration.flow.spec import validate_flow_spec_fields as validate_flow_spec_fields
from lionhub.orchestration.schedule.parsing import (
    _LIST_LIMIT_DEFAULT,
    _LIST_LIMIT_MAX,
    _LIST_LIMIT_MIN,
)
from lionhub.orchestration.schedule.validation import (
    _GITHUB_FILTER_ALLOWED_EVENTS as _GITHUB_FILTER_ALLOWED_EVENTS,
)
from lionhub.orchestration.schedule.validation import (
    _GITHUB_FILTER_ALLOWED_KEYS as _GITHUB_FILTER_ALLOWED_KEYS,
)
from lionhub.orchestration.schedule.validation import (
    SCHEDULE_INTEGER_MAX,
    PassEnvField,
    _svc_validate_action_model,
    _svc_validate_identifier,
    normalize_pass_env,
)
from lionhub.orchestration.schedule.validation import (
    _svc_validate_budget_tokens as _svc_validate_budget_tokens,
)
from lionhub.orchestration.schedule.validation import (
    _svc_validate_budget_usd as _svc_validate_budget_usd,
)
from lionhub.orchestration.schedule.validation import (
    _svc_validate_command_args as _svc_validate_command_args,
)
from lionhub.orchestration.schedule.validation import (
    _svc_validate_github_filter as _svc_validate_github_filter,
)
from lionhub.orchestration.schedule.validation import (
    _svc_validate_github_repo as _svc_validate_github_repo,
)
from lionhub.orchestration.schedule.validation import (
    _validate_flow_yaml_spec as _validate_flow_yaml_spec,
)
from lionhub.serve.daemon.routes import studio_route
from lionhub.serve.daemon.services import run_view
from lionhub.state.db import StateDB, read_only_open_supported, state_db_known_absent
from lionhub.state.lifecycle import ReasonRecord, ScheduleAuditContext
from lionhub.state.reasons import ScheduleDefinitionReasons, ScheduleReasons

_log = logging.getLogger("lionagi.studio.services.schedules")


class NameConflictError(Exception):
    """Raised when a schedule name already exists."""


# Control and format characters (terminal escape sequences among them), surrogates and
# line and paragraph separators. A claim holding one is refused: it is printed back to
# operators by `li schedule status`.
_UNPRINTABLE_CLAIM_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class _ScheduleChangeClaims(BaseModel):
    """What a client says about who is enabling or disabling a schedule.

    Nothing here is authenticated: access to the route does not prove any of it, so
    a supplied origin, actor or cwd is recorded on the history row as client-reported.
    A request that names none of them records that nothing was supplied. ``origin`` is
    the entry point the client names, ``cli`` or ``mcp``; without it the origin is
    ``http``. The row's ``source`` is always ``http``, the route the change arrived
    through, since that is the only part the daemon observes. An actor or cwd that is
    blank or holds a control or format character is refused.
    """

    model_config = ConfigDict(extra="forbid")

    origin: Literal["cli", "mcp"] | None = None
    actor: str | None = Field(default=None, max_length=256)
    cwd: str | None = Field(default=None, max_length=4096)

    @field_validator("actor", "cwd", mode="before")
    @classmethod
    def _claim_must_not_be_blank(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        if any(unicodedata.category(ch) in _UNPRINTABLE_CLAIM_CATEGORIES for ch in value):
            raise ValueError("must not contain control or format characters")
        return value

    @field_validator("cwd")
    @classmethod
    def _cwd_must_be_absolute(cls, value: str | None) -> str | None:
        if value is not None and not Path(value).is_absolute():
            raise ValueError("cwd must be an absolute path")
        return value

    def audit_context(self) -> ScheduleAuditContext:
        """The provenance a change made through this request records."""
        claimed = self.origin is not None or self.actor is not None or self.cwd is not None
        return ScheduleAuditContext(
            actor=self.actor,
            submitting_cwd=self.cwd,
            origin=self.origin or "http",
            source="http",
            assurance="client_reported" if claimed else "unavailable",
            actor_status="available" if self.actor is not None else "unavailable",
            cwd_status="available" if self.cwd is not None else "unavailable",
            failure_category=(
                None if self.actor is not None and self.cwd is not None else "not_provided"
            ),
        )


class EnableScheduleRequest(_ScheduleChangeClaims):
    """Who a client says is enabling a schedule; every field is optional."""


class DisableScheduleRequest(_ScheduleChangeClaims):
    """The reason an operator gives for stopping a schedule from firing, if any, and who a
    client says is stopping it.

    The route still accepts a disable without a reason, so older clients keep working, and
    records the reason as absent. ``li schedule disable`` refuses to send one without it.
    """

    reason: str | None = Field(default=None, max_length=500)

    # Before the field's own checks, so the length limit applies to the stripped reason, as in
    # disable_schedule and the CLI.
    @field_validator("reason", mode="before")
    @classmethod
    def _reason_must_not_be_blank(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        value = value.strip()
        if not value:
            raise ValueError("reason must not be blank")
        return value


# schedules columns declared NOT NULL — a PATCH that explicitly sets one of
# these to null must be rejected (400) rather than passed through to a DB
# constraint violation (or, worse, silently dropped).
_NON_NULLABLE_SCHEDULE_FIELDS: frozenset[str] = frozenset(
    {"name", "trigger_type", "action_kind", "missed_fire_policy", "overlap_policy"}
)
_PERSISTED_ACTION_KINDS = frozenset({"agent", "flow", "fanout", "play", "flow_yaml", "command"})
_PERSISTED_ACTION_FIELDS = frozenset({"action_kind", "action_agent"})

# Updates touching these fields must validate the effective action kind.
# Model and agent may be inherited by reachable children, so their updates also
# check the parent kind's type before validating the chain.
_KIND_VALIDATION_FIELDS = frozenset(
    {
        "action_kind",
        "on_success",
        "on_fail",
        "action_prompt",
        "action_playbook",
        "action_extra_args",
        "action_flow_yaml",
        "action_command",
        "action_model",
        "action_agent",
    }
)
# An update setting either checks that the credentials a schedule lists fit its action.
_PASS_ENV_FIELDS = frozenset({"action_kind", "action_pass_env"})
# These fields affect values a reachable chain can inherit.
_CHAIN_VALIDATION_FIELDS = frozenset(
    {
        "on_success",
        "on_fail",
        "action_model",
        "action_agent",
        "action_playbook",
        "action_prompt",
        "action_extra_args",
    }
)
# These sets gate the root play checks and leave unrelated legacy edits alone.
_PLAY_PROMPT_FIELDS = frozenset({"action_kind", "action_prompt", "action_playbook"})
_PLAY_TARGET_FIELDS = _PLAY_PROMPT_FIELDS | {"action_extra_args"}


def _svc_validate_github_cursor(cursor: str | None) -> None:
    """Service-boundary check: a github_cursor must be spelled the way the poller
    writes one -- a UTC ISO-8601 instant as GitHub spells it, optionally followed
    by the pull request that instant belongs to.

    The poller compares cursors as STRINGS against the API's own timestamps, so
    the format is a correctness contract rather than a presentation choice: a
    space separator, a fractional part, or a ``+00:00`` offset all denote the
    right instant and all order wrongly against ``2026-07-20T15:21:57Z``, which
    silently makes the poller skip or replay events. The trailing number is
    fixed-width for that same reason.

    The grammar is the poller's own, imported rather than restated: this
    validator previously spelled a form the engine had stopped writing, so the
    system succeeded at persisting a cursor its API then refused to accept, and
    an operator replaying a stored value got an error on the scheduler's own
    output.

    ``None`` is allowed and clears the cursor, meaning "no bookmark". That is a
    legitimate operator action and a consequential one -- an unbookmarked
    merged-mode poll dispatches everything its scan reaches -- and widening the
    accepted spellings above does not widen it.
    """
    if cursor is None:
        return
    from lionhub.orchestration.scheduler.github import CURSOR_FORM, CURSOR_RE

    matched = CURSOR_RE.match(cursor) if isinstance(cursor, str) else None
    if matched is None:
        raise ValueError(f"github_cursor must be of the form {CURSOR_FORM} (got {cursor!r})")
    try:
        datetime.strptime(matched.group("instant"), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ValueError(f"github_cursor is not a real timestamp: {cursor!r}") from exc


def _svc_validate_action_cwd(cwd: str | None) -> None:
    """Service-boundary check: an explicit action_cwd (ADR-0070 delta 1's persisted
    execution root) must be an existing absolute directory.

    ``None`` means "no execution root configured" and is allowed. A supplied
    but empty/whitespace value is rejected rather than persisted: it is neither
    a usable directory nor a clear, and the scheduler now fails closed on any
    non-``None`` root it cannot resolve, so an empty root would only ever
    surface later as a refused run.

    The two conditions below are exactly
    ``lionhub.orchestration.scheduler.engine._is_usable_execution_root``, spelled out
    rather than called. That is deliberate and is the one intended exception to
    routing every usability decision through that predicate: this is an input
    validator whose product is the error message, and it tells a caller which
    of the two rules they broke, where the predicate can only say "no". Keep
    the two in step -- if the predicate gains a condition, this gains a
    matching branch."""
    if cwd is None:
        return
    p = Path(cwd)
    if not p.is_absolute():
        raise ValueError(f"action_cwd must be an absolute path, got {cwd!r}")
    if not p.is_dir():
        raise ValueError(f"action_cwd does not exist or is not a directory: {cwd!r}")


def _svc_validate_extra_args(extra: list | None) -> None:
    """Service-boundary check: reject action_extra_args elements that inject CLI flags."""
    if not extra:
        return
    from lionhub.orchestration.schedule.action_validation import _validate_extra_args

    _validate_extra_args(extra)


def _svc_validate_action_command(command: str | None) -> None:
    """Service-boundary check: reject an action_command that is unsafe or not
    allow-listed. ``build_argv`` re-checks the allow-list again at spawn time
    since ``LIONAGI_SCHEDULER_COMMAND_ALLOWLIST`` can change between create and fire.
    """
    if not command:
        return
    from lionhub.orchestration.schedule.action_validation import (
        _validate_action_command,
        _validate_command_allowlisted,
    )

    _validate_action_command(command)
    _validate_command_allowlisted(command)


def _svc_validate_chain_action(value: Any, field: str, parent_kind: str) -> None:
    """Service-boundary check: an ``on_success`` / ``on_fail`` chain action must
    follow the same rules as the ``li schedule`` flag of the same name -- a JSON
    object whose keys the scheduler's chain-fire merge understands, nested no
    deeper than the chain depth limit.

    ``None`` means "no chain action" and is allowed. Errors read as the command
    line reports them, so the label is the flag spelling (``--on-success``)."""
    if value is None:
        return
    from lionhub.orchestration.schedule.parsing import _MAX_CHAIN_DEPTH, _validate_chain_action_node

    err = _validate_chain_action_node(
        value,
        "--" + field.replace("_", "-"),
        field,
        chain_depth=1,
        max_chain_depth=_MAX_CHAIN_DEPTH,
        parent_kind=parent_kind,
    )
    if err:
        raise ValueError(err)


def _svc_validate_reachable_chains(schedule: dict[str, Any]) -> None:
    from lionhub.orchestration.schedule.parsing import _validate_reachable_chain_actions

    def validate_effective(child: dict[str, Any], label: str) -> str | None:
        # Normalize for value checks without altering the schedule's stored spelling.
        kind = child.get("action_kind")
        if isinstance(kind, str):
            child = {**child, "action_kind": str.__str__(kind)}
        for field in ("action_model", "action_agent", "action_playbook", "action_prompt"):
            value = child.get(field)
            if value is not None and not isinstance(value, str):
                return f"{label}: {field} must be a string"
        try:
            _svc_validate_action_model(child.get("action_model"))
            _svc_validate_identifier(child.get("action_agent"), "action_agent")
            _svc_validate_identifier(child.get("action_playbook"), "action_playbook")
            _svc_validate_prompt(child.get("action_prompt"))
            _svc_validate_play_prompt(child)
            _svc_validate_play_playbook(child)
        except ValueError as exc:
            return f"{label}: {exc}"
        return None

    if err := _validate_reachable_chain_actions(schedule, validate_effective):
        raise ValueError(err)


def _svc_validate_cron_expr(expr: str | None, *, required: bool = False) -> None:
    """Service-boundary check: reject a syntactically invalid cron expression.
    `required=True` also rejects a missing/empty one — otherwise the schedule
    commits fine but never fires (next_fire_at stays None forever)."""
    if not expr:
        if required:
            raise ValueError("cron_expr is required when trigger_type is 'cron'")
        return
    from croniter import croniter

    if not croniter.is_valid(expr):
        raise ValueError(f"Invalid cron expression: {expr!r}")


def _svc_validate_bounded_count(field: str, value: Any) -> None:
    """Reject *value* unless it is an integer from 1 to ``SCHEDULE_INTEGER_MAX``."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= SCHEDULE_INTEGER_MAX
    ):
        raise ValueError(
            f"{field} must be a positive integer no greater than {SCHEDULE_INTEGER_MAX}, "
            f"got {value!r}"
        )


def _svc_validate_max_runs(max_runs: Any) -> None:
    """Service-boundary check: reject a max_runs outside 1..SCHEDULE_INTEGER_MAX.
    None (unlimited) is always accepted."""
    if max_runs is None:
        return
    _svc_validate_bounded_count("max_runs", max_runs)


def _svc_validate_rate_limit(rate_limit: Any) -> None:
    """Service-boundary check for the optional rolling-window fire cap."""
    from lionhub.orchestration.schedule.validation import validate_rate_limit

    validate_rate_limit(rate_limit)


def _svc_validate_interval_sec(interval: Any, *, required: bool = False) -> None:
    """Service-boundary check: reject a missing or non-positive interval.
    `required=True` rejects a missing/null value — otherwise the schedule
    commits fine but never fires (next_fire_at stays None forever)."""
    if interval is None:
        if required:
            raise ValueError("interval_sec is required when trigger_type is 'interval'")
        return
    _svc_validate_bounded_count("interval_sec", interval)


def _svc_validate_poll_interval_sec(poll_interval: Any) -> None:
    """Service-boundary check: reject a poll_interval_sec outside 1..SCHEDULE_INTEGER_MAX.
    None (the default cadence) is always accepted."""
    if poll_interval is None:
        return
    _svc_validate_bounded_count("poll_interval_sec", poll_interval)


async def _svc_recompute_next_fire_guarded(effective: dict[str, Any], context: str) -> None:
    """Recompute next_fire_at after a committed write, without raising — the
    write already committed, so a recompute failure must not surface as a 500."""
    from lionhub.orchestration.scheduler.engine import scheduler

    for attempt in range(2):
        try:
            await scheduler.recompute_next_fire(effective)
            return
        except Exception:
            # A recovered first attempt is not warning-worthy noise; only the
            # final failure (stale next_fire_at until restart) warrants one.
            log = _log.warning if attempt else _log.debug
            log(
                "Failed to recompute next_fire_at for schedule %s after %s (attempt %d)",
                effective.get("id"),
                context,
                attempt + 1,
                exc_info=True,
            )


def _svc_validate_threshold_config(config: dict | None) -> None:
    """Service-boundary check: validate a metric-threshold alert config.
    None (no threshold configured) is always accepted."""
    if config is None:
        return
    from lionhub.orchestration.scheduler.threshold import validate_threshold_config

    validate_threshold_config(config)


def _svc_validate_prompt(prompt: str | None) -> None:
    """Service-boundary check: reject action_prompt == '--', the literal
    end-of-options token that argparse would silently swallow."""
    if not prompt:
        return
    from lionhub.orchestration.schedule.action_validation import _validate_prompt

    _validate_prompt(prompt)


def _svc_validate_agent_prompt(kind: Any, prompt: Any) -> None:
    """Service-boundary check: an agent launch passes action_prompt as its task, so an agent
    schedule without one would start an agent with nothing to do at every fire."""
    if kind == "agent" and not str(prompt or "").strip():
        raise ValueError("action_prompt is required and must not be empty for action_kind='agent'")


def _svc_validate_action_kind_type(kind: Any) -> None:
    if kind is not None and not isinstance(kind, str):
        raise ValueError(f"action_kind must be a string, got {type(kind).__name__}")


def _persisted_action_kind(kind: str) -> str:
    from lionhub.orchestration.schedule.parsing import _ALIAS_ACTION_KINDS

    canonical_kind = _ALIAS_ACTION_KINDS.get(kind, kind)
    if canonical_kind not in _PERSISTED_ACTION_KINDS:
        hint = " Engines are launch-only." if canonical_kind == "engine" else ""
        raise ValueError(
            f"Invalid schedule action_kind {kind!r}.{hint} Supported kinds: "
            f"{', '.join(sorted(_PERSISTED_ACTION_KINDS))}"
        )
    return canonical_kind


def _is_schedule_action_kind_constraint(exc: Exception) -> bool:
    original = exc.orig if isinstance(exc, SAIntegrityError) else exc
    if isinstance(original, sqlite3.IntegrityError):
        return str(original).startswith(
            (
                "CHECK constraint failed: action_kind IN (",
                "CHECK constraint failed: ck_schedules_action_kind",
            )
        )
    # SQLAlchemy's asyncpg adapter keeps the server error as its cause.
    server_error = original.__cause__ or original
    return getattr(server_error, "constraint_name", None) == "ck_schedules_action_kind"


def _svc_validate_play_prompt(schedule: dict[str, Any]) -> None:
    """Service-boundary check: a play launch has no '--' separator, so a prompt it sends that
    starts with '-' would re-parse as a flag of `li play`."""
    from lionhub.orchestration.schedule.action_validation import _sends_prompt
    from lionhub.orchestration.scheduler.subprocess import _ALIAS_ACTION_KINDS

    kind = schedule.get("action_kind")
    kind = _ALIAS_ACTION_KINDS.get(kind, kind)
    prompt = schedule.get("action_prompt")
    if (
        kind == "play"
        and _sends_prompt(schedule, kind)
        and isinstance(prompt, str)
        and prompt.startswith("-")
    ):
        raise ValueError("action_prompt for a play launch must not start with '-'")


def _svc_validate_play_playbook(schedule: dict[str, Any]) -> None:
    """Service-boundary check: `li play` reads list, check and status as its own subcommands,
    so a play schedule naming one of them as its playbook, or starting its extra arguments
    with one when it has no playbook, would never run a playbook."""
    from lionhub.orchestration.schedule.action_validation import _PLAY_SUBCOMMANDS
    from lionhub.orchestration.scheduler.subprocess import _ALIAS_ACTION_KINDS

    kind = schedule.get("action_kind")
    kind = _ALIAS_ACTION_KINDS.get(kind, kind)
    if kind != "play":
        return
    playbook = schedule.get("action_playbook")
    if isinstance(playbook, str) and playbook in _PLAY_SUBCOMMANDS:
        raise ValueError(
            f"action_playbook {playbook!r} names a `li play` subcommand, not a playbook"
        )
    extra = schedule.get("action_extra_args")
    if not playbook and isinstance(extra, list) and extra and str(extra[0]) in _PLAY_SUBCOMMANDS:
        raise ValueError(
            f"action_extra_args starts with {str(extra[0])!r}, which a play launch with no "
            "playbook passes to `li play` as its subcommand"
        )


# Health severity is computed from cadence + observed schedule_runs rows and,
# for threshold alerts, the completed-evaluation watermark, and for GitHub poll
# schedules the last healthy poll and separate capped/no-dispatch streak. It is never based
# on next_fire_at -- next_fire_at is a promise the scheduler made, not evidence
# that anything happened. A missed-fire/overlap/capacity skip advances the
# cursor while recording no execution, so silence hidden behind a pile of skips
# must still read as overdue, not healthy.
_HEALTH_OVERDUE_MULTIPLIER = 3
_HEALTH_OVERDUE_GRACE_FLOOR_SEC = 300  # 5 minutes
_HEALTH_GITHUB_CAP_NO_DISPATCH_THRESHOLD = 3

# Failing contract: the single latest executed run's outcome is enough to
# call a schedule failing -- N=1, deliberately. This is a demo-facing badge;
# one failed run is worth a glance, not something to smooth over by waiting
# for a streak to build. A newer execution that isn't failed/timed_out resets
# straight back to healthy, since only the latest execution is evaluated.
_HEALTH_FAILING_THRESHOLD = 1
_HEALTH_FAILING_OUTCOMES = ("failed", "timed_out")


def _schedule_cadence_seconds(row: dict[str, Any], *, reference_at: float) -> float | None:
    """Return the schedule's expected occurrence gap at ``reference_at``.

    Fixed-period triggers share the scheduler's cadence resolver. A GitHub
    poll uses the interval the scheduler actually waits, which is longer than
    the authored one while merged-PR scans are backed off after reaching their
    page limit; judging it by the authored interval would call an on-time
    poller overdue. Cron is not
    fixed-period, so derive its local expected gap from two consecutive
    occurrences after ``reference_at`` -- the newest liveness evidence the
    caller has, which is the last execution for most schedules and the last
    threshold evaluation for a detector that evaluates without firing. This
    uses the same timezone resolver as the scheduler and never trusts
    ``next_fire_at`` -- a stored cursor is a promise, not evidence of work.
    """
    from lionhub.orchestration.schedule.timing import (
        resolve_github_poll_cadence_seconds,
        resolve_schedule_cadence_seconds,
        resolve_schedule_timezone,
    )

    if row.get("trigger_type") == "github_poll":
        return resolve_github_poll_cadence_seconds(row)
    cadence = resolve_schedule_cadence_seconds(row)
    if cadence is not None or row.get("trigger_type") != "cron":
        return cadence

    expr = row.get("cron_expr")
    if not expr:
        return None
    try:
        from croniter import croniter

        start = datetime.fromtimestamp(reference_at, tz=resolve_schedule_timezone(row).tzinfo)
        occurrences = croniter(expr, start_time=start)
        first = occurrences.get_next(float)
        second = occurrences.get_next(float)
        gap = second - first
        return gap if math.isfinite(gap) and gap > 0 else None
    except Exception:
        # Creation/update validation prevents this for current rows. Preserve
        # list/detail availability for malformed legacy rows instead of making
        # a read-only health badge take the whole schedules endpoint down.
        return None


def compute_schedule_health(
    row: dict[str, Any], evidence: dict[str, Any], *, now: float
) -> dict[str, Any]:
    """Derive a read-only health verdict for one schedule.

    States: disabled (not enabled), never-fired (enabled, zero schedule_runs
    rows recorded at all AND no retained last_fired_at watermark -- the
    closest thing to a confident "never ran" this table can support),
    no-evidence (enabled, and either recorded rows exist with none of them
    execution evidence -- e.g. a skip/queue-only history -- or zero rows are
    recorded but schedules.last_fired_at shows the schedule executed before
    its schedule_runs history was pruned by retention; this table cannot
    distinguish those shapes from each other, so it reports "cannot tell"
    rather than guessing either way), overdue (enabled, cadence known, and
    no liveness evidence within grace of the expected cadence), failing (the
    single latest executed run's outcome was failed/timed_out -- see
    _HEALTH_FAILING_THRESHOLD), healthy (otherwise). For a threshold alert,
    ``last_evaluated_at`` is liveness evidence even when the metric did not
    breach and therefore no schedule_run was created. For a GitHub poll
    schedule, ``last_healthy_poll_at`` is liveness evidence the same way: a
    poll that found no new event creates no run, so a quiet repository would
    otherwise read overdue off its last fire. Neither replaces the latest
    executed outcome used for the failing verdict. Independently, three settled
    capped GitHub polls without a launch or held batch make an enabled schedule
    overdue, before the absence-of-evidence or latest-outcome verdicts. This
    progress counter does not change the HTTP/authentication gauges.

    ``schedules.last_fired_at`` is a retained per-schedule column written by
    the normal occurrence paths -- it survives schedule_runs retention
    pruning even after every run row for a schedule is gone. never-fired is
    the strongest claim this table can make ("nothing ever happened"), so it
    must require BOTH signals to agree that nothing was recorded: zero rows
    (last_recorded_run_at is None) AND no surviving watermark (last_fired_at
    is None). Either one being non-null means the schedule executed at some
    point and the honest verdict is "cannot tell" (no-evidence), not
    "never-fired".
    """
    last_executed_at = evidence.get("last_executed_run_at")
    last_executed_status = evidence.get("last_executed_status")
    last_recorded_at = evidence.get("last_recorded_run_at")
    last_fired_at = row.get("last_fired_at")
    last_evaluated_at = row.get("last_evaluated_at") if row.get("threshold_config") else None
    last_healthy_poll_at = (
        row.get("last_healthy_poll_at") if row.get("trigger_type") == "github_poll" else None
    )
    liveness = [
        timestamp
        for timestamp in (last_executed_at, last_evaluated_at, last_healthy_poll_at)
        if timestamp is not None
    ]

    cap_stalled = (
        row.get("enabled")
        and row.get("trigger_type") == "github_poll"
        and (row.get("poller_consecutive_cap_no_dispatch") or 0)
        >= _HEALTH_GITHUB_CAP_NO_DISPATCH_THRESHOLD
    )
    if not row.get("enabled"):
        state = "disabled"
    elif cap_stalled:
        state = "overdue"
    elif not liveness:
        state = (
            "never-fired" if last_recorded_at is None and last_fired_at is None else "no-evidence"
        )
    else:
        liveness_at = max(liveness)
        cadence_seconds = _schedule_cadence_seconds(row, reference_at=liveness_at)
        overdue = (
            cadence_seconds is not None
            and cadence_seconds > 0
            and (
                now - liveness_at
                > max(
                    cadence_seconds * _HEALTH_OVERDUE_MULTIPLIER,
                    cadence_seconds + _HEALTH_OVERDUE_GRACE_FLOOR_SEC,
                )
            )
        )
        if overdue:
            state = "overdue"
        elif last_executed_status in _HEALTH_FAILING_OUTCOMES:
            state = "failing"
        else:
            state = "healthy"

    result = {
        "health_state": state,
        "health_last_outcome": last_executed_status,
        "health_last_outcome_at": last_executed_at,
        "health_since": row.get("created_at"),
    }
    if cap_stalled and (row.get("github_filter") or {}).get("event") == "pr_merged":
        limit = row.get("poller_last_capped_page_limit")
        result["health_cause"] = "page_limit_reached"
        result["health_recovery"] = (
            "The page limit is 100; bounded recovery is insufficient. Reconcile the backlog manually."
            if limit == 100
            else f"The page limit was {limit}; raise it and retry."
            if type(limit) is int and 5 <= limit < 100
            else "The last capped page limit is unknown; review the limit and retry."
        )
    if row.get("enabled") and row.get("trigger_type") == "github_poll":
        from lionhub.orchestration.schedule.timing import (
            resolve_github_poll_cadence_seconds,
            resolve_schedule_cadence_seconds,
        )

        authored = resolve_schedule_cadence_seconds(row)
        effective = resolve_github_poll_cadence_seconds(row)
        if isinstance(authored, (int, float)) and effective is not None and effective > authored:
            result["health_effective_poll_interval_sec"] = effective
    return result


async def list_schedules(
    *,
    enabled: bool | None = None,
    trigger_type: str | None = None,
    project: str | None = None,
    include_recent_runs: bool = False,
    limit: int = 100,
) -> list[dict[str, Any]]:
    if state_db_known_absent():
        return []
    async with StateDB(readonly=read_only_open_supported()) as db:
        rows = await db.list_schedules(
            enabled=enabled, trigger_type=trigger_type, project=project, limit=limit
        )
        await _enrich_schedules(db, rows, include_recent_runs)
    return rows


async def _enrich_schedules(
    db: StateDB, rows: list[dict[str, Any]], include_recent_runs: bool
) -> None:
    if not rows:
        return
    ids = [row["id"] for row in rows]
    used_by_id = await db.count_schedule_runs_batch(ids, chain_depth=0)
    streaks_by_id = await db.schedule_run_streaks(ids)
    health_evidence_by_id = await db.schedule_health_evidence(ids)
    recent_by_id = await _recent_run_summaries(db, ids) if include_recent_runs else None
    now = time.time()
    for row in rows:
        if recent_by_id is not None:
            row["recent_runs_summary"] = recent_by_id[row["id"]]
        if row.get("max_runs"):
            row["remaining_runs"] = max(row["max_runs"] - used_by_id[row["id"]], 0)
        if row.get("budget_usd") or row.get("budget_tokens"):
            await _attach_spend(db, row)
        streak, last_status = streaks_by_id[row["id"]]
        row["consecutive_failures"] = streak
        row["last_status"] = last_status
        row.update(compute_schedule_health(row, health_evidence_by_id[row["id"]], now=now))


# The schedule_runs columns the run-summary surfaces serve. The table also carries
# operational columns no client reads: action arguments, resume packets, lease holders,
# capability and library references. The API answers without a token when
# LIONAGI_STUDIO_AUTH_TOKEN is unset, so rows are projected onto this list rather than
# passed through, which also means a column added to the table later stays private until
# someone names it here.
#
# trigger_context and error_detail are content-bearing and are not on it. trigger_context
# carries whole external event payloads; error_detail carries subprocess stderr and
# exception text. This surface derives only whether a run is its schedule's timer fire and
# the intended time of a skipped missed fire from the trigger payload, and classifies failure text.
_RUN_SUMMARY_FIELDS = (
    "id",
    "schedule_id",
    "invocation_id",
    "action_kind",
    "status",
    "exit_code",
    "chain_depth",
    "fired_at",
    "ended_at",
)

# Ordered, so the first match wins. Keys are translated by the client; no text from the
# error itself reaches this surface, including when nothing matches.
_ERROR_CLASS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"failed to spawn", re.I), "spawnFailed"),
    (
        re.compile(r"econnrefused|connection refused|connectionerror|network is unreachable", re.I),
        "network",
    ),
    (re.compile(r"timed out|timeouterror", re.I), "timeout"),
    (re.compile(r"permissionerror|permission denied", re.I), "permission"),
    (re.compile(r"modulenotfounderror|importerror", re.I), "missingDependency"),
    (re.compile(r"filenotfounderror|no such file or directory", re.I), "notFound"),
)

_UNCLASSIFIED_ERROR = "unclassified"


def _error_class(detail: str | None) -> str | None:
    """Classify a run's error text into a translatable key, or None when there is none."""
    if not detail or not detail.strip():
        return None
    for pattern, key in _ERROR_CLASS_PATTERNS:
        if pattern.search(detail):
            return key
    return _UNCLASSIFIED_ERROR


def _error_class_for(row: dict[str, Any]) -> str | None:
    """The classification a surface serves for one run.

    Caller-reported outcome text wins: it is the layer the row's own `outcome`
    reports, and classifying a layer that lost produces a class contradicting the
    summary printed beside it. A generated summary makes no competing claim -- it is
    a status word this module wrote -- so a row whose winning layer reported nothing
    falls through to the occurrence's own error text, which is empty exactly when
    there was no error. Suppressing the class there instead would leave a genuinely
    failed run with no classification and no path to its detail.

    A run whose outcome is its own skip did not fail, so it has no class whatever
    text explains the skip: the recorded reason is caller-reported outcome text, and
    classifying it would serve a failure class (``unclassified`` for every fixed
    scheduler explanation) on a run that never started. A skipped run whose outcome
    a linked session or invocation reports keeps that layer's class.
    """
    outcome = row.get("outcome")
    if (
        isinstance(outcome, dict)
        and outcome.get("source") == "occurrence"
        and outcome.get("code") == "skipped"
    ):
        return None
    reported = _reported_summary_class(outcome)
    if reported is not None:
        return reported
    return _error_class(row.get("error_detail"))


def _run_trigger_facts(row: dict[str, Any]) -> dict[str, Any]:
    """Project two typed trigger facts, keeping all other event payload private."""
    context = row.get("trigger_context")
    if isinstance(context, str):
        try:
            context = json.loads(context)
        except (ValueError, RecursionError) as exc:
            # ValueError: malformed JSON, or an integer past the digit limit. The C scanner's depth
            # guard names what it was decoding; a bare RecursionError is raised again. On 3.10 and
            # 3.11 it counts the caller's depth too; near the limit shallow text fails either way.
            if isinstance(exc, RecursionError) and "while decoding a JSON" not in str(exc):
                raise
            context = None
    if not isinstance(context, dict):
        context = {}
    scheduled = (
        context.get("scheduled") is True
        and not row.get("chain_depth")
        and not row.get("chain_parent_id")
    )
    missed_fire_at = None
    value = context.get("missed_fire_at")
    if (
        row.get("reason_code") == ScheduleReasons.SKIPPED_MISSED_FIRE
        and isinstance(value, int | float)
        and not isinstance(value, bool)
        # An integer past 2**53 is null, even one a float holds exactly; a stored decimal
        # is already read as the nearest float.
        and (isinstance(value, float) or abs(value) <= 2**53)
        and math.isfinite(value)
    ):
        missed_fire_at = float(value)
    return {"scheduled": scheduled, "missed_fire_at": missed_fire_at}


def _run_summary(row: dict[str, Any]) -> dict[str, Any]:
    summary = {name: row[name] for name in _RUN_SUMMARY_FIELDS if name in row}
    summary.update(_run_trigger_facts(row))
    summary["error_class"] = _error_class_for(row)
    return summary


_RECENT_RUN_LIMIT = 25

# The batch ships an occurrence's trigger context when its stored text matches one of the two
# keys _run_trigger_facts reads, and NULL otherwise, which projects the same two defaults. LIKE
# reads `_` as any character and SQLite ignores ASCII case, so a few other texts ship too and
# project as before; a repository event's payload ships when it names a key or a value such as
# a label. The match parses nothing; a context that ships is decoded by _run_trigger_facts,
# which under the pure-Python scanner fails on nesting past its depth. The scheduler writes
# contexts with json.dumps, so both keys appear literally; a JSON-escaped key is not matched.
_RECENT_RUN_CONTEXT = (
    " CASE WHEN CAST(occurrence.trigger_context AS TEXT) LIKE '%\"scheduled\"%'"
    " OR CAST(occurrence.trigger_context AS TEXT) LIKE '%\"missed_fire_at\"%'"
    " THEN occurrence.trigger_context END AS trigger_context"
)


def _recent_run_keys_sql(dialect: str) -> str:
    """The per-definition key read, in the dialect's own collection vocabulary.

    Both forms select up to ``_RECENT_RUN_LIMIT + 1`` keys per requested
    definition, newest first by ``fired_at DESC, id DESC``, and leave the row
    past the limit without an occurrence payload. The extra key detects longer
    history without reading its error payload or counting every run. Both read
    the trigger context through ``_RECENT_RUN_CONTEXT``.

    SQLite aggregates each definition's keys with ``json_group_array`` and
    expands them with ``json_each``; ``recent.key`` is the 0-based position, so
    the payload bound is the read's third bound parameter (``recent.key < ?``).

    PostgreSQL has neither function for this shape -- ``json_each`` reads a
    JSON *object*, not the text array bound here -- so the same structure is
    built from ``jsonb_agg`` over an ordered, ``LIMIT``-ed subquery and
    ``jsonb_array_elements_text(...) WITH ORDINALITY``; ``recent.ord`` is the
    1-based position, so the payload bound is the read's third bound parameter
    (``recent.ord <= ?``).
    """
    if dialect == "sqlite":
        return (
            "SELECT recent.value AS id, definition.value AS schedule_id,"  # noqa: S608
            " occurrence.invocation_id, occurrence.action_kind, occurrence.status,"
            " occurrence.exit_code, occurrence.chain_depth, occurrence.fired_at,"
            " occurrence.ended_at, occurrence.error_detail,"
            f"{_RECENT_RUN_CONTEXT}"
            " FROM json_each(?) AS definition"
            " JOIN json_each((SELECT json_group_array(id) FROM ("
            " SELECT id FROM schedule_runs WHERE schedule_id = definition.value"
            " ORDER BY fired_at DESC, id DESC LIMIT ?))) AS recent"
            " LEFT JOIN schedule_runs AS occurrence"
            " ON occurrence.id = recent.value AND recent.key < ?"
            " ORDER BY definition.value, recent.key"
        )
    return (
        "SELECT recent.id AS id, definition.value AS schedule_id,"  # noqa: S608
        " occurrence.invocation_id, occurrence.action_kind, occurrence.status,"
        " occurrence.exit_code, occurrence.chain_depth, occurrence.fired_at,"
        " occurrence.ended_at, occurrence.error_detail,"
        f"{_RECENT_RUN_CONTEXT}"
        " FROM jsonb_array_elements_text(CAST(? AS jsonb)) AS definition(value)"
        " JOIN LATERAL ("
        " SELECT jsonb_agg(ordered.id ORDER BY ordered.fired_at DESC, ordered.id DESC) AS ids"
        " FROM ( SELECT id, fired_at FROM schedule_runs WHERE schedule_id = definition.value"
        " ORDER BY fired_at DESC, id DESC LIMIT ?) AS ordered"
        " ) AS limited ON TRUE"
        " JOIN LATERAL jsonb_array_elements_text(limited.ids) WITH ORDINALITY"
        " AS recent(id, ord) ON TRUE"
        " LEFT JOIN schedule_runs AS occurrence"
        " ON occurrence.id = recent.id AND recent.ord <= ?"
        " ORDER BY definition.value, recent.ord"
    )


def _id_set_predicate(dialect: str) -> str:
    """``IN (<id set>)`` over one bound JSON array of ids, per dialect."""
    if dialect == "sqlite":
        return "IN (SELECT value FROM json_each(?))"
    return "IN (SELECT value FROM jsonb_array_elements_text(CAST(? AS jsonb)))"


def _unavailable_run_summary() -> dict[str, Any]:
    return {
        "version": 1,
        "status": "unavailable",
        "limit": _RECENT_RUN_LIMIT,
        "has_next": None,
        "runs": [],
    }


# (occurrences grouped by definition, invocation evidence, session evidence)
_RunBatch = tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
]


async def _read_run_batch(db: StateDB, schedule_ids: list[str]) -> _RunBatch:
    """Read a set of definitions' occurrence rows and the evidence they project with.

    Bounded set reads, none per run: the key read, any skipped-run reasons, then
    invocation and session evidence for the displayed rows only. A read failure raises
    to the caller, which uses it to decide what to attribute the failure to.
    """
    rows = await db.fetch_all(
        _recent_run_keys_sql(db.dialect),
        (json_dumps(schedule_ids), _RECENT_RUN_LIMIT + 1, _RECENT_RUN_LIMIT),
    )
    rows = await run_view._with_skip_reasons(db, rows)
    grouped: dict[str, list[dict[str, Any]]] = {sid: [] for sid in schedule_ids}
    for row in rows:
        grouped[row["schedule_id"]].append(row)
    invocation_ids = list(
        {
            row["invocation_id"]
            for runs in grouped.values()
            for row in runs[:_RECENT_RUN_LIMIT]
            if row["invocation_id"]
        }
    )
    if not invocation_ids:
        return grouped, {}, {}
    ids = (json_dumps(invocation_ids),)
    id_set = _id_set_predicate(db.dialect)
    # The interpolated text is a placeholder clause for the store's dialect,
    # never a value; the ids themselves are bound.
    invocation_query = (
        "SELECT id, status, status_reason_code, status_reason_summary FROM invocations"  # noqa: S608
        f" WHERE id {id_set}"
    )
    invocations = {row["id"]: row for row in await db.fetch_all(invocation_query, ids)}
    session_query = (
        "SELECT id, invocation_id, status, status_reason_code, status_reason_summary,"  # noqa: S608
        " created_at, artifacts_path FROM sessions"
        f" WHERE invocation_id {id_set}"
    )
    sessions: dict[str, list[dict[str, Any]]] = {}
    for row in await db.fetch_all(session_query, ids):
        sessions.setdefault(row["invocation_id"], []).append(row)
    return grouped, invocations, sessions


async def _recent_run_summaries(db: StateDB, schedule_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Select 26 recent keys per definition and load payloads for the displayed 25.

    Each correlated key query uses the schedule/time index and its own LIMIT;
    tied timestamps may require sorting more keys by id. The extra key detects
    longer history without reading its error payload or counting all runs. Linked
    session evidence must include every child: the shared reducer only grades a
    session outcome when all children are terminal. No per-run reads are performed.

    The definitions are read in one batch. If that shared read fails, a single
    liveness read decides whether the store is reachable: when it fails too, the
    failure is store-wide and every slice is left unavailable without a read
    each, so an outage costs two reads rather than one per listed definition.
    When the store answers, that read proves only that some connection answers;
    the retry is what attributes the failure, so each definition is read on its
    own and a definition whose own rows fail is unavailable without hiding the
    rest of the page's summaries. A statement that fails for every definition
    while the store answers costs one retry read per definition, and its failing
    ids are named on one line rather than a traceback each. Either way a failed
    read leaves a slice unavailable, never silently empty.
    """
    result = {sid: _unavailable_run_summary() for sid in schedule_ids}
    if not schedule_ids:
        return result
    try:
        grouped, invocations, sessions = await _read_run_batch(db, schedule_ids)
    except Exception:
        _log.exception("Recent schedule run summary query failed")
        grouped, invocations, sessions = {}, {}, {}
        try:
            # A read that does not touch the failing statement: if the store
            # cannot answer even this, the batch failure is the store's, and
            # every definition is unavailable without a read of its own.
            await db.fetch_one("SELECT 1")
        except Exception:
            _log.exception("Recent schedule run summary store is unavailable")
        else:
            failures: list[str] = []
            for sid in schedule_ids:
                try:
                    one_grouped, one_invocations, one_sessions = await _read_run_batch(db, [sid])
                except Exception:
                    failures.append(sid)
                    continue
                grouped.update(one_grouped)
                invocations.update(one_invocations)
                sessions.update(one_sessions)
            # The batch failure above already carries the cause once. A
            # statement-level failure fails every retry, so a traceback per
            # definition would be one per poll; the failing ids are named on a
            # single line instead, and the ids are the attribution.
            if failures:
                _log.error("Recent run summary unavailable for schedules %s", ", ".join(failures))

    for sid, runs in grouped.items():
        try:
            summaries = []
            for run in runs[:_RECENT_RUN_LIMIT]:
                iid = run["invocation_id"]
                view = run_view.build_run_view(run, invocations.get(iid), sessions.get(iid, []))
                summaries.append(_run_summary({**run, **view}))
            # Isolate a malformed projection before the transport serializes the
            # whole page. One bad definition must not hide the other definitions.
            json.dumps(summaries, allow_nan=False)
            result[sid] = {
                "version": 1,
                "status": "available",
                "limit": _RECENT_RUN_LIMIT,
                "has_next": len(runs) > _RECENT_RUN_LIMIT,
                "runs": summaries,
            }
        except Exception:
            _log.exception("Recent run summary unavailable for schedule %s", sid)
    return result


# A run view adds the reconciled outcome and the joined session facts on top of the
# occurrence row. These are the additions any list surface serves; the rest of the join
# (leases, capabilities, library references, resume packets) stays private.
#
# `artifacts` and `session_ids` carry host paths and raw session ids, and they are here
# because `li schedule runs` and `li schedule status` print them (studio/cli.py). They
# reach the wire on these routes either way -- before this list existed the routes
# returned the joined row verbatim -- so naming them is what turns a pass-through into
# a decision, and what makes withholding them later a one-line change in one place.
_RUN_VIEW_FIELDS = _RUN_SUMMARY_FIELDS + (
    "duration_ms",
    "artifacts",
    "session_ids",
    "reason_code",
    "reason_summary",
)

# Only these fixed scheduler explanations are safe on list surfaces. A reason
# code or source label alone does not make an arbitrary recorded summary safe.
# The stored text must match too; this list never supplies a missing summary.
_PUBLIC_SKIP_REASONS = frozenset(
    {
        (
            "schedule.deferred.capacity",
            "Schedule fire deferred: global concurrent-fire cap reached; will retry next tick.",
        ),
        (
            "schedule.skipped.overlap",
            "Schedule fire skipped because overlap_policy=skip and a prior run is still active.",
        ),
        (
            "schedule.skipped.missed_fire",
            "Schedule fire skipped because the scheduled time passed while the server was down "
            "or the tick was delayed (missed_fire_policy=skip).",
        ),
        (
            "schedule.budget.exhausted",
            "Schedule fire refused and the schedule disabled because its "
            "configured spend budget is exhausted.",
        ),
    }
)


def _reported_summary_class(outcome: Any) -> str | None:
    """The classification of an outcome summary that is caller-reported text, else None.

    Keyed on the builder's own declaration, not on which branch produced the outcome:
    the two branches that outrank the occurrence one carry `status_reason_summary`
    verbatim, so a source test covers the lowest-precedence case and misses the two
    that win.

    An outcome that declares nothing is classified. A missing declaration and a
    False one would otherwise be the same value, and they mean opposite things
    here: only False says the text was generated and is safe to serve. Defaulting
    the other way would let a builder added later ship caller text by forgetting a
    key, which is the failure this classification exists to prevent.
    """
    if not isinstance(outcome, dict):
        return None
    summary = outcome.get("summary")
    if not isinstance(summary, str) or outcome.get("summary_reported", True) is False:
        return None
    return _error_class(summary)


def _run_credentials(row: dict[str, Any]) -> dict[str, Any]:
    """What a run's evidence says of the credentials its command received and does not list.

    The other evidence stays private. A run that has nothing to say serves neither key.
    """
    refs = row.get("status_evidence_refs")
    facts: dict[str, Any] = {}
    for ref in refs if isinstance(refs, list) else ():
        kind = ref.get("kind") if isinstance(ref, dict) else None
        if kind == "unlisted_credentials":
            facts["unlisted_credentials"] = ref.get("names") or []
        elif kind == "credentials_unchecked":
            facts["credentials_unchecked"] = ref.get("reason") or "unknown"
    return facts


def _run_view(row: dict[str, Any]) -> dict[str, Any]:
    view = {name: row[name] for name in _RUN_VIEW_FIELDS if name in row}
    view.update(_run_trigger_facts(row))
    view.update(_run_credentials(row))
    reason_summary = row.get("reason_summary")
    public_skip_reason = (
        row.get("status") == "skipped"
        and (row.get("reason_code"), reason_summary) in _PUBLIC_SKIP_REASONS
    )
    if reason_summary and not public_skip_reason:
        view["reason_summary"] = _error_class(reason_summary)
    view["error_class"] = _error_class_for(row)
    if "outcome" in row:
        outcome = row["outcome"]
        classified = _reported_summary_class(outcome)
        if (
            public_skip_reason
            and outcome.get("source") == "occurrence"
            and outcome.get("summary") == reason_summary
        ):
            classified = None
        view["outcome"] = outcome if classified is None else {**outcome, "summary": classified}
    return view


# The single-run route is the documented reader of the raw failure text -- the list
# surfaces serve a classification instead -- which is why error_detail is here and off
# _RUN_SUMMARY_FIELDS. trigger_context stays private here as on the list surfaces, since it
# carries whole external event payloads; only the two facts derived from it are served:
# whether a run is its schedule's timer fire, and the intended time of a skipped missed fire.
_RUN_RECORD_FIELDS = _RUN_VIEW_FIELDS + ("error_detail",)


def _run_record(row: dict[str, Any]) -> dict[str, Any]:
    """One run as the single-run route serves it.

    Built directly rather than on top of _run_view, because that one sanitises a
    reported outcome summary and this surface must not. error_detail is the raw text
    only when the occurrence is the layer that won; when a session or invocation
    reported the failure instead, the summary IS the text, and replacing it with a
    class would leave this route -- the one place raw text is reachable -- with no text
    at all for exactly those runs.

    chain_children is a list surface nested inside a record, so it takes the run-list
    projection; absent rather than empty on a run that is itself a child.
    """
    record = {name: row[name] for name in _RUN_RECORD_FIELDS if name in row}
    record.update(_run_trigger_facts(row))
    record.update(_run_credentials(row))
    record["error_class"] = _error_class_for(row)
    if "outcome" in row:
        record["outcome"] = row["outcome"]
    if "chain_children" in row:
        record["chain_children"] = [_run_summary(child) for child in row["chain_children"]]
    return record


# The schedule columns the list surfaces serve. The table carries roughly twice this
# many: authored specs, flow YAML, shell commands and their arguments, notification
# targets, poll cursors, ownership keys and lease bookkeeping. None of those has a
# reader in the app, and the API answers without a token when LIONAGI_STUDIO_AUTH_TOKEN
# is unset, so records are projected onto this list rather than passed through -- which
# also means a column added to the table later stays private until someone names it here.
# That default is why the two github_poll self-health gauges are named below: they are
# the poller's own liveness evidence, not its bookkeeping, and a caller that cannot read
# them has no way to tell a poller still reading a quiet repo from one that stopped.
# github_cursor stays unserved -- it is where the poll got to, which answers a different
# question and is the bookkeeping this projection deliberately withholds.
_SCHEDULE_SUMMARY_FIELDS = (
    "id",
    "name",
    "description",
    "enabled",
    "trigger_type",
    "cron_expr",
    "interval_sec",
    "github_repo",
    "github_filter",
    "poll_interval_sec",
    "last_healthy_poll_at",
    "poller_consecutive_401",
    "action_kind",
    "action_model",
    "action_agent",
    "action_playbook",
    "action_project",
    "last_fired_at",
    "last_evaluated_at",
    "next_fire_at",
    "missed_fire_policy",
    "overlap_policy",
    "project",
    # The project and member name a declared or quick-created row was resolved from,
    # which its joined name cannot always give back. NULL on legacy and HTTP rows.
    "declared_project",
    "declared_name",
    # Not read by any web view, so the allow-list is not derivable from the client's
    # declared shape alone: `li schedule list` renders the remaining-runs counter, and
    # `li schedule get` is the only surface an operator can read spend from. These are
    # counters and totals, not the authored payload the record fields below hold.
    "max_runs",
    "remaining_runs",
    "budget_usd",
    "budget_tokens",
    "spend_usd",
    "spend_tokens",
    "unreported_sessions",
    "spend_is_partial",
    "consecutive_failures",
    "last_status",
    "health_state",
    "health_cause",
    "health_recovery",
    "health_effective_poll_interval_sec",
    "health_last_outcome",
    "health_last_outcome_at",
    "health_since",
    "recent_runs_summary",
    "created_at",
    "updated_at",
)


# Served by the record view and by no list surface. The prompt text and the two policy
# objects are read back only to prefill the edit form, which loads one schedule.
# `action_cwd` is an absolute path on the daemon's host, and `li schedule create
# --machine` reads it back from this route to report the execution root that was
# actually persisted, which it resolves from its own environment when the caller
# named neither a cwd nor a project.
_SCHEDULE_RECORD_FIELDS = ("action_prompt", "on_success", "on_fail", "action_cwd", "lifecycle")


def _schedule_summary(row: dict[str, Any], *, record: bool = False) -> dict[str, Any]:
    names = _SCHEDULE_SUMMARY_FIELDS + (_SCHEDULE_RECORD_FIELDS if record else ())
    return {name: row[name] for name in names if name in row}


async def _attach_spend(db: StateDB, row: dict[str, Any]) -> None:
    """Attach the spend rollup to *row* in place, for schedules with a configured budget.

    ``spend_is_partial`` (derived from ``unreported_sessions``) is what a caller/UI
    should branch on to render "unknown/partial" instead of trusting ``spend_usd``
    as a complete total -- see sum_schedule_spend's docstring for why an unreported
    session's cost is not the same as a $0 one.
    """
    spend = await db.sum_schedule_spend(row["id"])
    row["spend_usd"] = spend["cost_usd"]
    row["spend_tokens"] = spend["tokens"]
    row["unreported_sessions"] = spend["unreported_sessions"]
    row["spend_is_partial"] = spend["unreported_sessions"] > 0


async def get_schedule(schedule_id: str) -> dict[str, Any] | None:
    if state_db_known_absent():
        return None
    async with StateDB(readonly=read_only_open_supported()) as db:
        row = await db.get_schedule(schedule_id)
        if not row:
            return None
        history = await db.get_schedule_history(schedule_id, limit=1)
        row["lifecycle"] = {
            "available": history["available"],
            "latest": history["events"][0] if history["events"] else None,
        }
        runs = await db.list_schedule_runs(schedule_id, limit=10)
        # Reconciled here, not in the route: the nested slice is served beside the
        # top-level run lists and would otherwise classify the occurrence row while
        # they classify the session or invocation that outranks it.
        runs = [{**run, **await run_view.build_run_view_for(db, run)} for run in runs]
        if row.get("max_runs"):
            used = await db.count_schedule_runs(schedule_id, chain_depth=0)
            row["remaining_runs"] = max(row["max_runs"] - used, 0)
        if row.get("budget_usd") or row.get("budget_tokens"):
            await _attach_spend(db, row)
        streak, last_status = await db.schedule_run_streak(schedule_id)
        row["consecutive_failures"] = streak
        row["last_status"] = last_status
        evidence = (await db.schedule_health_evidence([schedule_id]))[schedule_id]
        row.update(compute_schedule_health(row, evidence, now=time.time()))
    row["recent_runs"] = runs
    return row


async def get_schedule_by_name(name: str) -> dict[str, Any] | None:
    if state_db_known_absent():
        return None
    async with StateDB(readonly=read_only_open_supported()) as db:
        return await db.get_schedule_by_name(name)


async def create_schedule(data: dict[str, Any]) -> dict[str, Any]:
    _svc_validate_action_kind_type(data.get("action_kind"))
    if not data.get("name"):
        raise ValueError("Schedule name is required")
    if not data.get("trigger_type"):
        raise ValueError("trigger_type is required")
    if not data.get("action_kind"):
        raise ValueError("action_kind is required")
    data = {**data, "action_kind": _persisted_action_kind(data["action_kind"])}

    _svc_validate_action_model(data.get("action_model"))
    _svc_validate_prompt(data.get("action_prompt"))
    _svc_validate_play_prompt(data)
    _svc_validate_play_playbook(data)
    _svc_validate_identifier(data.get("action_agent"), "action_agent")
    _svc_validate_identifier(data.get("action_project"), "action_project")
    _svc_validate_identifier(data.get("action_playbook"), "action_playbook")
    _svc_validate_action_cwd(data.get("action_cwd"))
    _svc_validate_extra_args(data.get("action_extra_args"))
    _svc_validate_action_command(data.get("action_command"))
    _svc_validate_command_args(data.get("action_command_args"))
    data["action_pass_env"] = normalize_pass_env(
        data.get("action_pass_env"), "action_pass_env", action_kind=data["action_kind"]
    )
    _svc_validate_chain_action(data.get("on_success"), "on_success", data["action_kind"])
    _svc_validate_chain_action(data.get("on_fail"), "on_fail", data["action_kind"])
    _svc_validate_reachable_chains(data)
    _svc_validate_github_repo(data.get("github_repo"))
    _svc_validate_github_filter(data.get("github_filter"))
    _svc_validate_max_runs(data.get("max_runs"))
    _svc_validate_budget_usd(data.get("budget_usd"))
    _svc_validate_budget_tokens(data.get("budget_tokens"))
    _svc_validate_rate_limit(data.get("rate_limit"))
    _svc_validate_threshold_config(data.get("threshold_config"))
    if data.get("trigger_type") == "cron":
        _svc_validate_cron_expr(data.get("cron_expr"), required=True)
    _svc_validate_interval_sec(
        data.get("interval_sec"), required=data.get("trigger_type") == "interval"
    )
    if data.get("trigger_type") == "github_poll" and not data.get("github_repo"):
        raise ValueError("github_repo is required when trigger_type is 'github_poll'")
    _svc_validate_poll_interval_sec(data.get("poll_interval_sec"))

    if data.get("action_kind") == "flow_yaml":
        yaml_text = data.get("action_flow_yaml") or ""
        if not yaml_text.strip():
            raise ValueError(
                "action_flow_yaml is required and must not be empty for action_kind='flow_yaml'"
            )
        spec_err = _validate_flow_yaml_spec(yaml_text)
        if spec_err:
            raise ValueError(f"Invalid flow_yaml spec: {spec_err}")

    if data.get("action_kind") == "command" and not (data.get("action_command") or "").strip():
        raise ValueError(
            "action_command is required and must not be empty for action_kind='command'"
        )
    _svc_validate_agent_prompt(data["action_kind"], data.get("action_prompt"))

    # ADR-0070 delta 1: snapshot a stable execution root once at creation time
    # (not re-resolved at every fire) so later project-registry or daemon-cwd
    # changes can't move this schedule's spawn cwd out from under it.
    action_cwd = data.get("action_cwd")
    if not action_cwd and data.get("action_project"):
        from lionhub.orchestration.project_store import get_project
        from lionhub.orchestration.schedule.execution_root import _is_usable_execution_root
        from lionhub.orchestration.state_store import StoreNotAddressableError

        # This lookup is a best-effort cwd snapshot on an otherwise
        # StateDB-only write (server-reachable). The projects catalog is
        # SQLite-only, so a server-backed store makes it unreadable here --
        # same as the project simply not being found, not a reason to refuse
        # a schedule create that does not itself need SQLite.
        try:
            project = await get_project(data["action_project"])
        except StoreNotAddressableError:
            project = None
        project_path = project.get("path") if project else None
        # The same rule the resolver applies, so a root is never persisted here
        # that the resolver would refuse to honor later. Registered project
        # paths are not validated when the project is registered, so a relative
        # one reaches this point; persisting it would snapshot "wherever the
        # daemon started" as this schedule's execution root.
        if _is_usable_execution_root(project_path):
            action_cwd = project_path

    schedule_id = short_id(12)
    now = time.time()
    schedule = {
        "id": schedule_id,
        "created_at": now,
        "updated_at": now,
        **data,
        "action_cwd": action_cwd,
    }
    async with StateDB() as db:
        try:
            await db.create_schedule(schedule)
        except (sqlite3.IntegrityError, SAIntegrityError) as exc:
            if _is_schedule_action_kind_constraint(exc):
                raise ValueError(
                    f"Invalid schedule action_kind {schedule['action_kind']!r}"
                ) from exc
            raise NameConflictError(f"Schedule name {data['name']!r} already exists") from exc
    return {"id": schedule_id, "name": data["name"], "created_at": now}


async def update_schedule(schedule_id: str, fields: dict[str, Any]) -> bool:
    async with StateDB() as db:
        schedule = await db.get_schedule(schedule_id)
        if not schedule:
            return False
        if not fields:
            # Nothing was explicitly set on the PATCH body — a genuine no-op
            # on a schedule that exists, not a 404.
            return True

        cleared = {
            key for key in _NON_NULLABLE_SCHEDULE_FIELDS if key in fields and fields[key] is None
        }
        if cleared:
            raise ValueError(f"Field(s) {sorted(cleared)} cannot be cleared to null")

        effective = {**schedule, **fields}
        if _KIND_VALIDATION_FIELDS & fields.keys():
            _svc_validate_action_kind_type(effective.get("action_kind"))
        if _PERSISTED_ACTION_FIELDS & fields.keys():
            kind = _persisted_action_kind(effective["action_kind"])
            if "action_kind" in fields:
                fields = {**fields, "action_kind": kind}
                effective["action_kind"] = kind

        if "action_model" in fields:
            _svc_validate_action_model(fields["action_model"])
        if "action_prompt" in fields:
            _svc_validate_prompt(fields["action_prompt"])
        if "action_agent" in fields:
            _svc_validate_identifier(fields["action_agent"], "action_agent")
        if "action_project" in fields:
            _svc_validate_identifier(fields["action_project"], "action_project")
        if "action_playbook" in fields:
            _svc_validate_identifier(fields["action_playbook"], "action_playbook")
        if "action_cwd" in fields:
            _svc_validate_action_cwd(fields["action_cwd"])
        if "action_extra_args" in fields:
            _svc_validate_extra_args(fields["action_extra_args"])
        if "action_command" in fields:
            _svc_validate_action_command(fields["action_command"])
        if "action_command_args" in fields:
            _svc_validate_command_args(fields["action_command_args"])
        if _PASS_ENV_FIELDS & fields.keys():
            pass_env = normalize_pass_env(
                effective.get("action_pass_env"),
                "action_pass_env",
                action_kind=effective["action_kind"],
            )
            if "action_pass_env" in fields:
                fields = {**fields, "action_pass_env": pass_env}
        if "github_repo" in fields:
            _svc_validate_github_repo(fields["github_repo"])
        if "github_filter" in fields:
            _svc_validate_github_filter(fields["github_filter"])
        if "github_cursor" in fields:
            _svc_validate_github_cursor(fields["github_cursor"])
        if "max_runs" in fields:
            _svc_validate_max_runs(fields["max_runs"])
        if "interval_sec" in fields:
            _svc_validate_interval_sec(fields["interval_sec"])
        if "poll_interval_sec" in fields:
            _svc_validate_poll_interval_sec(fields["poll_interval_sec"])
        if "budget_usd" in fields:
            _svc_validate_budget_usd(fields["budget_usd"])
        if "budget_tokens" in fields:
            _svc_validate_budget_tokens(fields["budget_tokens"])
        if "rate_limit" in fields:
            _svc_validate_rate_limit(fields["rate_limit"])
        if "threshold_config" in fields:
            _svc_validate_threshold_config(fields["threshold_config"])

        kind_changed = "action_kind" in fields and fields["action_kind"] != schedule.get(
            "action_kind"
        )
        if _CHAIN_VALIDATION_FIELDS & fields.keys() or kind_changed:
            # Editing a chain revalidates both reachable siblings, including a stored one;
            # unrelated edits remain available for rows with legacy invalid chains.
            for field in ("on_success", "on_fail"):
                if field in fields:
                    _svc_validate_chain_action(
                        effective.get(field), field, effective["action_kind"]
                    )
            _svc_validate_reachable_chains(effective)
        # Checked only when the update sets a field it reads, so a row stored before the check
        # can still be paused or edited elsewhere.
        if _PLAY_PROMPT_FIELDS & fields.keys():
            _svc_validate_play_prompt(effective)
        if _PLAY_TARGET_FIELDS & fields.keys():
            _svc_validate_play_playbook(effective)
        effective_repo = effective.get("github_repo")
        if effective_repo is not None:
            _svc_validate_github_repo(effective_repo)
        if effective.get("action_kind") == "flow_yaml":
            yaml_text = effective.get("action_flow_yaml") or ""
            if not yaml_text.strip():
                raise ValueError(
                    "action_flow_yaml is required and must not be empty for action_kind='flow_yaml'"
                )
            spec_err = _validate_flow_yaml_spec(yaml_text)
            if spec_err:
                raise ValueError(f"Invalid flow_yaml spec: {spec_err}")
        if (
            effective.get("action_kind") == "command"
            and not (effective.get("action_command") or "").strip()
        ):
            raise ValueError(
                "action_command is required and must not be empty for action_kind='command'"
            )
        if "action_kind" in fields or "action_prompt" in fields:
            # Only an edit to the kind or the prompt is checked, so a stored agent row without a
            # prompt can still be disabled, renamed or removed.
            _svc_validate_agent_prompt(effective["action_kind"], effective.get("action_prompt"))
        touches_trigger = "cron_expr" in fields or "trigger_type" in fields
        if touches_trigger and effective.get("trigger_type") == "cron":
            _svc_validate_cron_expr(effective.get("cron_expr"), required=True)
        touches_interval = "interval_sec" in fields or "trigger_type" in fields
        if touches_interval and effective.get("trigger_type") == "interval":
            _svc_validate_interval_sec(effective.get("interval_sec"), required=True)

        try:
            await db.update_schedule(schedule_id, **fields)
        except (sqlite3.IntegrityError, SAIntegrityError) as exc:
            if _is_schedule_action_kind_constraint(exc):
                raise ValueError(
                    f"Invalid schedule action_kind {effective['action_kind']!r}"
                ) from exc
            raise

    # A PATCH touching cron_expr/trigger_type must recompute next_fire_at
    # immediately rather than waiting for the next fire. The field update
    # already committed, so a recompute failure here degrades to a stale
    # next_fire_at rather than turning the PATCH into an unhandled 500.
    if effective.get("trigger_type") == "cron":
        await _svc_recompute_next_fire_guarded(effective, "update")
    return True


async def delete_schedule(schedule_id: str) -> bool:
    async with StateDB() as db:
        return await db.delete_schedule(schedule_id)


async def enable_schedule(
    schedule_id: str, *, audit_context: ScheduleAuditContext | None = None
) -> bool:
    """Enable a schedule, recording *audit_context* on the disabled-to-enabled edge."""
    async with StateDB() as db:
        schedule = await db.get_schedule(schedule_id)
        if not schedule:
            return False
        if schedule.get("trigger_type") == "cron":
            _svc_validate_cron_expr(schedule.get("cron_expr"), required=True)
        if schedule.get("trigger_type") == "interval":
            _svc_validate_interval_sec(schedule.get("interval_sec"), required=True)
        # max_runs is a lifetime cap on the schedule id, not per-enabled-period —
        # re-enabling a schedule that already hit it stays refused rather than
        # silently resetting the counter.
        max_runs = schedule.get("max_runs")
        if max_runs:
            used = await db.count_schedule_runs(schedule_id, chain_depth=0)
            if used >= max_runs:
                raise ValueError(
                    f"Schedule '{schedule_id}' has already reached its max_runs="
                    f"{max_runs} limit ({used} terminal run(s) recorded). "
                    "Increase or clear max_runs before re-enabling."
                )
        await db.update_schedule(schedule_id, enabled=1, audit_context=audit_context)

    # A long-disabled schedule's next_fire_at may be stale; recompute now so
    # re-enabling only fires immediately if the *current* interpretation says so.
    effective = {**schedule, "enabled": 1}
    if effective.get("trigger_type") == "cron":
        await _svc_recompute_next_fire_guarded(effective, "enable")
    return True


async def disable_schedule(
    schedule_id: str,
    *,
    reason: str | None = None,
    audit_context: ScheduleAuditContext | None = None,
) -> bool:
    """Disable a schedule, recording a supplied reason and *audit_context* on the
    enabled-to-disabled edge.

    A reason on an already-disabled schedule is refused without changing history.
    Without a reason, repeated disable remains an idempotent success.
    """
    if reason is not None:
        reason = reason.strip()
        if not reason:
            raise ValueError("reason must not be blank")
        if len(reason) > 500:
            raise ValueError("reason must be at most 500 characters")
    async with StateDB() as db:
        if reason is None:
            return await db.update_schedule(schedule_id, enabled=0, audit_context=audit_context)
        # Check under the same lock/transaction as the existing lifecycle writer:
        # a concurrent disable must not turn this explanation into a silent no-op.
        fields = {"enabled": 0}
        stmt, params = db._build_update_schedule_stmt(schedule_id, fields)
        async with db.transaction() as conn:
            schedule = await db._lifecycle_service().schedule_adapter.read_for_update(
                conn, schedule_id
            )
            if schedule is None:
                return False
            if not schedule["enabled"]:
                raise ValueError(
                    f"Schedule '{schedule_id}' is already disabled; reason was not recorded"
                )
            return await db._update_schedule_in_tx(
                conn,
                schedule_id,
                fields,
                stmt,
                params,
                reason=ReasonRecord(
                    code=ScheduleDefinitionReasons.DISABLED_MANUAL,
                    summary=reason,
                ),
                audit_context=audit_context,
            )


async def list_schedule_runs(
    schedule_id: str,
    *,
    status: str | list[str] | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    if state_db_known_absent():
        return []
    async with StateDB(readonly=read_only_open_supported()) as db:
        return await db.list_schedule_runs(schedule_id, status=status, limit=limit, offset=offset)


async def list_schedule_run_views(
    schedule_id: str,
    *,
    status: str | list[str] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """RunView list — each row additionally carries a reconciled ``outcome``."""
    if state_db_known_absent():
        return []
    async with StateDB(readonly=read_only_open_supported()) as db:
        return await run_view.list_run_views(
            db, schedule_id, status=status, limit=limit, offset=offset
        )


async def get_schedule_run(run_id: str) -> dict[str, Any] | None:
    if state_db_known_absent():
        return None
    async with StateDB(readonly=read_only_open_supported()) as db:
        run = await db.get_schedule_run(run_id)
        if not run:
            return None
        # Include chain children
        if run.get("chain_depth", 0) == 0:
            rows = await db.fetch_all(
                "SELECT * FROM schedule_runs WHERE chain_parent_id = ? ORDER BY chain_depth, fired_at",
                (run_id,),
            )
            run["chain_children"] = rows
        # Layer the RunView-reconciled fields on top of the SAME row already
        # fetched above, additively — chain_children (legacy) and
        # outcome/duration_ms/... coexist without a second, independent read
        # of schedule_runs that could observe a different row state.
        view = await run_view.build_run_view_for(db, run)
        run = {**run, **view}
    return run


async def get_schedule_status(schedule_id: str) -> dict[str, Any] | None:
    """'Did it work?' view: schedule header + latest RunView + shared exit code."""
    if state_db_known_absent():
        return None
    async with StateDB(readonly=read_only_open_supported()) as db:
        return await run_view.get_schedule_status_view(db, schedule_id)


# ---------------------------------------------------------------------------
# Request/response models
# ---------------------------------------------------------------------------


class CreateScheduleRequest(BaseModel):
    # An unknown key is a caller mistake, and silently dropping it means the
    # request reports success for a change that never happened. The schedule
    # declaration models next door already forbid extras; these two were the
    # holdouts.
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    trigger_type: str
    cron_expr: str | None = None
    interval_sec: int | None = None
    github_repo: str | None = None
    github_filter: dict | None = None
    poll_interval_sec: int | None = None
    action_kind: str
    action_model: str | None = None
    action_prompt: str | None = None
    action_agent: str | None = None
    action_playbook: str | None = None
    action_flow_yaml: str | None = None
    action_project: str | None = None
    action_cwd: str | None = None
    action_extra_args: list[str] | None = None
    action_command: str | None = None
    action_command_args: list[str] | None = None
    action_pass_env: PassEnvField = None
    on_success: dict | None = None
    on_fail: dict | None = None
    missed_fire_policy: str = "skip"
    overlap_policy: str = "skip"
    max_runs: int | None = None
    budget_usd: float | None = None
    budget_tokens: int | None = None
    rate_limit: dict | None = None
    project: str | None = None
    threshold_config: dict | None = None


class UpdateScheduleRequest(BaseModel):
    # An unknown key is a caller mistake, and silently dropping it means the
    # request reports success for a change that never happened. The schedule
    # declaration models next door already forbid extras; these two were the
    # holdouts.
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    trigger_type: str | None = None
    cron_expr: str | None = None
    interval_sec: int | None = None
    github_repo: str | None = None
    github_filter: dict | None = None
    # The poller's own bookmark, patchable so an operator can move it
    # deliberately -- forward to skip a backlog the schedule would
    # otherwise dispatch all at once, or back to replay one.
    github_cursor: str | None = None
    poll_interval_sec: int | None = None
    action_kind: str | None = None
    action_model: str | None = None
    action_prompt: str | None = None
    action_agent: str | None = None
    action_playbook: str | None = None
    action_flow_yaml: str | None = None
    action_project: str | None = None
    action_cwd: str | None = None
    action_extra_args: list[str] | None = None
    action_command: str | None = None
    action_command_args: list[str] | None = None
    action_pass_env: PassEnvField = None
    on_success: dict | None = None
    on_fail: dict | None = None
    missed_fire_policy: str | None = None
    overlap_policy: str | None = None
    max_runs: int | None = None
    budget_usd: float | None = None
    budget_tokens: int | None = None
    rate_limit: dict | None = None
    project: str | None = None
    threshold_config: dict | None = None


# ---------------------------------------------------------------------------
# Route handlers — schedules area
# ---------------------------------------------------------------------------


_get = _partial(studio_route, method="GET", area="schedules")
_post = _partial(studio_route, method="POST", area="schedules")


@_get("/schedules/", name="list_schedules")
async def list_schedules_route(
    enabled: bool | None = None,
    trigger_type: str | None = None,
    project: str | None = None,
    include_recent_runs: bool = False,
    limit: Annotated[int, Query(ge=_LIST_LIMIT_MIN, le=_LIST_LIMIT_MAX)] = _LIST_LIMIT_DEFAULT,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
) -> dict[str, Any]:
    rows, total = [], 0
    if not state_db_known_absent():
        async with StateDB(readonly=read_only_open_supported()) as db:
            rows, total = await db.list_schedule_page(
                enabled=enabled,
                trigger_type=trigger_type,
                project=project,
                limit=limit,
                offset=offset,
            )
            await _enrich_schedules(db, rows, include_recent_runs)
    return {
        "schedules": [_schedule_summary(row) for row in rows],
        "limit": limit,
        "offset": offset,
        "total": total,
        "truncated": len(rows) < total,
    }


@_get("/schedules/limits", name="schedule_limits")
async def schedule_limits_route() -> dict[str, Any]:
    # Registered before /{schedule_id} so "limits" resolves here, not as an id.
    from lionhub.orchestration.scheduler import settings as scheduler_settings
    from lionhub.orchestration.scheduler.engine import scheduler

    # The scheduled and ad-hoc lanes draw from independent capacity pools
    # (see MAX_ADHOC_CONCURRENT's own docstring in config.py) -- an operator
    # reading only the scheduled cap would under-provision by the ad-hoc
    # lane's own additive capacity, since the daemon can run both caps'
    # worth of executions at once.
    return {
        "max_scheduled_concurrent": scheduler_settings.MAX_SCHEDULED_CONCURRENT,
        "current_inflight": scheduler._global_inflight,
        "current_holders": scheduler.global_slot_holders,
        "max_adhoc_concurrent": scheduler_settings.MAX_ADHOC_CONCURRENT,
        "current_adhoc_inflight": scheduler._adhoc_inflight,
    }


@_get("/schedules/{schedule_id}", name="get_schedule")
async def get_schedule_route(schedule_id: str) -> dict[str, Any]:
    data = await get_schedule(schedule_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    # recent_runs is a list surface nested inside a record, so it takes the same
    # projection the top-level run lists take rather than inheriting the record's.
    detail = _schedule_summary(data, record=True)
    detail["recent_runs"] = [_run_summary(run) for run in data.get("recent_runs", [])]
    return detail


@_post("/schedules/", status_code=201, name="create_schedule")
async def create_schedule_route(body: CreateScheduleRequest) -> dict[str, Any]:
    try:
        return _schedule_summary(await create_schedule(body.model_dump(exclude_none=True)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NameConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@studio_route(
    "/schedules/{schedule_id}",
    method="PATCH",
    area="schedules",
    name="update_schedule",
)
async def update_schedule_route(schedule_id: str, body: UpdateScheduleRequest) -> dict[str, Any]:
    # exclude_unset (not exclude_none): an explicit null must pass through so
    # update_schedule can clear/reject it, distinct from a field never sent.
    fields = body.model_dump(exclude_unset=True)
    try:
        ok = await update_schedule(schedule_id, fields)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    # Naming what was applied: an empty body is a legitimate no-op on an
    # existing schedule, but a bare "ok" reads the same as a change that
    # landed. The caller can tell the two apart from the list.
    return {"ok": True, "updated": sorted(fields)}


@studio_route(
    "/schedules/{schedule_id}",
    method="DELETE",
    area="schedules",
    name="delete_schedule",
)
async def delete_schedule_route(schedule_id: str) -> dict[str, Any]:
    ok = await delete_schedule(schedule_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    return {"ok": True}


@_post("/schedules/{schedule_id}/enable", name="enable_schedule")
async def enable_schedule_route(
    schedule_id: str,
    body: EnableScheduleRequest | None = None,
) -> dict[str, Any]:
    claims = body or EnableScheduleRequest()
    try:
        ok = await enable_schedule(schedule_id, audit_context=claims.audit_context())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    return {"ok": True, "enabled": True}


@_post("/schedules/{schedule_id}/disable", name="disable_schedule")
async def disable_schedule_route(
    schedule_id: str,
    body: DisableScheduleRequest | None = None,
) -> dict[str, Any]:
    claims = body or DisableScheduleRequest()
    try:
        ok = await disable_schedule(
            schedule_id, reason=claims.reason, audit_context=claims.audit_context()
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    return {"ok": True, "enabled": False}


@_post("/schedules/{schedule_id}/trigger", name="trigger_schedule")
async def trigger_schedule_route(schedule_id: str) -> dict[str, Any]:
    from lionhub.orchestration.scheduler.engine import scheduler

    try:
        run_id = await scheduler.fire_now(schedule_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if run_id is None:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    return {"ok": True, "run_id": run_id}


@_get("/schedules/{schedule_id}/runs", name="list_schedule_runs")
async def list_schedule_runs_route(
    schedule_id: str,
    status: list[str] | None = Query(default=None),  # noqa: B008
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    # RunView-enriched rows (adds outcome/duration_ms/session_ids/artifacts
    # additively) — status is repeatable (?status=failed&status=timed_out).
    rows = await list_schedule_run_views(schedule_id, status=status, limit=limit, offset=offset)
    return {
        "runs": [_run_view(row) for row in rows],
        "limit": limit,
        "offset": offset,
        "has_next": len(rows) == limit,
    }


# Top-level schedule-runs endpoint for looking up a single run by ID
@_get("/schedules/runs/{run_id}", tags=["schedules", "schedule-runs"], name="get_schedule_run")
async def get_schedule_run_route(run_id: str) -> dict[str, Any]:
    data = await get_schedule_run(run_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Schedule run '{run_id}' not found")
    # The service returns the joined row; the wire gets the projection. Applying it here
    # rather than in the service keeps the in-process readers of the full row whole.
    return _run_record(data)


@_get("/schedules/{schedule_id}/status", name="get_schedule_status")
async def get_schedule_status_route(schedule_id: str) -> dict[str, Any]:
    data = await get_schedule_status(schedule_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    latest = data.get("latest_run")
    return {
        **data,
        "schedule": _schedule_summary(data["schedule"]),
        "latest_run": _run_view(latest) if latest else latest,
    }
