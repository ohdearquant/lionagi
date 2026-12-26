# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li doctor` — environment/install preflight checks for the lionagi CLI."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from lionhub.serve.cli.registration import CliDeclaration, auto_register
from lionhub.serve.cli.studio_client import studio_request, with_unauthorized_hint

__all__ = (
    "add_doctor_subparser",
    "run_doctor",
    "collect_checks",
)

# ── check inputs ─────────────────────────────────────────────────────────────

# Subsystems whose import already exercises most of the dependency graph —
# an ImportError here surfaces the same root cause `li --version` hits.
_IMPORT_PROBES = (
    "lionagi",
    "lionagi.session.branch",
    "lionhub.serve.cli.main",
    "lionagi.service",
    "lionagi.operations",
)

# Small, explicit subset of pyproject.toml [project] dependencies whose
# import name differs enough from the package name to be worth spelling out.
_CORE_DEPS: dict[str, str] = {
    "pydantic": "pydantic",
    "httpx": "httpx",
    "sqlalchemy": "sqlalchemy",
    "aiosqlite": "aiosqlite",
    "psutil": "psutil",
}

# The readiness probe, not the composite health report. The report walks the
# recent session page, so its cost scales with stored message volume and it can
# outlast any timeout worth setting here — pointing this check at it made a
# daemon that was serving every other route read as unreachable.
_STUDIO_READINESS_URL_DEFAULT = "http://127.0.0.1:8765/api/admin/readiness"

_SYMBOLS = {"ok": "✓", "warn": "!", "fail": "✗", "unknown": "?"}

# Statuses that must not be read as a passing check. `unknown` is here because a
# check that could not be run has established nothing, and reporting it as a pass
# is the failure mode this file exists to prevent.
_NOT_PASSING = ("fail", "unknown")


def _result(status: str, detail: str) -> dict[str, str]:
    return {"status": status, "detail": detail}


def _looks_editable(location: str | None) -> bool:
    """True if *location* sits under a source tree with a pyproject.toml."""
    if not location:
        return False
    path = Path(location).resolve()
    for parent in (path, *path.parents):
        if (parent / "pyproject.toml").is_file():
            return True
    return False


def _check_version() -> dict[str, str]:
    try:
        import lionagi
        from lionagi.version import __version__
    except Exception as exc:  # noqa: BLE001 — report root cause, not just ImportError
        return _result("fail", f"could not import lionagi: {type(exc).__name__}: {exc}")
    location = getattr(lionagi, "__file__", None)
    detail = f"lionagi {__version__} at {location}"
    # Editability is informational only: wheel installs are intentionally
    # non-editable and perfectly healthy.
    if _looks_editable(location):
        detail += " (editable install)"
    return _result("ok", detail)


def _check_python() -> dict[str, str]:
    detail = f"Python {sys.version.split()[0]} — prefix {sys.prefix}"
    in_venv = sys.prefix != sys.base_prefix
    if not in_venv:
        return _result("warn", detail + " (not running inside a virtualenv)")
    return _result("ok", detail)


def _check_imports() -> dict[str, dict[str, str]]:
    results: dict[str, dict[str, str]] = {}
    for mod in _IMPORT_PROBES:
        try:
            importlib.import_module(mod)
        except Exception as exc:  # noqa: BLE001 — surface the actual broken link
            results[mod] = _result("fail", f"{type(exc).__name__}: {exc}")
        else:
            results[mod] = _result("ok", "import ok")
    return results


def _check_core_deps() -> dict[str, dict[str, str]]:
    results: dict[str, dict[str, str]] = {}
    for dep_name, import_name in _CORE_DEPS.items():
        try:
            importlib.import_module(import_name)
        except Exception as exc:  # noqa: BLE001
            results[dep_name] = _result("fail", f"{type(exc).__name__}: {exc}")
        else:
            results[dep_name] = _result("ok", "importable")
    return results


