# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Terminal hook for background MCP jobs, invoked by the CLI via ``--notify``.

Runs once a background run reaches a terminal status, both steps best-effort
(the run has already finished; nothing here may raise into the CLI's terminal
path):

1. Records the terminal status on the MCP job record, so ``job.status`` /
   ``job.list`` report an authoritative status instead of only inferring
   ``exited`` from a gone pid.
2. Delivers a terminal notice through a *configured* command (``--command``
   override, or lionagi's ``notify.on_terminal`` setting) with ``{run_id}``/
   ``{status}``/``{target}``/``{sender}``/``{reason_code}`` substituted into
   argv. Every field, the run's label and reason detail included, is offered
   as JSON on stdin; a command that puts ``{label}`` or ``{reason_detail}`` in
   its argv is refused. Nothing configured means silent by default;
   configured but unusable is recorded as a delivery failure, never passed off
   as silence.
   Runs in the *submitting* directory (``LIONAGI_MCP_NOTIFY_CWD`` overrides),
   not wherever the run executed, so the notifier signs as the submitter.

Run by absolute argv, never through a shell.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Sequence
from typing import Any

from lionagi.ln import (
    capture_group_witnesses,
    observe_process_group_leader,
    prepare_process_group_env,
    terminate_process_group,
)
from lionagi.ln._proc import GroupLaunch, _group_has_members, env_without_state_db_url
from lionhub.state.lifecycle.callbacks import HANDLER_BUDGET_SECONDS, Correlation
from lionhub.state.lifecycle.notify_settings import (
    MAX_CORRELATION_ID_CHARS,
    build_terminal_notice_payload,
    check_correlation_id,
)

# The CLI runs this file's module by absolute interpreter path; lionagi is on
# the path because that interpreter is the one lionagi is installed in.
from . import config, jobs
from ._terminal_cause import read_terminal_cause

_logger = logging.getLogger(__name__)

_DELIVERY_TIMEOUT_S = 30
# A command that could not be executed: its launcher has already ended its group.
_EXEC_FAILURE_REAP_S = 1.0

_STARTED_AT = time.monotonic()
# Interpreter start and this module's imports, which precede _STARTED_AT and so
# cannot be measured from here.
_STARTUP_ALLOWANCE_S = 1.0
# Locking the record, writing the outcome, appending the console note.
_RECORDING_RESERVE_S = 2.0
# Collecting a killed delivery, bounded so it cannot spend the reserve above.
_REAP_TIMEOUT_S = 0.5


def _supervised_delivery_timeout() -> float:
    """How long ``main`` may spend delivering and still record what happened.

    The CLI runs this hook as a lifecycle exec adapter, and that supervisor
    kills the adapter's whole process group when its deadline expires. A
    delivery still running at that moment takes the outcome-recording step down
    with it, leaving the write-ahead "unknown" outcome as the run's permanent
    answer — a notice that was never sent, recorded as a result nobody can read.
    So the delivery's own timeout has to fire first, with enough of the deadline
    left to write the result down.

    The result falls to zero rather than to any minimum. A floor would be the
    one case worth guarding against: it applies exactly when the budget is
    already spent, and it buys delivery time by taking it from the reserve that
    writes the answer down.

    A ceiling, not a guarantee: ``HANDLER_BUDGET_SECONDS`` is the deadline for
    the whole terminal-callback fan-out rather than for this handler alone, so
    a co-running handler can consume it first and the kill can still land mid
    delivery. What it removes is the case where that outcome was certain.
    """
    spent = time.monotonic() - _STARTED_AT
    remaining = HANDLER_BUDGET_SECONDS - _STARTUP_ALLOWANCE_S - spent - _RECORDING_RESERVE_S
    return max(0.0, remaining)


# A notifier's stdout/stderr is free text that may carry a credential, so it's
# read into memory, matched against the closed vocabulary below, and dropped —
# only the matched name is stored, keeping the field a bounded enum by
# construction rather than by a promise to sanitise.
_FAILURE_UNKNOWN = "unknown"
# First match wins, so a more specific phrase must precede a broader one it
# contains — e.g. "connection refused" above the policy class, which
# deliberately does NOT match a bare "refused" (too common in network errors).
# An unanticipated phrasing falls to `unknown`, the correct direction to be wrong.
_FAILURE_CLASSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("command_not_found", ("command not found", "no such file or directory", "not found")),
    ("permission_denied", ("permission denied", "operation not permitted", "eacces")),
    (
        "connection_failed",
        ("connection refused", "no route to host", "unreachable", "network is", "dns"),
    ),
    ("authentication_failed", ("unauthorized", "authentication failed", "invalid token", "401")),
    ("refused_by_policy", ("refused by", "blocked by", "denied by policy", "forbidden", "403")),
    ("target_unknown", ("unknown recipient", "no such actor", "unknown actor", "no such user")),
    ("invalid_usage", ("usage:", "unrecognized argument", "invalid argument", "unknown option")),
    # A delivery command that verifies who it would be sending AS (kkernel's
    # --expect-actor) refuses when the working directory resolves to a different
    # identity than the record's sender. That is a producer-side configuration
    # fact — the submit named a sender its own directory cannot sign for — and
    # an operator reading "unknown" cannot tell it from a genuinely novel
    # failure, though it has exactly one fix (make notify_sender match the
    # submitting directory's actor, or omit it).
    ("sender_identity_mismatch", ("expect-actor mismatch",)),
)