def _check_mcp_extra() -> dict[str, str]:
    try:
        importlib.import_module("fastmcp")
    except Exception as exc:  # noqa: BLE001 — report the cause of a broken install
        if isinstance(exc, ModuleNotFoundError) and exc.name == "fastmcp":
            return _result(
                "warn",
                'fastmcp is missing. Install the MCP extra with pip install "lionagi[mcp]"',
            )
        return _result("fail", f"{type(exc).__name__}: {exc}")
    return _result("ok", "fastmcp importable")


def _readiness_verdict(target: str, body: bytes) -> dict[str, str]:
    """Turn a readiness response body into a check result.

    Kept separate from the request so the mapping can be exercised without a
    server, and because the probe distinguishes three states on purpose:
    collapsing them into one boolean is what let a stalled daemon keep
    reporting itself healthy.
    """
    try:
        payload = json.loads(body)
        state = payload["status"]
    except Exception as exc:  # noqa: BLE001 — malformed body, wrong endpoint, no status key
        return _result(
            "unknown",
            f"Studio daemon answered at {target} but its readiness verdict could not "
            f"be read ({type(exc).__name__}: {exc}) — treat the daemon as unverified.",
        )

    detail = payload.get("detail") or ""
    scheduler_health = payload.get("scheduler")
    scheduler_not_ready = (
        isinstance(scheduler_health, dict) and scheduler_health.get("ready") is False
    )
    if state == "healthy" or (state == "unhealthy" and scheduler_not_ready):
        # The store answering says nothing about whether the scheduler is firing; a
        # daemon whose scheduler stopped advancing still answers every store read.
        # A current daemon reports that as "unhealthy" beside the scheduler field; an
        # older one says "healthy", and one too old to report the field is read as before.
        if scheduler_not_ready:
            return _result(
                "warn",
                f"Studio daemon is up at {target} and its store answers, but its scheduler "
                f"is {scheduler_health.get('status')} ({scheduler_health.get('detail')}) — "
                "scheduled actions do not fire while it is not advancing.",
            )
        return _result("ok", f"Studio daemon ready at {target} ({detail})")
    if state in ("slow", "unavailable"):
        return _result(
            "warn",
            f"Studio daemon is up at {target} but its store is {state} ({detail}) — "
            "scheduled/agent-spawn actions that route through it will be affected.",
        )
    return _result(
        "unknown",
        f"Studio daemon at {target} reported an unrecognised readiness status {state!r}.",
    )


def _check_studio_daemon(url: str | None = None, timeout: float = 1.5) -> dict[str, str]:
    """Optional check — the Studio daemon is not required for `li agent`/`li o flow`.

    The verdict comes from the response body, not the status code: readiness
    answers 200 even when the store is unreachable, so a code-only check would
    report a daemon that cannot serve anything as healthy.
    """
    import urllib.error
    import urllib.request

    from lionagi.ln._ssrf import open_url

    target = url or _STUDIO_READINESS_URL_DEFAULT
    try:
        req = studio_request(target)
        with open_url(req, timeout=timeout) as resp:
            if resp.status != 200:
                return _result("warn", f"Studio daemon at {target} returned HTTP {resp.status}")
            body = resp.read()
    except urllib.error.HTTPError as exc:
        # The daemon answered, so it is reachable: report what it said.
        exc.close()
        return _result(
            "warn",
            with_unauthorized_hint(exc.code, f"Studio daemon at {target} returned HTTP {exc.code}"),
        )
    except Exception as exc:  # noqa: BLE001 — connection refused, timeout, DNS, etc.
        return _unreachable(target, exc)
    return _readiness_verdict(target, body)


def _unreachable(target: str, exc: BaseException) -> dict[str, str]:
    return _result(
        "warn",
        f"Studio daemon unreachable at {target} ({type(exc).__name__}: {exc}) — "
        "optional; scheduled/agent-spawn actions that route through it will fail "
        "until `li studio` is running.",
    )