_FAILURE_TIMEOUT = "timeout"

# Every name that can ever be stored: the classified ones, `unknown`, and
# `timeout` (assigned on the exception path, so it never passes the classifier).
_ALLOWED_FAILURE_CLASSES: frozenset[str] = frozenset(
    {name for name, _ in _FAILURE_CLASSES} | {_FAILURE_UNKNOWN, _FAILURE_TIMEOUT}
)


def _pin_failure_class(value: str | None) -> str | None:
    """Force a classification into the closed set, at the boundary that stores it.

    Enforced here rather than trusted of ``_classify_failure`` — a later edit
    that starts returning command output would otherwise persist it verbatim.
    ``None`` passes through unchanged: it means delivery succeeded.
    """
    if value is None:
        return None
    return value if value in _ALLOWED_FAILURE_CLASSES else _FAILURE_UNKNOWN


def _classify_failure(text: str) -> str:
    """Map a delivery command's output to one name from the closed set above.

    Fail-closed: unmatched text is ``unknown``, never a fragment of itself —
    the moment that changes, the stored field is free text again.
    """
    lowered = text.lower()
    for name, needles in _FAILURE_CLASSES:
        if any(needle in lowered for needle in needles):
            return name
    return _FAILURE_UNKNOWN


def _delivery_failure(
    exc: BaseException, program: str | None, *, process_cleanup: str | None = None
) -> dict[str, Any]:
    """The outcome record for a delivery that raised instead of returning.

    Only the exception *type* is kept — ``TimeoutExpired`` carries the child's
    captured output on ``.stdout``/``.stderr``, so ``str(exc)`` would leak
    exactly the free text this module exists to keep out of the record.
    """
    timed_out = isinstance(exc, subprocess.TimeoutExpired)
    # A TimeoutError is a launch that never reported its exec: nothing ran, so nothing was
    # sent, and it is a failure rather than the unconfirmed delivery marked below.
    outcome = {
        "attempted": True,
        "ok": False,
        "exit_code": None,
        "error": type(exc).__name__,
        "failure_class": _pin_failure_class(
            _FAILURE_TIMEOUT if timed_out or isinstance(exc, TimeoutError) else _FAILURE_UNKNOWN
        ),
        "command": program,
    }
    if timed_out:
        # Started, then stopped part-way. A nonzero exit is the command's own
        # report that it failed; a timeout is not, because a notifier can send
        # the notice and then hang. So this is marked unconfirmed rather than
        # failed, through the same field a zero-exit-but-unverifiable delivery
        # uses. ``ok`` stays False because success was never observed, and it
        # cannot become None: that is the write-ahead value, and it means no
        # outcome was ever recorded at all.
        outcome["delivery_verified"] = False
        outcome["unverified_reason"] = "delivery_timed_out"
        if process_cleanup is not None:
            outcome["process_cleanup"] = process_cleanup
    return outcome


def _kill_delivery_group(
    proc: subprocess.Popen,
    *,
    expected_leader_created: float | None,
    expected_marker: str | None = None,
    observe_cleanup: bool = False,
) -> str | None:
    """Take down the delivery's whole process group, then reap it.

    The delivery leads its own group (``start_new_session``), so its pid is the
    group id. The signalling itself belongs to the package's shared terminator
    rather than to this module: it refuses to signal pid<=1 or this process's
    own group, which is the difference between ending the notifier and ending
    the run that spawned it, and it signals the group *and* the direct child,
    so the child is still collected on a platform where the group call is
    unavailable or refused.

    Descendant collection is therefore a POSIX property of that shared helper,
    not a guarantee invented here. Off POSIX ``start_new_session`` creates no
    group to signal and the direct child is what gets collected — the same
    behaviour as every other process-group caller in the package, and not a
    narrowing on this path, since the timeout it replaced terminated the direct
    child only, on every platform.

    The reap is bounded because this runs inside the window reserved for
    writing the outcome down: a kill can leave a descendant holding the pipe
    open, and waiting on it indefinitely would spend the reserve and lose the
    record, which is the failure this whole path exists to prevent.
    """
    group_witnesses = (
        capture_group_witnesses(
            proc,
            expected_leader_created=expected_leader_created,
            expected_marker=expected_marker,
        )
        if expected_leader_created is not None
        else ()
    )
    try:
        terminate_process_group(
            proc,
            grace=None,
            group_witnesses=group_witnesses,
        )
    finally:
        reap_deadline = time.monotonic() + _REAP_TIMEOUT_S
        try:
            proc.communicate(timeout=_REAP_TIMEOUT_S)
        except (OSError, ValueError, subprocess.SubprocessError):
            # A pipe held outside the group can outlast the reap; the child is still
            # collected, inside what is left of the same bound.
            wait = getattr(proc, "wait", None)
            if wait is not None:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    wait(timeout=max(0.0, reap_deadline - time.monotonic()))
        finally:
            # Closed even when the reap ran out of time, so nothing this delivery opened is
            # left open behind it.
            for name in ("stdin", "stdout", "stderr"):
                close = getattr(getattr(proc, name, None), "close", None)
                if close is not None:
                    with contextlib.suppress(OSError):
                        close()

    if not observe_cleanup:
        return None
    # Only a group bound at launch can yield a positive observation. A
    # finished leader alone says nothing about other members of its group.
    if expected_leader_created is not None and time.monotonic() < reap_deadline:
        with contextlib.suppress(AttributeError, NotImplementedError, OSError):
            if _group_has_members(proc.pid) is False and time.monotonic() < reap_deadline:
                return "confirmed_empty"
    return "unconfirmed"


def _classify_quietly(text: str) -> str:
    """``_classify_failure`` with every escape route closed.

    An exception raised while classifying must not carry the text out with it.
    Python exceptions routinely embed the value that caused them, so this
    swallows the exception object entirely rather than logging it or putting
    its message anywhere near the record.
    """
    try:
        return _classify_failure(text)
    except Exception:  # noqa: BLE001 — deliberately not logged: the message could embed the text
        return _FAILURE_UNKNOWN


# Placeholders whose values are text the server did not choose: the label a caller
# gave on submit, and the detail a run recorded about its own end. Either can open
# with '-', hold spaces or quotes, or read as an option to whatever the notifier
# hands its arguments to, so neither is put into a notifier's argv. Both reach it
# as fields of the JSON on stdin.
_FREE_TEXT_PLACEHOLDERS = ("label", "reason_detail")
_FREE_TEXT_PLACEHOLDER = re.compile(r"\{(" + "|".join(_FREE_TEXT_PLACEHOLDERS) + r")\}")

# The placeholders that are substituted into a delivery command's argv, each in the list that
# says why its value may stand there. A placeholder is substituted only if it is named here.
# Values the server chooses itself:
_SERVER_CHOSEN_PLACEHOLDERS = ("run_id", "status", "reason_code")
# Values from the caller or the server's environment, each checked before delivery
# (jobs._notify_argument_refusal); one that fails the check stops the delivery:
_CHECKED_PLACEHOLDERS = ("target", "sender")


def _free_text_refusal(argv: Sequence[str]) -> str | None:
    """Why *argv* cannot be used as a delivery command, or None when it can.

    A token naming a free-text placeholder is refused wherever in the token it
    sits: ``--title={label}`` passes the text on as an argument just as a bare
    ``{label}`` does. The reason names each placeholder found.
    """
    found = sorted({m.group(1) for tok in argv for m in _FREE_TEXT_PLACEHOLDER.finditer(tok)})
    if not found:
        return None
    return "delivery_command_takes_free_text_in_argv:" + ",".join(f"{{{name}}}" for name in found)