def _check_lionagi_home(home: Path | None = None) -> dict[str, str]:
    from lionagi._paths import ensure_lionagi_dir

    supplied_home = home is not None
    if home is None:
        from lionagi._paths import LIONAGI_HOME

        home = LIONAGI_HOME
    if not supplied_home and not home.exists():
        return _result("warn", f"{home} does not exist; `li doctor` did not create it")
    runs_dir = home / "runs"
    try:
        ensure_lionagi_dir(runs_dir)
        probe = runs_dir / ".doctor-write-probe"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        return _result("fail", f"{home} not writable: {exc}")
    return _result("ok", f"{home} writable (runs/ dir ok)")


def _check_code_identity() -> dict[str, str]:
    """Fail when the code that answered is not the code the environment implies.

    An install can be healthy in every other respect and still be serving a tree
    that stopped tracking its upstream commits ago — the process loaded that tree
    once, at startup, and nothing since has told anyone. This is the check that
    tells them.
    """
    from lionhub.serve.diagnostics import code_identity

    try:
        identity = code_identity()
    except Exception as exc:  # noqa: BLE001 — an unanswerable check is unknown, not ok
        return _result("unknown", f"could not establish code identity: {type(exc).__name__}: {exc}")

    version = identity["version"]
    path = identity["package_path"]
    verbs = identity["verb_count"]
    where = f"lionagi {version} at {path}, {verbs} verbs registered"

    git = identity["git"]
    if git["status"] == "ok":
        position = git["commit_short"]
        if git["branch"]:
            position += f" on {git['branch']}"
        else:
            position += " (detached)"
        if git.get("dirty"):
            # A commit id next to a dirty tree reads as the whole story; it isn't.
            position += " with uncommitted changes"
        where += f", git {position}"
        # The position is the one read when this process started, not the tree's
        # position now, so it is quoted with the time it was true of.
        taken_at = identity.get("git_snapshot_taken_at")
        if taken_at:
            where += f" as read at {taken_at}"
    elif git["status"] == "not_a_git_checkout":
        where += ", not a git checkout"

    drift = identity["drift"]
    if drift["status"] == "drift":
        return _result("fail", f"{where} — " + "; ".join(drift["reasons"]))
    if drift["status"] == "unknown":
        return _result("unknown", f"{where} — " + "; ".join(drift["unknown"]))
    return _result("ok", where)


def _hook_trust_result(report: Any) -> dict[str, str]:
    """One codex home's hooks as a check result: a hook codex will not run warns, and a
    hooks file codex cannot read leaves the check unknown."""
    home = report.codex_home
    if report.problems:
        return _result("unknown", f"{home}: " + "; ".join(report.problems))
    if not report.hooks:
        return _result("ok", f"{home}: no hooks declared in hooks.json or config.toml")
    counts = Counter(hook.status for hook in report.hooks)
    summary = (
        f"{len(report.hooks)} hooks declared ("
        + ", ".join(f"{count} {status}" for status, count in sorted(counts.items()))
        + ")"
    )
    refused = report.refused()
    if not refused:
        return _result("ok", f"{home}: {summary}")
    return _result(
        "warn",
        f"{home}: {summary}; codex will not run, or this check cannot show it will run: "
        + "; ".join(f"{hook.hook.name} ({hook.status})" for hook in refused),
    )


def _check_codex_hooks(environ: Mapping[str, str] | None = None) -> dict[str, dict[str, str]]:
    """Whether codex will run the hooks each codex home declares: the home this process's
    environment names, and each codex subscription account's home.

    Codex trusts a hook per home (its trust record names the declaring file's path), so a hook
    trusted for one home is skipped without a word under another.
    """
    from lionagi._errors import ConfigurationError
    from lionhub.agent.subscription_accounts import SubscriptionAccountError, list_accounts
    from lionhub.providers.openai._codex_hook_trust import hook_trust_for_env, hook_trust_report

    environ = os.environ if environ is None else environ
    results: dict[str, dict[str, str]] = {}
    try:
        results["codex_hooks"] = _hook_trust_result(hook_trust_for_env(environ))
    except ConfigurationError as exc:
        results["codex_hooks"] = _result("unknown", str(exc))
    try:
        accounts, unresolved = list_accounts(environ)
    except SubscriptionAccountError as exc:
        results["codex_hooks:accounts"] = _result(
            "unknown",
            f"the subscription accounts cannot be read, so their hooks are unchecked: {exc}",
        )
        return results
    for account in accounts:
        if account.provider == "codex":
            report = hook_trust_report(Path(account.location[0]))
            results[f"codex_hooks:account:{account.name}"] = _hook_trust_result(report)
    for provider, name in unresolved:
        if provider == "codex":
            results[f"codex_hooks:account:{name}"] = _result(
                "warn", f"the codex account {name!r} does not resolve, so its hooks are unchecked"
            )
    return results