def _resolve_command(
    override: str | None, *, cwd: str | None
) -> tuple[list[str] | None, str | None]:
    """The delivery argv template, paired with why there is none.

    Returns ``(argv, None)`` resolved, ``(None, None)`` nothing configured, or
    ``(None, reason)`` configured-but-unusable — three-way rather than two, so
    a broken notifier is never indistinguishable from an unconfigured one
    (silence is correct only when chosen). *override* (a JSON argv list) wins
    outright; otherwise lionagi's ``notify.on_terminal`` setting resolves.
    A template from either that names a free-text placeholder is unusable
    (``_free_text_refusal``). Nothing here raises: the run has already finished.
    """
    if override:
        try:
            parsed = json.loads(override)
        except json.JSONDecodeError:
            return None, "delivery_command_is_not_valid_json"
        if not isinstance(parsed, list) or not all(isinstance(tok, str) for tok in parsed):
            return None, "delivery_command_is_not_a_list_of_strings"
        if not parsed:
            return None, "delivery_command_is_empty"
        refused = _free_text_refusal(parsed)
        if refused is not None:
            return None, refused
        return parsed, None

    from lionagi._lionagi_dir_trust import UntrustedLionagiDirError, enforced, gate_setting

    try:
        from lionhub.state.lifecycle.notify_settings import resolve_notify_config

        # This server has no gate variable of its own, so it applies the setting here, as its
        # jobs do (ADR-0088 Amendment 2).
        with enforced(gate_setting() == "mcp"):
            resolution = resolve_notify_config(project_dir=cwd)
        reason, resolved = resolution.reason, resolution.handler
    except UntrustedLionagiDirError:
        return None, "notify_settings_untrusted_lionagi_dir"
    except Exception as exc:  # noqa: BLE001 — a settings problem must never break the terminal path
        return None, f"notify_settings_unreadable:{type(exc).__name__}"
    if reason is not None:
        return None, reason  # misconfigured notifier, not an absent one
    if resolved is None:
        return None, None  # no notifier configured — silence by choice
    if resolved.argv is None:
        return None, "configured_notifier_has_no_delivery_command"  # not an exec adapter
    refused = _free_text_refusal(resolved.argv)
    if refused is not None:
        return None, refused
    return list(resolved.argv), None


_PLACEHOLDER = re.compile(
    r"\{(" + "|".join(_SERVER_CHOSEN_PLACEHOLDERS + _CHECKED_PLACEHOLDERS) + r")\}"
)


def _substitute(argv: list[str], fields: dict[str, str]) -> list[str]:
    """Replace ``{run_id}``/``{status}``/``{target}``/``{sender}``/``{reason_code}``
    per token.

    One pass, so a value that itself holds placeholder text (a caller's target)
    is never expanded; a placeholder whose field has no value becomes empty.
    The free-text placeholders are not in this set: a template naming one is
    refused before it gets here, and *fields* still carries their values for
    the JSON on stdin.
    """
    return [_PLACEHOLDER.sub(lambda m: fields.get(m.group(1)) or "", tok) for tok in argv]


def _delivery_env(sender: str) -> dict[str, str] | None:
    """Environment for the delivery command, carrying an explicit sender.

    Publishes the value only; doesn't force a notifier to prefer it over its
    own directory-based resolution (a directory-first notifier needs the
    ``{sender}`` placeholder in its command line instead).
    """
    if not sender:
        return None
    env = dict(os.environ)
    env["LIONAGI_NOTIFY_SENDER"] = sender
    return env


def _notify_payload_from_env() -> dict[str, Any] | None:
    """The flow callback's payload, when this hook runs as its ``--notify`` adapter.

    The MCP hook is itself launched as a flow ``--notify`` adapter, whose
    payload is already carried in ``LIONAGI_NOTIFY_PAYLOAD``. ``None`` when the
    variable is unset or does not hold a JSON object.
    """
    raw = os.environ.get("LIONAGI_NOTIFY_PAYLOAD")
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _terminal_reason_from_env() -> str | None:
    """Read the flow callback's controlled reason from its versioned payload.

    Accept only a registered reason code so an inherited free-form environment
    value can never become unbounded status data or downstream notification
    content.
    """
    reason_code = (_notify_payload_from_env() or {}).get("reason_code")
    if not isinstance(reason_code, str):
        return None
    from lionhub.state.reasons import validate_reason_code

    try:
        return validate_reason_code(reason_code)
    except (TypeError, ValueError):
        return None


# An id longer than this is not one the run wrote, so it is dropped rather than
# carried into the notice.
_MAX_CORRELATION_VALUE_CHARS = MAX_CORRELATION_ID_CHARS


def _correlation_value(value: Any) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= _MAX_CORRELATION_VALUE_CHARS:
        return value
    return None


def _notice_correlation(source: Any) -> dict[str, str | None]:
    """The lifecycle correlation keys, each a bounded string or None.

    Same keys as the exec adapter's ``correlation``, so one reader serves both
    notice paths. A key this producer does not know reads None.
    """
    known = source if isinstance(source, dict) else {}
    return {key: _correlation_value(known.get(key)) for key in Correlation().to_dict()}


def _terminal_correlation_from_env() -> dict[str, Any] | None:
    """The run's lifecycle correlation from the flow callback's payload, unfiltered.

    :func:`deliver_terminal_notice` passes it through :func:`_notice_correlation`,
    which keeps only bounded string ids, before anything is sent.
    """
    correlation = (_notify_payload_from_env() or {}).get("correlation")
    return correlation if isinstance(correlation, dict) else None


def _caller_correlation_id(job: dict[str, Any] | None) -> str | None:
    """The caller's correlation_id from the job record, checked again before it is sent.

    Submit refuses a bad value, but the record is a file read back from disk, so a
    value that no longer passes the same check is dropped with a warning and the
    notice reads null. The warning names the rule, never the value.
    """
    value = (job or {}).get("correlation_id")
    if value is None:
        return None
    try:
        return check_correlation_id(value)
    except ValueError as exc:
        _logger.warning("dropping the job record's correlation_id from the notice: %s", exc)
        return None


def _resolve_delivery_cwd(
    job: dict[str, Any] | None, override: str | None
) -> tuple[str | None, str | None]:
    """The directory to run the delivery command in, paired with why there is none.

    Same three-way shape as :func:`_resolve_command`, for the same reason: a
    delivery run somewhere other than intended is not the same event as one
    with nowhere named. Order: *override*, then the record's ``sender_cwd``
    when the submission attested a sender (the directory that attestation was
    checked against, so the notice is delivered from the identity it claims),
    then the record's ``submit_cwd`` (the notice is *about* and *from* the
    submitting identity; nothing falls back to the current directory since the two
    callers here don't share one). A
    named directory that doesn't exist is a refusal, not a fallback — running
    elsewhere would sign the notice under an identity nobody chose. An
    *absent* ``submit_cwd`` key (pre-field record, inherits as always) and a
    ``submit_cwd`` of ``None`` (this submission tried to capture it and
    couldn't — unavailable, not unasked-for) are different facts; only the
    first inherits.
    """
    if override:
        named: Any = override
    elif job is not None and job.get("sender_cwd"):
        named = job["sender_cwd"]
    elif job is not None and "submit_cwd" in job:
        named = job["submit_cwd"]
        if not named:
            return None, "delivery_cwd_unavailable_at_submit"
    else:
        named = None
    if not named:
        return None, None
    if not os.path.isdir(named):
        return None, "delivery_cwd_is_not_a_directory"
    return str(named), None


def _unverifiable_reason(argv: list[str]) -> str | None:
    """Why a zero exit from *argv* would not actually mean delivered.

    ``kkernel exec`` returns 0 when *any* op in the request succeeded, so a
    multi-op notify whose send was refused still exits 0 (``--strict`` makes a
    refused op exit 1). Scoped to this one known adapter shape — reading
    someone else's argv is only defensible where the alternative is recording
    a lie, and it stops at marking the outcome; the command still runs exactly
    as configured.
    """
    if not argv:
        return None
    program = os.path.basename(argv[0])
    if program != "kkernel" or "exec" not in argv:
        return None
    if any(tok == "--strict" for tok in argv):
        return None
    return "kkernel_exec_without_strict_exits_zero_on_a_refused_op"