def _check_codex_probe_record(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Whether the codex binary a launch would run has a probe record of the current format,
    and which launches a present record refuses, with the arms each lacks.

    While the child sandbox is on, a codex launch runs only on a binary whose record shows it
    enforces lionagi's permission profile, so a binary with no record of the format this
    release reads, or with an arm that did not pass, refuses launches at spawn. The record is
    read as a launch reads it; nothing is probed here. Like a launch, the lookup runs
    ``codex --version`` to name the record.
    """
    from lionagi._errors import ConfigurationError
    from lionhub.agent.child_sandbox import resolve_child_sandbox
    from lionhub.providers.openai import codex
    from lionhub.providers.openai._codex_permissions import PROBE_COMMAND, probe_record_report

    environ = os.environ if environ is None else environ
    if not codex.CODEX_CLI:
        return _result("ok", "codex is not installed, so no launch needs a probe record")
    try:
        enabled = resolve_child_sandbox(None).enabled
    except Exception as exc:  # noqa: BLE001 -- an unanswerable check is unknown, not ok
        reason = str(exc) if isinstance(exc, ConfigurationError) else f"{type(exc).__name__}: {exc}"
        return _result(
            "unknown",
            f"the child sandbox settings cannot be read, so whether a codex launch reads a "
            f"probe record is unknown: {reason}",
        )
    try:
        report = probe_record_report(codex.CODEX_CLI, environ)
    except Exception as exc:  # noqa: BLE001 -- an unanswerable check is unknown, not ok
        return _result(
            "unknown", f"the codex probe record could not be read: {type(exc).__name__}: {exc}"
        )
    off = (
        ""
        if enabled
        else "the child sandbox is switched off, so no codex launch reads this record now; "
    )
    others = "".join(
        f"; another record for this binary: {path} (format {fmt!r})"
        for path, fmt in report.other_records
    )
    if report.version is None:
        return _result("unknown" if enabled else "ok", f"{off}{report.problem}{others}")
    where = f"codex {report.version} at {report.binary}"
    if report.problem is not None:
        detail = f"{off}{where}: {report.problem}"
        if enabled:
            detail += f"; every codex launch is refused until `{PROBE_COMMAND}` writes one"
        return _result("warn" if enabled else "ok", detail + others)
    # An arm the probe could not measure on its host refuses nothing, and is named as unknown.
    unknown = (
        f"; not measured on this host, so unknown: {', '.join(report.unmeasured)}"
        if report.unmeasured
        else ""
    )
    if report.refused:
        refused = "; ".join(
            f"{launch} (did not pass: {', '.join(arms)})" for launch, arms in report.refused
        )
        admitted = (
            "; it admits " + "; ".join(report.admitted) if report.admitted else "; it admits none"
        )
        return _result(
            "warn" if enabled else "ok",
            f"{off}{where}: the record {report.path} refuses {refused}{admitted}{unknown}{others}",
        )
    return _result(
        "ok",
        f"{off}{where}: the record {report.path} admits every launch it is read against"
        f"{unknown}{others}",
    )


def collect_checks() -> dict[str, dict[str, str]]:
    """Run every check and return a flat name -> {status, detail} mapping."""
    checks: dict[str, dict[str, str]] = {}
    checks["lionagi_version"] = _check_version()
    checks["code_identity"] = _check_code_identity()
    checks["python"] = _check_python()
    for mod, result in _check_imports().items():
        checks[f"import:{mod}"] = result
    for dep, result in _check_core_deps().items():
        checks[f"dep:{dep}"] = result
    checks["extra:mcp"] = _check_mcp_extra()
    checks["studio_daemon"] = _check_studio_daemon()
    checks["lionagi_home"] = _check_lionagi_home()
    checks.update(_check_codex_hooks())
    checks["codex_probe_record"] = _check_codex_probe_record()
    return checks


async def _probe_anthropic_account(name: str):
    from lionagi.service.connections import compose_provider_catalog, match_endpoint
    from lionhub.providers import get_provider_manifest

    catalog = compose_provider_catalog(get_provider_manifest())
    endpoint = match_endpoint("anthropic", "messages", provider_catalog=catalog)
    return await endpoint.probe_blocked_account(name)


def _run_account_probe(name: str, *, json_output: bool) -> int:
    from lionagi.ln.concurrency import run_async
    from lionagi.service.accounts._types import AccountRoutingError

    try:
        result = run_async(_probe_anthropic_account(name))
    except AccountRoutingError as exc:
        # The message carries only the code and validated fields (account, reason).
        print(f"Account probe refused ({exc}).", file=sys.stderr)
        return 1

    fields = asdict(result)
    if json_output:
        print(json.dumps(fields, indent=2))
    else:
        for field, value in fields.items():
            print(f"{field}: {value}")
    return 0 if result.cleared else 1


def _describe_resolution(resolution: Any) -> str:
    if resolution is None:
        return "not resolved"
    if resolution.reason is not None:
        return f"rejected ({resolution.reason}); no notice is sent"
    handler = resolution.handler
    if handler is None:
        return "nothing configured; no notice is sent"
    if handler.argv is not None:
        return f"runs {json.dumps(list(handler.argv))}"
    return f"calls {handler.python_ref}"


def _run_notify_settings(project_dir: str | None, *, json_output: bool) -> int:
    """Print where notify.on_terminal comes from; 1 when a settings file cannot be read."""
    from lionhub.state.lifecycle.notify_settings import explain_notify_settings

    report = explain_notify_settings(project_dir)
    if json_output:
        print(json.dumps(asdict(report), indent=2, default=str))
        return 1 if report.error else 0
    exists = "exists" if report.global_file_exists else "absent"
    print(f"global settings: {report.global_file} ({exists})")
    if report.error is not None:
        print(f"error: {report.error}")
        return 1
    if report.search_root is None:
        print("project search root: none, so the search is unbounded")
    else:
        where = "inside it" if report.inside_search_root else "outside it, so no project settings"
        print(f"project search root: {report.search_root}, run directory {where}")
    project = report.project_file or "none found"
    if report.project_file_resolved is not None:
        project = f"{project} (a link to {report.project_file_resolved})"
    print(f"project settings: {project}")
    if report.on_terminal is None:
        print("notify.on_terminal: not set")
    else:
        print(f"notify.on_terminal: {json.dumps(report.on_terminal, default=str)}")
        for source in report.sources:
            print(f"  {source.part}: {source.file}")
    print(f"resolves to: {_describe_resolution(report.resolution)}")
    durable = report.durable
    if durable is not None:
        project = (
            f"declared, {_describe_resolution(durable.project_config)}"
            if durable.project_declared
            else "not declared"
        )
        print(
            f"durable mode: global {_describe_resolution(durable.global_config)}; "
            f"project subscription {project}"
        )
    for note in report.notes:
        print(f"note: {note}")
    return 0


def _run_child_env(provider: str, *, json_output: bool) -> int:
    """Print what ``child_env`` mode allow-list would change; 1 when that cannot be told."""
    from lionagi._errors import ConfigurationError
    from lionagi.settings import SettingsLocationError
    from lionhub.providers._child_env_preview import PROVIDERS, preview_child_env
    from lionhub.providers._child_environment import stop_words

    names = PROVIDERS if provider == "all" else (provider,)
    try:
        previews = [preview for name in names for preview in preview_child_env(name)]
    except (ConfigurationError, SettingsLocationError) as exc:
        print(f"child_env cannot be previewed: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps([asdict(preview) for preview in previews], indent=2))
        return 0
    print("What each launch would do under child_env mode allow-list (names only):")
    for preview in previews:
        login = ", ".join(preview.login) or "the login the program stored"
        print(f"\n{preview.provider}, {preview.launch}")
        for stop in preview.stops:
            print(f"  would not start: {stop_words(stop)}")
        if not preview.stops:
            print(f"  signs in with: {login}")
        reasons: dict[str, list[str]] = {}
        for name, reason in preview.left_out.items():
            reasons.setdefault(reason, []).append(name)
        for reason, left in reasons.items():
            print(f"  no longer passed, {reason}: {', '.join(left)}")
        if preview.withheld:
            print(f"  not passed in either mode: {', '.join(preview.withheld)}")
    return 0


def add_doctor_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register `li doctor` with argparse."""
    p = subparsers.add_parser(
        "doctor",
        help="Check the lionagi CLI environment/install for common failure modes.",
        description=(
            "Environment preflight: install location + editability, Python/venv, "
            "the import chain `li --version` traverses, core dependency "
            "importability, Studio daemon reachability, ~/.lionagi writability, codex hook "
            "trust, and the codex sandbox probe record a codex launch would read."
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON instead of plain text.",
    )
    p.add_argument(
        "--notify-settings",
        action="store_true",
        help=(
            "Name the settings files that supply the terminal callback (notify.on_terminal), "
            "part by part, and how it resolves, without running it. Runs instead of the "
            "ordinary environment checks."
        ),
    )
    p.add_argument(
        "--project-dir",
        metavar="DIR",
        default=None,
        help="With --notify-settings: the run directory to read from (default: this one).",
    )
    p.add_argument(
        "--child-env",
        metavar="PROVIDER",
        nargs="?",
        const="all",
        choices=("all", "antigravity", "claude_code", "codex", "pi"),
        help=(
            "Name the environment variables an agent of PROVIDER (antigravity, claude_code, codex, "
            "pi; default: all) would no longer be handed under child_env mode allow-list, and the "
            "launches that mode would stop. Starts no agent and shows no value. Runs instead of "
            "the ordinary environment checks."
        ),
    )
    p.add_argument(
        "--probe-anthropic-account",
        metavar="NAME",
        help=(
            "Send one billed request on a named account blocked for low credit or its spend "
            "limit. Lift its block only on a 2xx response. Runs instead of the ordinary "
            "environment checks, and only from an interactive terminal."
        ),
    )


@auto_register(
    area="doctor", cli=CliDeclaration(seed="doctor", parser_factory=add_doctor_subparser)
)
def run_doctor(args: argparse.Namespace) -> int:
    if getattr(args, "notify_settings", False):
        return _run_notify_settings(
            getattr(args, "project_dir", None), json_output=getattr(args, "json", False)
        )
    child_env = getattr(args, "child_env", None)
    if child_env is not None:
        return _run_child_env(child_env, json_output=getattr(args, "json", False))
    account = getattr(args, "probe_anthropic_account", None)
    if account is not None:
        # The probe spends a billed request and may lift a block, so it is an
        # operator action: refuse it when no one is at a terminal, as from an
        # agent's shell or an MCP server.
        if not sys.stdin.isatty():
            print(
                "The account probe sends a billed request and runs only from an "
                "interactive terminal.",
                file=sys.stderr,
            )
            return 2
        return _run_account_probe(account, json_output=getattr(args, "json", False))
    checks = collect_checks()
    if getattr(args, "json", False):
        print(json.dumps(checks, indent=2))
    else:
        for name, result in checks.items():
            symbol = _SYMBOLS.get(result["status"], "?")
            print(f"{symbol} {name}: {result['detail']}")
    if any(result["status"] in _NOT_PASSING for result in checks.values()):
        return 1
    return 0