def _deliver(
    argv: list[str],
    payload: dict[str, Any],
    env: dict[str, str] | None = None,
    *,
    program: str | None = None,
    cwd: str | None = None,
    timeout: float = _DELIVERY_TIMEOUT_S,
) -> dict[str, Any]:
    """Run the delivery command best-effort; return its outcome for the record.

    Recorded on the job so a dead completion notice surfaces in ``job_status``
    instead of vanishing silently. stdout/stderr may carry a credential, so
    only the matched ``_FAILURE_CLASSES`` name is stored, in ``failure_class``.
    *program* is the argv template's program token (operator configuration,
    not runtime output). *cwd* is passed explicitly (not inherited) so both
    callers of ``deliver_terminal_notice`` sign the notice the same way.
    """
    # Its own process group, so a timeout can take the whole tree. Expiry kills
    # the process it started and nothing below it, and a notifier that forks —
    # a shell wrapper, a mailer that backgrounds its send — leaves those
    # descendants running once this hook exits. One per terminal event, each
    # holding whatever the notifier held, and nothing left watching them.
    # A configured command: it names its own store if it needs one.
    child_env, group_marker = prepare_process_group_env(env_without_state_db_url(env))
    # Through the group launcher, so the group keeps a member carrying the marker after the
    # notifier has exited; see GroupLaunch. A descendant the notifier leaves running is not
    # signalled when the exchange ends, only when it fails.
    launch = GroupLaunch(argv)
    try:
        proc = subprocess.Popen(  # noqa: S603 — argv is the operator-configured delivery command, no shell
            launch.argv,
            pass_fds=launch.pass_fds,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
            cwd=cwd,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        launch.close()
        return _delivery_failure(exc, program)
    except BaseException:
        launch.close()
        raise
    leader_created: float | None = None
    try:
        # Everything from the spawn to the exec report is one interval: whatever ends it early,
        # an interrupt included, ends the delivery it leaves behind.
        try:
            launch.started()
            # The timeout is budgeted to fit inside the hook's own deadline, so the wait for the
            # exec report is taken out of it rather than added to it.
            deadline = time.monotonic() + timeout
            leader_created = observe_process_group_leader(
                getattr(proc, "pid", None),
                expected_marker=group_marker,
            )
            exec_error = launch.wait_exec_error(timeout=max(0.0, deadline - time.monotonic()))
        except BaseException as exc:
            _kill_delivery_group(
                proc,
                expected_leader_created=leader_created,
                expected_marker=group_marker,
            )
            if isinstance(exc, TimeoutError):
                return _delivery_failure(exc, program)
            raise
        if exec_error is not None:
            # The launcher has ended the group it made; collect it and close the pipes.
            try:
                proc.communicate(timeout=_EXEC_FAILURE_REAP_S)
            except (OSError, subprocess.SubprocessError):
                pass
            return _delivery_failure(exec_error, program)
        try:
            stdout, stderr = proc.communicate(
                input=json.dumps(payload), timeout=max(0.0, deadline - time.monotonic())
            )
        except (OSError, subprocess.SubprocessError) as exc:
            cleanup = _kill_delivery_group(
                proc,
                expected_leader_created=leader_created,
                expected_marker=group_marker,
                observe_cleanup=isinstance(exc, subprocess.TimeoutExpired),
            )
            return _delivery_failure(exc, program, process_cleanup=cleanup)
    finally:
        launch.close()

    ok = proc.returncode == 0
    failure_class = _pin_failure_class(
        None if ok else _classify_quietly(f"{stderr or ''}\n{stdout or ''}")
    )
    outcome = {
        "attempted": True,
        "ok": ok,
        "exit_code": proc.returncode,
        "error": None,
        "failure_class": failure_class,
        "command": program,
    }
    unverifiable = _unverifiable_reason(argv) if ok else None
    if unverifiable:
        # Its own state, not folded into "delivered" (a claim this can't
        # support) or "failed" (probably didn't happen).
        outcome["ok"] = True
        outcome["delivery_verified"] = False
        outcome["unverified_reason"] = unverifiable
    return outcome


def _note_delivery_in_console_log(run_id: str, outcome: dict[str, Any]) -> None:
    """Append one line to the run's own log when the notice needs an operator's eye.

    The job record is only seen by someone who queries it; the log is the
    fallback for a notice that never arrived (which otherwise ends silently,
    indistinguishable from a still-working run). Two outcomes qualify: an
    outright failure, and a zero-exit delivery that *could not be verified*
    (worded distinctly from failure, since the notice probably did arrive).
    Every line carries only closed-set names, never anything the command said.
    """
    if not outcome.get("attempted") and not outcome.get("error"):
        return  # nothing was configured; silence is the documented default

    if outcome.get("ok"):
        if outcome.get("delivery_verified") is not False:
            return  # delivered, and the exit code is evidence we trust
        line = (
            f"\n[notify] WARNING: terminal notice for run {run_id} reported success but "
            f"could NOT be verified: {outcome.get('unverified_reason')}. "
            f"The notice may not have been delivered; do not read this run's "
            f"completion signal as confirmed.\n"
        )
    else:
        detail = outcome.get("error") or f"exit code {outcome.get('exit_code')}"
        failure_class = outcome.get("failure_class")
        if failure_class:
            detail = f"{detail} ({failure_class})"
        if outcome.get("delivery_verified") is False:
            # Stopped while running, so whether the notice went out is not
            # knowable from here. "NOT delivered" would send an operator to
            # send it again, which is the wrong instruction half the time.
            line = (
                f"\n[notify] WARNING: terminal notice for run {run_id} could NOT be "
                f"confirmed: {detail}. The notifier was stopped while still running, "
                f"so the notice may or may not have gone out; check before re-sending.\n"
            )
        else:
            line = (
                f"\n[notify] terminal notice NOT delivered for run {run_id}: {detail}. "
                f"This run finished; its completion signal did not.\n"
            )

    try:
        path = config.job_dir(run_id) / "console.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _note_persistence_failure(run_id: str, what: str) -> None:
    """Append one line to the run's own log when a record could not be written.

    Same fallback as a failed delivery, for the same reason: the record is
    exactly what could not be written, so the log is the one place left.
    Best-effort — must not turn a handled refusal into a crash.
    """
    try:
        path = config.job_dir(run_id) / "console.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                f"\n[notify] could not record the {what} for run {run_id}: the job "
                f"record could not be locked. The record was left unchanged.\n"
            )
    except OSError:
        pass


def deliver_terminal_notice(
    run_id: str,
    job: dict[str, Any] | None,
    status: str,
    *,
    target: str | None = None,
    command: str | None = None,
    sender: str | None = None,
    reason_code: str | None = None,
    reason_detail: str | None = None,
    timeout: float = _DELIVERY_TIMEOUT_S,
    correlation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attempt this run's configured terminal notice and report what came of it.

    Has two callers (the dying run's own hook, and the job observer for runs
    whose process never got this far) that must resolve identically; see
    docs/internals/mcp.md#deliver-terminal-notice-two-callers. Nothing raises —
    every way a delivery does not happen comes back as an outcome describing it.

    *timeout* differs between those two callers because only one of them is
    supervised: the hook runs under a deadline that kills it (see
    :func:`_supervised_delivery_timeout`), the observer runs in-process with
    nobody to cut it short.

    A run *asked for* a notice when its own *target* or *sender* is non-empty;
    the ``LIONAGI_MCP_NOTIFY_TARGET`` / ``LIONAGI_MCP_NOTIFY_SENDER``
    fallbacks only fill in an address and do not count as asking. A run that
    asked and has no delivery command anywhere comes back as a
    ``no_delivery_command`` failure rather than as the bare
    ``{"attempted": False}`` of a run that never asked.

    The notice carries the caller's ``correlation_id`` from the job record and
    *correlation*, the run's lifecycle ids, under the keys the exec adapter
    uses; a caller with no lifecycle ids to hand passes None and every id
    reads null.
    """
    asked = bool(target) or bool(sender)
    target = target or os.environ.get("LIONAGI_MCP_NOTIFY_TARGET") or ""
    sender = sender or os.environ.get("LIONAGI_MCP_NOTIFY_SENDER") or ""
    label = (job or {}).get("label") or (job or {}).get("kind") or "run"
    run_cwd = (job or {}).get("cwd")
    template, unusable = _resolve_command(
        command or os.environ.get("LIONAGI_MCP_NOTIFY_COMMAND"),
        cwd=run_cwd,
    )
    # Taken before a missing sender can drop the template, so a refusal still
    # names the program that would have run.
    program = template[0] if template else None
    delivery_cwd, cwd_unusable = _resolve_delivery_cwd(
        job, os.environ.get("LIONAGI_MCP_NOTIFY_CWD")
    )
    # Both checks run so every blocking reason is reported at once, not one
    # round-trip per reason.
    blocking: list[str] = []
    if template:
        if cwd_unusable:
            blocking.append(cwd_unusable)
        if not sender and any("{sender}" in tok for tok in template):
            # A blank sender would still get signed and sent, silently
            # misattributing the notice, so it's treated as unusable.
            blocking.append("delivery_command_needs_a_sender_and_none_was_given")
        # Checked here and not only at submit: the environment fallbacks were never submitted,
        # and a record written before the submit check existed was never checked.
        values = {"target": target, "sender": sender}
        for name in _CHECKED_PLACEHOLDERS:
            value = values[name]
            if (
                value
                and any(f"{{{name}}}" in tok for tok in template)
                and jobs._notify_argument_refusal(value) is not None
            ):
                blocking.append(f"{name}_is_not_one_plain_argument")
    if blocking:
        template, unusable = None, ", ".join(blocking)

    if template:
        fields = {
            "run_id": run_id,
            "status": status,
            "label": label,
            "target": target,
            "sender": sender,
        }
        if reason_code:
            fields["reason_code"] = reason_code
        if reason_detail:
            fields["reason_detail"] = reason_detail
        # The run manifest records the CLI's actual artifact root, including a
        # custom save directory. The subprocess still signs from delivery_cwd.
        manifest = jobs._read_run_json_bounded(run_id) or {}
        artifact_root = manifest.get("artifact_root")
        notice_cwd = run_cwd or manifest.get("cwd")
        payload = build_terminal_notice_payload(
            run_id=run_id,
            status=status,
            reason_code=reason_code or None,
            label=label if isinstance(label, str) else None,
            sender=sender or None,
            cwd=notice_cwd if isinstance(notice_cwd, str) else None,
            output_dir=(
                artifact_root
                if isinstance(artifact_root, str) and os.path.isabs(artifact_root)
                else None
            ),
            correlation_id=_caller_correlation_id(job),
            extensions={
                **fields,
                "correlation": _notice_correlation(correlation),
                **(
                    {"resume_id": jobs._saved_agent_branch_id(run_id)}
                    if job and job.get("kind") == "agent"
                    else {}
                ),
            },
        )
        return _deliver(
            _substitute(template, fields),
            payload,
            _delivery_env(sender),
            program=program,
            cwd=delivery_cwd,
            timeout=timeout,
        )
    if unusable:
        # Configured but unusable — recorded as a failure, not silence.
        # ``command`` is None when configuration never yielded a program name.
        return {
            "attempted": False,
            "ok": False,
            "exit_code": None,
            "error": unusable,
            "command": program,
        }
    if asked:
        # The run named a recipient but nothing says how to reach it: a notice
        # nobody can receive must not read like one nobody wanted.
        return {
            "attempted": False,
            "ok": False,
            "exit_code": None,
            "error": "no_delivery_command",
            "command": None,
        }
    return {"attempted": False}  # asked for nothing — not a failure


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lionhub.serve.mcp._notify_hook")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--status", default="completed")
    ap.add_argument("--target", default=None, help="value for the {target} placeholder")
    ap.add_argument("--command", default=None, help="delivery argv override (JSON list)")
    ap.add_argument(
        "--sender",
        default=None,
        help="value for the {sender} placeholder: who the notice is from",
    )
    args = ap.parse_args(argv)

    reason_code = _terminal_reason_from_env()
    terminal = jobs.mark_terminal(args.run_id, args.status, reason_code=reason_code)
    if terminal.refused:
        # End not on disk — no notice sent, since it would assert a
        # completion the record contradicts; run stays non-terminal.
        _note_persistence_failure(args.run_id, "terminal status")
        return 1

    # Before the notice: the cause belongs to how the run ended, and a delivery
    # that hangs or fails must not be what decides whether the reason was kept.
    # Absent, unreadable and malformed all come back as None, and None leaves
    # the field off rather than writing a placeholder that reads like an answer.
    cause = read_terminal_cause(jobs.failure_cause_path(args.run_id))
    if cause is not None:
        jobs.record_failure_cause(args.run_id, cause)

    started = jobs.begin_notify_delivery(args.run_id)
    if started.refused:
        _note_persistence_failure(args.run_id, "delivery attempt")
        return 1

    outcome = deliver_terminal_notice(
        args.run_id,
        terminal.record,
        args.status,
        target=args.target,
        command=args.command,
        sender=args.sender,
        reason_code=(terminal.record or {}).get("reason_code") or reason_code,
        reason_detail=(terminal.record or {}).get("reason_detail") or (cause or {}).get("detail"),
        timeout=_supervised_delivery_timeout(),
        correlation=_terminal_correlation_from_env(),
    )
    recorded = jobs.record_notify_delivery(args.run_id, outcome)
    _note_delivery_in_console_log(args.run_id, outcome)
    if recorded.refused:
        # Notice was attempted, but its outcome couldn't be recorded.
        _note_persistence_failure(args.run_id, "delivery result")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
