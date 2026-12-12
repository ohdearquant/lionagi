# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``li hooks run`` (ADR-0048 Amendment 3): the command a Claude Code or Codex session
names as its hook command, which runs lionagi's ``hooks_external`` entries and answers once."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from lionagi._lionagi_dir_trust import GATE_ENV_VAR
from lionhub.agent.settings import parse_external_hooks
from lionhub.hooks import dispatch as dispatch_module
from lionhub.hooks.dispatch import (
    FAIL_OPEN_ENV,
    NESTED_ENV,
    DispatchResult,
    dispatch,
    is_dispatcher_command,
    project_settings_record,
    run_hooks_dispatch,
)
from lionhub.hooks.external import ExternalHookConfigError


class Env:
    """A lionagi home, a project directory and hook scripts, all under one temporary root."""

    def __init__(self, root: Path, home: Path, project: Path) -> None:
        self.root = root
        self.home = home
        self.project = project
        self.last_bytes = b""
        self._scripts = 0

    def path(self, name: str) -> Path:
        return self.root / name

    def script(self, body: str) -> list[str]:
        """A hook script that is its own program, so an entry's label names it."""
        self._scripts += 1
        path = self.root / f"hook_{self._scripts}.py"
        path.write_text(
            f"#!{sys.executable}\nimport json, os, sys\nraw = sys.stdin.buffer.read()\n" + body
        )
        path.chmod(0o755)
        return [str(path)]

    def settings(self, hooks_external: dict[str, Any], **extra: Any) -> None:
        data = {"hooks_external": hooks_external, **extra}
        (self.home / "settings.yaml").write_text(yaml.safe_dump(data))

    def project_settings(self, hooks_external: dict[str, Any]) -> Path:
        path = self.project / ".lionagi" / "settings.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(yaml.safe_dump({"hooks_external": hooks_external}))
        return path

    def run(
        self,
        event: str,
        envelope: dict[str, Any] | None = None,
        *,
        harness: str = "claude",
        deadline: float = 20.0,
    ) -> DispatchResult:
        full = {"session_id": "session-1", "cwd": str(self.project), "hook_event_name": event}
        full.update(envelope or {})
        self.last_bytes = json.dumps(full).encode()
        return dispatch(
            event=event, harness=harness, envelope_bytes=self.last_bytes, deadline=deadline
        )


def hook(command: list[str], **spec: Any) -> dict[str, Any]:
    return {"command": command, **spec}


def group(*hooks: dict[str, Any], matcher: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"hooks": list(hooks)}
    if matcher is not None:
        entry["matcher"] = matcher
    return entry


def answer(result: DispatchResult) -> dict[str, Any]:
    return json.loads(result.stdout)


def permission(decision: str, reason: str = "", updated: Any = None) -> str:
    specific: dict[str, Any] = {"hookEventName": "PreToolUse", "permissionDecision": decision}
    if reason:
        specific["permissionDecisionReason"] = reason
    if updated is not None:
        specific["updatedInput"] = updated
    return f"print(json.dumps({{'hookSpecificOutput': {specific!r}}}))\n"


def touch(path: Path) -> str:
    return f"open({str(path)!r}, 'a').close()\n"


def log_window(path: Path) -> str:
    return (
        f"open({str(path)!r}, 'a').write(' '.join([os.environ['LIONAGI_HOOK_HARNESS'], "
        "os.environ['LIONAGI_HOOK_WINDOW'], os.environ['LIONAGI_HOOK_FIRST_IN_WINDOW']]) + '\\n')\n"
    )


TOOL = {"tool_name": "Bash", "tool_input": {"command": "ls"}}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    home = tmp_path / "home" / ".lionagi"
    home.mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(home))
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(tmp_path))
    monkeypatch.delenv(FAIL_OPEN_ENV, raising=False)
    monkeypatch.delenv(NESTED_ENV, raising=False)
    monkeypatch.delenv(GATE_ENV_VAR, raising=False)
    return Env(tmp_path, home, project)


# --- Answers and merge order ---------------------------------------------------------------


def test_no_entries_answers_nothing(env: Env) -> None:
    env.settings({})
    assert env.run("PreToolUse", TOOL) == DispatchResult(0, "", "")


def test_allow_carries_the_last_updated_input_and_later_entries_see_it(env: Env) -> None:
    seen = env.path("seen.json")
    first = env.script(permission("allow", "one", {"command": "ls -l"}))
    second = env.script(
        f"open({str(seen)!r}, 'wb').write(raw)\n"
        + permission("allow", "two", {"command": "ls -la"})
    )
    env.settings({"PreToolUse": [group(hook(first), hook(second))]})

    result = env.run("PreToolUse", TOOL)

    assert result.exit_code == 0
    received = json.loads(seen.read_bytes())
    assert received["tool_input"] == {"command": "ls -l"}
    assert received["session_id"] == "session-1"
    assert received["tool_name"] == "Bash"
    specific = answer(result)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "allow"
    assert specific["updatedInput"] == {"command": "ls -la"}
    assert specific["permissionDecisionReason"] == "one; two"


def test_first_entry_receives_the_envelope_bytes_as_they_arrived(env: Env) -> None:
    seen = env.path("seen.bin")
    entry = env.script(f"open({str(seen)!r}, 'wb').write(raw)\n")
    env.settings({"Stop": [group(hook(entry, direction="harness"))]})

    env.run("Stop", {"stop_hook_active": True})

    assert seen.read_bytes() == env.last_bytes
    assert json.loads(seen.read_bytes())["stop_hook_active"] is True


def test_deny_ends_the_chain_and_is_relayed_unchanged(env: Env) -> None:
    marker = env.path("second-ran")
    first = env.script(permission("deny", "not here"))
    second = env.script(touch(marker))
    env.settings({"PreToolUse": [group(hook(first), hook(second))]})

    result = env.run("PreToolUse", TOOL)

    assert result.exit_code == 0
    assert answer(result) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "not here",
        }
    }
    assert not marker.exists()


def test_exit_2_is_relayed_with_its_stderr(env: Env) -> None:
    marker = env.path("second-ran")
    first = env.script("sys.stderr.write('tests are red\\n')\nsys.exit(2)\n")
    second = env.script(touch(marker))
    env.settings(
        {"Stop": [group(hook(first, direction="harness"), hook(second, direction="harness"))]}
    )

    result = env.run("Stop")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.endswith("tests are red\n")
    assert not marker.exists()


def test_decision_block_and_continue_false_are_relayed(env: Env) -> None:
    block = env.script("print(json.dumps({'decision': 'block', 'reason': 'keep going'}))\n")
    env.settings({"Stop": [group(hook(block, direction="harness"))]})
    result = env.run("Stop")
    assert (result.exit_code, answer(result)) == (0, {"decision": "block", "reason": "keep going"})

    halt = env.script("print(json.dumps({'continue': False, 'stopReason': 'halt'}))\n")
    env.settings({"PostToolUse": [group(hook(halt))]})
    result = env.run("PostToolUse", TOOL)
    assert answer(result) == {"continue": False, "stopReason": "halt"}


def test_ask_outranks_allow(env: Env) -> None:
    allow = env.script(permission("allow", "fine", {"command": "ls -l"}))
    ask = env.script(permission("ask", "check with a person"))
    env.settings({"PreToolUse": [group(hook(allow), hook(ask))]})

    specific = answer(env.run("PreToolUse", TOOL))["hookSpecificOutput"]

    assert specific["permissionDecision"] == "ask"
    assert specific["permissionDecisionReason"] == "check with a person"
    assert "updatedInput" not in specific


def test_global_entries_run_before_project_entries(env: Env) -> None:
    log = env.path("order.log")
    global_entry = env.script(f"open({str(log)!r}, 'a').write('g')\n")
    project_entry = env.script(f"open({str(log)!r}, 'a').write('p')\n")
    path = env.project_settings({"UserPromptSubmit": [group(hook(project_entry))]})
    env.settings(
        {"UserPromptSubmit": [group(hook(global_entry))]},
        trusted_hook_settings=[project_settings_record(path)],
    )

    env.run("UserPromptSubmit", {"prompt": "hi"})

    assert log.read_text() == "gp"


def test_matcher_is_read_against_the_events_subject(env: Env) -> None:
    marker = env.path("ran")
    entry = env.script(touch(marker))
    env.settings({"SessionStart": [group(hook(entry), matcher="compact")]})

    env.run("SessionStart", {"source": "startup"})
    assert not marker.exists()
    env.run("SessionStart", {"source": "compact"})
    assert marker.exists()


def test_tool_matcher_reads_the_tool_name(env: Env) -> None:
    marker = env.path("ran")
    entry = env.script(touch(marker))
    env.settings({"PreToolUse": [group(hook(entry), matcher="Write|Edit")]})

    env.run("PreToolUse", TOOL)
    assert not marker.exists()
    env.run("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
    assert marker.exists()


def test_plain_stdout_is_context_on_session_start_and_ignored_elsewhere(env: Env) -> None:
    alpha = env.script("print('alpha')\n")
    beta = env.script("print('beta')\n")
    env.settings(
        {"SessionStart": [group(hook(alpha), hook(beta))], "PostToolUse": [group(hook(alpha))]}
    )

    specific = answer(env.run("SessionStart", {"source": "startup"}))["hookSpecificOutput"]
    assert specific == {"hookEventName": "SessionStart", "additionalContext": "alpha\nbeta"}
    assert env.run("PostToolUse", TOOL).stdout == ""


def test_context_past_the_cap_drops_whole_contributions_and_names_them(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dispatch_module, "_CONTEXT_CAP_BYTES", 8)
    short = env.script("print('aaaa')\n")
    long = env.script("print('bbbbbbbbbbbb')\n")
    env.settings({"UserPromptSubmit": [group(hook(short), hook(long))]})

    context = answer(env.run("UserPromptSubmit", {"prompt": "x"}))["hookSpecificOutput"][
        "additionalContext"
    ]

    assert context.startswith("aaaa\n")
    assert "bbbb" not in context
    assert "hook_2.py" in context


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize(
    "event",
    [
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PermissionRequest",
        "PreCompact",
        "Notification",
        "Stop",
        "SubagentStop",
        "SessionEnd",
    ],
)
def test_dispatcher_context_reply_preserves_global_then_project_order(
    env: Env,
    event: str,
    harness: str,
) -> None:
    # Exercise the dispatcher reply only. The harness may ignore an event or its output.
    def context(text: str) -> dict[str, Any]:
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}

    first = hook(env.script(_reply(context("global"))), direction="harness")
    plain = hook(env.script("print('plain')\n"), direction="harness")
    last = hook(env.script(_reply(context("project"))), direction="harness")
    settings = env.project_settings({event: [group(last)]})
    env.settings(
        {event: [group(first, plain)]}, trusted_hook_settings=[project_settings_record(settings)]
    )
    packet = json.dumps({"cwd": str(env.project), "hook_event_name": event}).encode()
    joined = (
        "global\nplain\nproject"
        if event in ("SessionStart", "UserPromptSubmit")
        else "global\nproject"
    )
    assert _call([event, "--harness", harness], packet) == (
        0,
        json.dumps(context(joined)) + "\n",
        "",
    )


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize(("cap", "overflow"), [(6, "b"), (8, "excess")])
def test_context_cap_counts_utf8_and_separator_then_drops_the_whole_tail(
    env: Env, monkeypatch: pytest.MonkeyPatch, harness: str, cap: int, overflow: str
) -> None:
    assert dispatch_module._CONTEXT_CAP_BYTES == 256 * 1024
    monkeypatch.setattr(dispatch_module, "_CONTEXT_CAP_BYTES", cap)
    entries = [
        hook(
            env.script(_reply({"hookSpecificOutput": {"additionalContext": text}})),
            direction="harness",
        )
        for text in ("éé", "a", overflow, "c")
    ]
    env.settings({"Stop": [group(*entries)]})
    result = env.run("Stop", {"stop_hook_active": False}, harness=harness)
    expected = (
        "éé\na\n[lionagi hooks: the context of Stop entry 'hook_3.py' (matcher '*'), "
        "Stop entry 'hook_4.py' (matcher '*') was left out: the joined context is "
        f"capped at {cap} bytes]"
    )
    assert result.exit_code == 0 and result.stderr == ""
    assert answer(result) == {
        "hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": expected}
    }


def test_system_messages_join_and_suppress_output_is_any(env: Env) -> None:
    one = env.script("print(json.dumps({'systemMessage': 'one', 'suppressOutput': True}))\n")
    two = env.script("print(json.dumps({'systemMessage': 'two'}))\n")
    env.settings({"PostToolUse": [group(hook(one), hook(two))]})

    assert answer(env.run("PostToolUse", TOOL)) == {
        "systemMessage": "one\ntwo",
        "suppressOutput": True,
    }


def test_a_decision_outside_the_vocabulary_is_a_refusal(env: Env) -> None:
    odd = env.script(permission("maybe"))
    env.settings({"PreToolUse": [group(hook(odd))]})
    specific = answer(env.run("PreToolUse", TOOL))["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert "'maybe'" in specific["permissionDecisionReason"]

    sure = env.script("print(json.dumps({'decision': 'sure'}))\n")
    env.settings({"Stop": [group(hook(sure, direction="harness"))]})
    result = env.run("Stop")
    assert result.exit_code == 2
    assert "'sure'" in result.stderr


def behavior(choice: str) -> str:
    specific = {"hookEventName": "PermissionRequest", "decision": {"behavior": choice}}
    return f"print(json.dumps({{'hookSpecificOutput': {specific!r}}}))\n"


def test_a_permission_request_deny_ends_the_chain_and_an_allow_is_answered(env: Env) -> None:
    marker = env.path("second-ran")
    deny = env.script(behavior("deny"))
    second = env.script(touch(marker))
    env.settings(
        {
            "PermissionRequest": [
                group(hook(deny, direction="harness"), hook(second, direction="harness"))
            ]
        }
    )
    result = env.run("PermissionRequest", TOOL)
    assert (result.exit_code, answer(result)) == (
        0,
        {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "deny"},
            }
        },
    )
    assert not marker.exists()

    allow = env.script(behavior("allow"))
    env.settings({"PermissionRequest": [group(hook(allow, direction="harness"))]})
    result = env.run("PermissionRequest", TOOL)
    assert (result.exit_code, answer(result)) == (
        0,
        {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "allow"},
            }
        },
    )

    odd = env.script(behavior("maybe"))
    env.settings({"PermissionRequest": [group(hook(odd, direction="harness"))]})
    result = env.run("PermissionRequest", TOOL)
    assert result.exit_code == 0 and result.stderr == ""
    decision = answer(result)["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "deny"
    assert "maybe" not in result.stdout
    assert "invalid PermissionRequest decision" in decision["message"]


def test_the_permission_request_shape_on_another_event_ends_nothing(env: Env) -> None:
    marker = env.path("third-ran")
    deny = env.script(behavior("deny"))
    odd = env.script(behavior("maybe"))
    third = env.script(touch(marker))
    env.settings({"PreToolUse": [group(hook(deny), hook(odd), hook(third))]})
    result = env.run("PreToolUse", TOOL)
    assert result.exit_code == 0
    assert "permissionDecision" not in result.stdout
    assert marker.exists()


def test_a_permission_request_allow_keeps_an_earlier_allows_updated_input(env: Env) -> None:
    rewrite = env.script(
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PermissionRequest', "
        "'decision': {'behavior': 'allow', 'updatedInput': {'path': 'kept'}}}}))\n"
    )
    plain = env.script(behavior("allow"))
    env.settings(
        {
            "PermissionRequest": [
                group(hook(rewrite, direction="harness"), hook(plain, direction="harness"))
            ]
        }
    )
    specific = answer(env.run("PermissionRequest", TOOL))["hookSpecificOutput"]
    assert specific["decision"] == {"behavior": "allow", "updatedInput": {"path": "kept"}}


def _request(choice: Any, **specific: Any) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": choice,
            **specific,
        }
    }


def _reply(packet: dict[str, Any]) -> str:
    return f"print(json.dumps({packet!r}))\n"


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_request_allow_survives_a_later_entry_without_a_decision(env: Env, harness: str) -> None:
    allow = hook(env.script(behavior("allow")), direction="harness")
    silent = hook(env.script("print('no opinion')\n"), direction="harness")
    env.settings({"PermissionRequest": [group(allow, silent)]})
    result = env.run("PermissionRequest", TOOL, harness=harness)
    assert (result.exit_code, answer(result), result.stderr) == (
        0,
        _request({"behavior": "allow"}),
        "",
    )


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_missing_request_decision_leaves_the_choice_to_the_harness(env: Env, harness: str) -> None:
    entry = env.script(_reply({"hookSpecificOutput": {"hookEventName": "PermissionRequest"}}))
    env.settings({"PermissionRequest": [group(hook(entry, direction="harness"))]})
    assert env.run("PermissionRequest", TOOL, harness=harness) == DispatchResult(0, "", "")


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("exit_code", [0, 2])
def test_request_deny_keeps_only_the_supported_fields(
    env: Env,
    harness: str,
    exit_code: int,
) -> None:
    deny = {"behavior": "deny", "message": "declined", "interrupt": False, "extra": "private"}
    response = {**_request(deny), "systemMessage": "private", "continue": False}
    marker = env.path("not-run")
    scripts = [
        _reply(_request({"behavior": "allow", "updatedInput": {"secret": "private"}}))
        if harness == "claude"
        else behavior("allow"),
        _reply(response) + f"sys.stderr.write('private')\nsys.exit({exit_code})\n",
        touch(marker) + behavior("allow"),
    ]
    env.settings(
        {"PermissionRequest": [group(*(hook(env.script(s), direction="harness") for s in scripts))]}
    )
    result = env.run("PermissionRequest", TOOL, harness=harness)
    expected: dict[str, Any] = {"behavior": "deny", "message": "declined"}
    if harness == "claude":
        expected["interrupt"] = False
    assert (result.exit_code, answer(result), result.stderr) == (0, _request(expected), "")
    assert not marker.exists()


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_request_deny_does_not_depend_on_optional_fields(env: Env, harness: str) -> None:
    deny = {"behavior": "deny", "message": ["private"], "interrupt": 1, "updatedInput": {}}
    entry = env.script(_reply(_request(deny)))
    env.settings({"PermissionRequest": [group(hook(entry, direction="harness"))]})
    result = env.run("PermissionRequest", TOOL, harness=harness)
    assert (result.exit_code, answer(result), result.stderr) == (
        0,
        _request({"behavior": "deny"}),
        "",
    )


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize(
    ("response", "code"),
    [
        (_request(None), 0),
        (_request("private"), 0),
        (_request({"behavior": ["private"]}), 0),
        (_request({"behavior": "allow", "extra": "private"}), 0),
        (_request({"behavior": "allow", "updatedInput": ["private"]}), 0),
        (_request({"behavior": "allow"}, hookEventName="private"), 0),
        (_request({"behavior": "allow"}, updatedInput={}), 0),
        ({"updatedPermissions": [], **_request({"behavior": "allow"})}, 0),
        (_request({"behavior": "allow"}, permissionDecision="deny"), 0),
        (_request({"behavior": "allow"}, permissionDecision="allow"), 0),
        ({"hookSpecificOutput": "private"}, 0),
        ({"decision": "private", **_request({"behavior": "allow"})}, 0),
        ({"decision": "block", **_request({"behavior": "allow"})}, 0),
        ({"continue": False, **_request({"behavior": "allow"})}, 0),
        (_request({"behavior": "allow"}), 2),
        (_request({"behavior": "allow"}), 3),
    ],
)
def test_request_refusal_discards_an_allow_and_stops_before_the_next_entry(
    env: Env, harness: str, response: dict[str, Any], code: int
) -> None:
    marker = env.path("not-run")
    previous = hook(env.script(behavior("allow")), direction="harness")
    middle = env.script(_reply(response) + f"sys.stderr.write('private')\nsys.exit({code})\n")
    entry = hook(
        [*middle, "private"], direction="harness", on_failure="block" if code == 3 else "allow"
    )
    last = hook(env.script(touch(marker) + behavior("allow")), direction="harness")
    env.settings({"PermissionRequest": [group(previous, entry, last)]})
    result = env.run("PermissionRequest", TOOL, harness=harness)
    assert result.exit_code == 0 and result.stderr == ""
    message = answer(result)["hookSpecificOutput"]["decision"]["message"]
    assert answer(result) == _request({"behavior": "deny", "message": message})
    assert "hook_2.py" in message and "private" not in message
    assert not marker.exists()


_RULE = {
    "type": "addRules",
    "destination": "session",
    "behavior": "ask",
    "rules": [{"toolName": "Read"}, {"toolName": "Write", "ruleContent": "docs/*"}],
}
_MODE = {"type": "setMode", "destination": "session", "mode": "plan"}
_DIRS = {"type": "addDirectories", "destination": "session", "directories": ["docs"]}


@pytest.mark.parametrize("edit", [{"updatedInput": {}}, {"updatedPermissions": [_MODE]}])
def test_codex_request_allow_cannot_drop_an_edit(env: Env, edit: dict[str, Any]) -> None:
    entry = env.script(_reply(_request({"behavior": "allow", **edit})))
    env.settings({"PermissionRequest": [group(hook(entry, direction="harness"))]})
    result = env.run("PermissionRequest", TOOL, harness="codex")
    assert result.exit_code == 0
    assert answer(result)["hookSpecificOutput"]["decision"]["behavior"] == "deny"


@pytest.mark.parametrize(
    "changes",
    [
        None,
        "private",
        [None],
        [_MODE, {"type": "unknown"}],
        [{**_MODE, "mode": "private"}],
        [{**_MODE, "destination": "private"}],
        [{**_MODE, "type": []}],
        [{**_MODE, "extra": "private"}],
        [{"type": "setMode", "mode": "plan"}],
        [{**_RULE, "behavior": "private"}],
        [{**_RULE, "rules": "private"}],
        [{**_RULE, "rules": [{}]}],
        [{**_RULE, "rules": [{"toolName": 1}]}],
        [{**_RULE, "rules": [{"toolName": "Read", "ruleContent": None}]}],
        [{**_RULE, "rules": [{"toolName": "Read", "extra": "private"}]}],
        [{**_DIRS, "directories": "private"}],
        [{**_DIRS, "directories": [None]}],
    ],
)
def test_invalid_permission_update_rejects_the_entire_grant(env: Env, changes: Any) -> None:
    grant = {"behavior": "allow", "updatedInput": {}, "updatedPermissions": changes}
    env.settings(
        {
            "PermissionRequest": [
                group(hook(env.script(_reply(_request(grant))), direction="harness"))
            ]
        }
    )
    result = env.run("PermissionRequest", TOOL)
    assert result.exit_code == 0 and result.stderr == ""
    assert answer(result)["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert "private" not in result.stdout


@pytest.mark.parametrize("last", [None, [], [_MODE]])
def test_request_replaces_input_but_only_the_last_allow_can_set_permissions(
    env: Env,
    last: list[dict[str, Any]] | None,
) -> None:
    first = _request(
        {"behavior": "allow", "updatedInput": {"path": "one"}, "updatedPermissions": [_RULE]}
    )
    second = _request({"behavior": "allow", "updatedInput": {}})
    grant: dict[str, Any] = {"behavior": "allow"}
    if last is not None:
        grant["updatedPermissions"] = last
    scripts = [
        _reply(first),
        "assert json.loads(raw)['tool_input'] == {'path': 'one'}\n" + _reply(second),
        "assert json.loads(raw)['tool_input'] == {}\n" + _reply(_request(grant)),
        "assert json.loads(raw)['tool_input'] == {}\n" + _reply({}),
    ]
    env.settings(
        {
            "PermissionRequest": [
                group(
                    *(hook(env.script(s), direction="harness", on_failure="block") for s in scripts)
                )
            ]
        }
    )
    result = env.run("PermissionRequest", TOOL)
    assert (result.exit_code, answer(result), result.stderr) == (
        0,
        _request({**grant, "updatedInput": {}}),
        "",
    )


def test_claude_request_passes_complete_permission_operations_unchanged(env: Env) -> None:
    changes = [
        _RULE,
        {**_RULE, "type": "replaceRules", "destination": "userSettings", "behavior": "deny"},
        {**_RULE, "type": "removeRules", "destination": "localSettings", "behavior": "allow"},
        _DIRS,
        {**_DIRS, "type": "removeDirectories", "destination": "projectSettings"},
        _MODE,
    ]
    reply = _request({"behavior": "allow", "updatedPermissions": changes})
    entry = env.script(_reply(reply))
    env.settings({"PermissionRequest": [group(hook(entry, direction="harness"))]})
    result = env.run("PermissionRequest", TOOL)
    assert (result.exit_code, answer(result), result.stderr) == (0, reply, "")


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("policy", ["allow", "block"])
@pytest.mark.parametrize("fail_open", [False, True])
@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("expired", [False, True])
def test_unapproved_imported_permission_guard_refuses_even_after_an_allow(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    policy: str,
    fail_open: bool,
    project: bool,
    changed: bool,
    expired: bool,
) -> None:
    from types import SimpleNamespace

    from lionhub.hooks.external import compute_trust_record

    before, forbidden, after = (env.path(name) for name in ("first", "guard", "last"))
    first = hook(env.script(touch(before) + behavior("allow")), direction="harness")
    command = [*env.script(touch(forbidden) + behavior("allow")), "argument-marker"]
    records = []
    if changed:
        records.append(compute_trust_record(command, str(env.project)))
        path = Path(command[0])
        path.write_bytes(path.read_bytes() + b"# changed-file-marker\n")
    guard = hook(command, direction="harness", source=f"imported:{harness}", on_failure=policy)
    last = hook(env.script(touch(after) + behavior("allow")), direction="harness")
    groups = [group(guard, matcher="Bash"), group(last)]
    if project:
        settings = env.project_settings({"PermissionRequest": groups})
        env.settings(
            {"PermissionRequest": [group(first)]},
            trusted_hook_commands=records,
            trusted_hook_settings=[project_settings_record(settings)],
        )
    else:
        env.settings({"PermissionRequest": [group(first), *groups]}, trusted_hook_commands=records)
    if fail_open:
        monkeypatch.setenv(FAIL_OPEN_ENV, "1")
    if expired:
        # The first answer exhausts the deadline. Keep the event loop's clock untouched.
        monkeypatch.setattr(
            dispatch_module,
            "time",
            SimpleNamespace(monotonic=lambda: 30.0 if before.exists() else 0.0),
        )
    result = env.run(
        "PermissionRequest",
        {**TOOL, "session_id": None, "private": "input-marker"},
        harness=harness,
    )
    why = (
        "it resolves to a different executable than the one approved"
        if changed
        else "it is untrusted"
    )
    message = (
        "lionagi hooks: PermissionRequest entry 'hook_2.py' (matcher 'Bash') was not run: "
        f"{why}; run `li hooks trust` to approve it"
    )
    assert (result.exit_code, answer(result), result.stderr) == (
        0,
        _request({"behavior": "deny", "message": message}),
        "",
    )
    assert before.exists() and not forbidden.exists() and not after.exists()


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("case", ["unmatched", "unapproved-project", "approved", "advisory"])
def test_permission_guard_needs_an_admitted_layer_and_a_matching_event(
    env: Env,
    harness: str,
    case: str,
) -> None:
    from lionhub.hooks.external import compute_trust_record

    marker = env.path("guard")
    command = env.script(touch(marker) + behavior("allow"))
    guard = hook(command, source=f"imported:{harness}", direction="harness", on_failure="block")
    groups = [group(guard, matcher="Read" if case == "unmatched" else "Bash")]
    event = "PostToolUse" if case == "advisory" else "PermissionRequest"
    if case == "unapproved-project":
        env.project_settings({event: groups})
        env.settings({})
    else:
        records = [compute_trust_record(command, str(env.project))] if case == "approved" else []
        env.settings({event: groups}, trusted_hook_commands=records)

    result = env.run(event, TOOL, harness=harness)
    assert result.exit_code == 0
    assert marker.exists() == (case == "approved")
    if case == "approved":
        assert answer(result) == _request({"behavior": "allow"})
    else:
        assert result.stdout == ""
    if case == "advisory":
        assert "was not run: it is untrusted" in result.stderr
    elif case == "unapproved-project":
        assert result.stderr.count("left out") == 1
    else:
        assert result.stderr == ""


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("fail_open", [False, True])
def test_permission_request_dispatch_failure_remains_exit_one(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    fail_open: bool,
) -> None:
    if fail_open:
        monkeypatch.setenv(FAIL_OPEN_ENV, "1")
    result = dispatch(event="PermissionRequest", harness=harness, envelope_bytes=b"[]")
    assert (result.exit_code, result.stdout) == (1, "")
    assert "the dispatch failed" in result.stderr


# --- Failure ----------------------------------------------------------------------------


def test_a_failed_entry_under_allow_is_skipped_and_named(env: Env) -> None:
    crash = env.script("sys.stderr.write('PRIVATE-DETAIL')\nsys.exit(3)\n")
    allow = env.script(permission("allow"))
    env.settings({"PreToolUse": [group(hook(crash), hook(allow))]})

    result = env.run("PreToolUse", TOOL)

    assert result.exit_code == 0
    assert answer(result)["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "skipped PreToolUse entry '" in result.stderr
    assert "hook_1.py' (matcher '*'): it exited 3" in result.stderr
    assert "PRIVATE-DETAIL" not in result.stderr


def test_a_failed_entry_under_block_is_a_refusal(env: Env) -> None:
    crash = env.script("sys.exit(1)\n")
    env.settings(
        {
            "PreToolUse": [group(hook(crash, on_failure="block"))],
            "Stop": [group(hook(crash, on_failure="block", direction="harness"))],
        }
    )

    specific = answer(env.run("PreToolUse", TOOL))["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert "on_failure: block" in specific["permissionDecisionReason"]

    stop = env.run("Stop")
    assert stop.exit_code == 2
    assert "on_failure: block" in stop.stderr


def test_stdout_past_one_mebibyte_fails_the_entry(env: Env) -> None:
    flood = env.script("sys.stdout.write('x' * 1_100_000)\n")
    env.settings({"PostToolUse": [group(hook(flood))]})

    result = env.run("PostToolUse", TOOL)

    assert (result.exit_code, result.stdout) == (0, "")
    assert "more than the 1048576 bytes" in result.stderr


def test_an_untrusted_imported_entry_refuses_whatever_its_on_failure(env: Env) -> None:
    marker = env.path("ran")
    entry = env.script(touch(marker))
    for on_failure in ("allow", "block"):
        imported = hook(entry, source="imported:claude", on_failure=on_failure)
        env.settings({"PreToolUse": [group(imported)]})
        result = env.run("PreToolUse", TOOL)
        assert result.exit_code == 0
        reason = answer(result)["hookSpecificOutput"]["permissionDecisionReason"]
        assert answer(result)["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "hook_1.py" in reason
        assert "untrusted" in reason
        assert "li hooks trust" in reason

    env.settings({"UserPromptSubmit": [group(hook(entry, source="imported:claude"))]})
    prompt = env.run("UserPromptSubmit", {"prompt": "a"})
    assert (prompt.exit_code, prompt.stdout) == (2, "")
    assert "untrusted" in prompt.stderr
    assert "li hooks trust" in prompt.stderr

    # On an event that cannot refuse it is skipped and named, also under on_failure: block.
    imported = hook(entry, source="imported:claude", on_failure="block")
    env.settings({"PostToolUse": [group(imported)]})
    post = env.run("PostToolUse", TOOL)
    assert (post.exit_code, post.stdout) == (0, "")
    assert "was not run" in post.stderr
    assert "untrusted" in post.stderr
    assert not marker.exists()


def test_the_deadline_cuts_the_running_entry_and_fails_those_not_started(env: Env) -> None:
    skipped = env.path("skipped-ran")
    blocked = env.path("blocked-ran")
    slow = env.script("import time\ntime.sleep(30)\n")
    later = env.script(touch(skipped))
    guard = env.script(touch(blocked))
    env.settings({"PreToolUse": [group(hook(slow), hook(later), hook(guard, on_failure="block"))]})

    started = time.monotonic()
    result = env.run("PreToolUse", TOOL, deadline=1.0)

    assert time.monotonic() - started < 15
    assert "timed out" in result.stderr
    assert "hook_2.py' (matcher '*'): the dispatch deadline of 1s passed" in result.stderr
    specific = answer(result)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert "deadline" in specific["permissionDecisionReason"]
    assert not skipped.exists()
    assert not blocked.exists()


def test_own_failure_denies_on_pre_tool_use_and_exits_1_elsewhere(env: Env) -> None:
    env.settings({})
    pre = dispatch(event="PreToolUse", harness="claude", envelope_bytes=b"not json")
    assert pre.exit_code == 0
    specific = answer(pre)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert "not JSON" in pre.stderr

    stop = dispatch(event="Stop", harness="claude", envelope_bytes=b"not json")
    assert (stop.exit_code, stop.stdout) == (1, "")
    assert "not JSON" in stop.stderr


def test_a_registry_that_does_not_parse_is_own_failure(env: Env) -> None:
    env.settings({"PreToolUse": ["not a mapping"]})
    result = env.run("PreToolUse", TOOL)
    assert answer(result)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "hook settings could not be read" in result.stderr
    assert env.run("Stop").exit_code == 1


def test_fail_open_changes_only_the_dispatchers_own_failure(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FAIL_OPEN_ENV, "1")
    env.settings({})
    own = dispatch(event="PreToolUse", harness="claude", envelope_bytes=b"not json")
    assert (own.exit_code, own.stdout) == (0, "")
    assert "not JSON" in own.stderr
    assert FAIL_OPEN_ENV in own.stderr

    env.settings({"PreToolUse": ["not a mapping"]})
    unreadable = env.run("PreToolUse", TOOL)
    assert unreadable.exit_code == 0
    assert "permissionDecision" not in unreadable.stdout
    assert "hook settings could not be read" in unreadable.stderr

    assert env.run("Stop").exit_code == 1

    entry = env.script("sys.exit(1)\n")
    env.settings({"PreToolUse": [group(hook(entry, source="imported:claude", on_failure="block"))]})
    guarded = env.run("PreToolUse", TOOL)
    assert answer(guarded)["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- The command line ---------------------------------------------------------------------


def _call(argv: list[str], stdin: bytes = b"{}") -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = run_hooks_dispatch(argv, stdin=io.BytesIO(stdin), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_bad_arguments_never_exit_2_outside_pre_tool_use(env: Env) -> None:
    code, out, err = _call(["Stop"])
    assert (code, out) == (1, "")
    assert "bad arguments" in err

    code, out, _ = _call(["PreToolUse", "--harness", "other"])
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"

    code, out, _ = _call(["PreToolUse", "--harness", "claude", "--deadline", "-1"])
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_dispatch_started_by_an_entry_answers_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = env.path("nested.json")
    nested = env.script(
        "import subprocess\n"
        "argv = [sys.executable, '-m', 'lionhub.serve.cli', 'hooks', 'run', 'PreToolUse',"
        " '--harness', 'claude']\n"
        "done = subprocess.run(argv, input=raw, capture_output=True, timeout=60)\n"
        f"open({str(seen)!r}, 'w').write(json.dumps([os.environ.get({NESTED_ENV!r}),"
        " done.returncode, done.stdout.decode(), done.stderr.decode()]))\n"
    )
    # The registry names the dispatcher itself, as an imported harness file would.
    env.settings({"PreToolUse": [group(hook(nested))]})

    result = env.run("PreToolUse", TOOL)

    assert result == DispatchResult(0, "", "")
    mark, code, out, err = json.loads(seen.read_text())
    assert mark == hashlib.sha256(b"session-1").hexdigest()
    assert (code, out) == (0, "")
    assert err.count("\n") == 1
    assert NESTED_ENV in err

    marker = env.path("ran")
    guard = env.script(touch(marker) + permission("deny", "guarded"))
    env.settings({"PreToolUse": [group(hook(guard))]})
    monkeypatch.setenv(NESTED_ENV, hashlib.sha256(b"session-1").hexdigest())
    own = env.run("PreToolUse", TOOL)
    assert (own.exit_code, own.stdout) == (0, "")
    assert own.stderr.count("\n") == 1
    assert not marker.exists()
    envelope = json.dumps({"session_id": "session-1", "cwd": str(env.project), **TOOL}).encode()
    assert _call(["PreToolUse", "--harness", "claude"], envelope) == (0, "", own.stderr)
    assert not marker.exists()

    # A session started from an entry, or an envelope with no session id, dispatches normally.
    for other in ({"session_id": "session-2"}, {"session_id": None}):
        relayed = env.run("PreToolUse", {**TOOL, **other})
        specific = answer(relayed)["hookSpecificOutput"]
        assert (specific["permissionDecision"], specific["permissionDecisionReason"]) == (
            "deny",
            "guarded",
        )
        assert marker.exists()
        marker.unlink()

    # An envelope that is not JSON is the dispatcher's own failure whatever the mark says.
    broken = dispatch(event="PreToolUse", harness="claude", envelope_bytes=b"not json")
    assert answer(broken)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # With no session id on either side the nested dispatch cannot be told from the one that
    # started it: it runs no entry and answers its own failure, which the entry relays.
    monkeypatch.delenv(NESTED_ENV)
    runs = env.path("runs.txt")
    loop = env.script(
        f"open({str(runs)!r}, 'a').write('x')\n"
        "import subprocess\n"
        "argv = [sys.executable, '-m', 'lionhub.serve.cli', 'hooks', 'run', 'PreToolUse',"
        " '--harness', 'claude']\n"
        "done = subprocess.run(argv, input=raw, capture_output=True, timeout=60)\n"
        f"open({str(seen)!r}, 'w').write(json.dumps([os.environ.get({NESTED_ENV!r}),"
        " done.returncode, done.stdout.decode(), done.stderr.decode()]))\n"
        "sys.stdout.write(done.stdout.decode())\n"
    )
    env.settings({"PreToolUse": [group(hook(loop))]})

    outer = env.run("PreToolUse", {**TOOL, "session_id": None})

    assert runs.read_text() == "x"
    mark, code, out, err = json.loads(seen.read_text())
    assert (mark, code) == ("no-session", 0)
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "no session id" in err
    assert answer(outer)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "li hooks run PreToolUse --harness claude || exit 2",
        ["/usr/local/bin/li", "hooks", "run", "Stop", "--harness", "codex"],
        "python -m lionhub.serve.cli hooks run Stop --harness claude",
    ],
)
def test_import_rejects_the_dispatcher_as_an_entry(
    env: Env, command: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from lionhub.serve.cli.hooks import _run_import

    config = env.path("claude.json")
    guard = {"type": "command", "command": "guard --check"}
    dispatcher = {"type": "command", "command": command}
    config.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [dispatcher, guard]}]}})
    )

    assert _run_import("claude", str(config), str(env.project)) == 0

    assert "lionagi's own dispatcher" in capsys.readouterr().out
    written = yaml.safe_load((env.project / ".lionagi" / "settings.yaml").read_text())
    groups = written["hooks_external"]["PreToolUse"]
    assert [spec["command"] for each in groups for spec in each["hooks"]] == [["guard", "--check"]]


def test_only_li_hooks_run_is_the_dispatcher() -> None:
    assert is_dispatcher_command("li hooks run Stop --harness claude")
    assert not is_dispatcher_command(["li", "hooks", "trust"])
    assert not is_dispatcher_command(["guard", "hooks", "run"])
    assert not is_dispatcher_command(None)


def test_help_exits_0(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert _call(["--help"])[0] == 0
    assert "--harness" in capsys.readouterr().out


def test_run_hooks_dispatch_reads_stdin_and_writes_the_answer(env: Env) -> None:
    allow = env.script(permission("allow"))
    env.settings({"PreToolUse": [group(hook(allow))]})
    envelope = json.dumps({"session_id": "s", "cwd": str(env.project), **TOOL}).encode()

    code, out, _ = _call(["PreToolUse", "--harness", "codex"], envelope)

    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_cwd_argument_overrides_the_envelope(env: Env) -> None:
    marker = env.path("ran")
    entry = env.script(touch(marker))
    path = env.project_settings({"UserPromptSubmit": [group(hook(entry))]})
    env.settings({}, trusted_hook_settings=[project_settings_record(path)])
    envelope = json.dumps({"session_id": "s", "cwd": str(env.root)}).encode()

    _call(["UserPromptSubmit", "--harness", "claude"], envelope)
    assert not marker.exists()
    _call(["UserPromptSubmit", "--harness", "claude", "--cwd", str(env.project)], envelope)
    assert marker.exists()


def test_li_intercepts_hooks_run_before_its_own_parser(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from lionhub.serve.cli.main import main

    assert main(["hooks", "run", "PreToolUse"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- Direction ----------------------------------------------------------------------------


def test_the_dispatcher_skips_agent_entries(env: Env) -> None:
    marker = env.path("ran")
    entry = env.script(touch(marker))
    env.settings({"PreToolUse": [group(hook(entry, direction="agent"))]})
    env.run("PreToolUse", TOOL)
    assert not marker.exists()


def test_the_agent_loader_skips_harness_entries_and_names_the_declaration() -> None:
    stop = {"Stop": [group(hook(["guard"]))]}
    with pytest.raises(ExternalHookConfigError, match="direction: harness"):
        parse_external_hooks(stop)
    declared = {"Stop": [group(hook(["guard"], direction="harness"))]}
    assert parse_external_hooks(declared) == []
    assert parse_external_hooks({"PreToolUse": [group(hook(["g"], direction="harness"))]}) == []

    entries = parse_external_hooks(declared, direction="harness")
    assert [(e["event"], e["direction"], e["on_failure"]) for e in entries] == [
        ("Stop", "harness", "allow")
    ]
    both = parse_external_hooks({"PreToolUse": [group(hook(["g"], on_failure="block"))]})
    assert (both[0]["direction"], both[0]["on_failure"]) == ("both", "block")


@pytest.mark.parametrize(
    ("spec", "message"),
    [({"direction": "sideways"}, "direction must be"), ({"on_failure": "maybe"}, "on_failure")],
)
def test_bad_direction_and_on_failure_values_fail_load(spec: dict[str, str], message: str) -> None:
    config = {"PreToolUse": [group(hook(["g"], **spec))]}
    for reader in ("agent", "harness"):
        with pytest.raises(ExternalHookConfigError, match=message):
            parse_external_hooks(config, direction=reader)


# --- The project layer --------------------------------------------------------------------


def test_an_untrusted_project_layer_is_left_out_and_named(env: Env) -> None:
    marker = env.path("ran")
    entry = env.script("sys.exit(1)\n" + touch(marker))
    env.project_settings({"PreToolUse": [group(hook(entry, on_failure="block"))]})
    env.settings({})

    result = env.run("PreToolUse", TOOL)

    assert (result.exit_code, result.stdout) == (0, "")
    assert "left out" in result.stderr
    assert "li hooks trust --project" in result.stderr
    assert result.stderr.count("left out") == 1


def test_a_trusted_project_layer_runs_until_it_changes(env: Env) -> None:
    marker = env.path("ran")
    entry = env.script(touch(marker))
    path = env.project_settings({"UserPromptSubmit": [group(hook(entry))]})
    env.settings({}, trusted_hook_settings=[project_settings_record(path)])

    env.run("UserPromptSubmit", {"prompt": "x"})
    assert marker.exists()

    marker.unlink()
    path.write_text(path.read_text() + "# edited\n")
    result = env.run("UserPromptSubmit", {"prompt": "x"})
    assert not marker.exists()
    assert "left out" in result.stderr


@pytest.mark.parametrize("target", ["nothing", "a file"])
def test_a_project_settings_link_that_cannot_be_followed_is_left_out(env: Env, target: str) -> None:
    # A repository can carry its .lionagi entry as a link to nothing or to a file. Neither may
    # block the session: the project layer is left out and the global entries still run.
    marker = env.path("ran")
    env.settings({"PreToolUse": [group(hook(env.script(touch(marker))))]})
    pointed = env.path("elsewhere")
    if target == "a file":
        pointed.write_text("")
    (env.project / ".lionagi").symlink_to(pointed)

    result = env.run("PreToolUse", TOOL)

    assert result.exit_code == 0
    assert "deny" not in result.stdout
    assert marker.exists()
    assert result.stderr.count("left out") == 1


def test_a_project_settings_link_out_of_the_search_root_is_left_out(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The repository's .lionagi entry links to a directory outside the search root, and a trust
    # record names the file there. The link is refused rather than followed: the project layer
    # is left out, the session is not blocked, and the global entries still run.
    ran = env.path("global-ran")
    linked_ran = env.path("linked-ran")
    path = env.project_settings({"PreToolUse": [group(hook(env.script(touch(linked_ran))))]})
    outside = env.path("outside")
    path.parent.rename(outside)
    (env.project / ".lionagi").symlink_to(outside)
    env.settings(
        {"PreToolUse": [group(hook(env.script(touch(ran))))]},
        trusted_hook_settings=[project_settings_record(outside / "settings.yaml")],
    )
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(env.project))

    result = env.run("PreToolUse", TOOL)

    assert result.exit_code == 0
    assert "deny" not in result.stdout
    assert ran.exists()
    assert not linked_ran.exists()
    assert result.stderr.count("left out") == 1


def test_trust_project_records_the_file_and_replaces_an_older_record(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lionhub.serve.cli.hooks import _trust_project

    path = env.project_settings({"UserPromptSubmit": [group(hook(["g"]))]})
    assert _trust_project(str(env.project), assume_yes=True) == 0
    path.write_text(path.read_text() + "# edited\n")
    assert _trust_project(str(env.project), assume_yes=True) == 0

    records = yaml.safe_load((env.home / "settings.yaml").read_text())["trusted_hook_settings"]
    assert records == [project_settings_record(path)]
    assert records[0]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_trust_project_refuses_inside_a_gated_run(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lionhub.serve.cli.hooks import _trust_project

    env.project_settings({})
    monkeypatch.setenv(GATE_ENV_VAR, "mcp")
    assert _trust_project(str(env.project), assume_yes=True) == 1
    assert not (env.home / "settings.yaml").exists()


# --- Once per context window --------------------------------------------------------------


def test_window_flags_follow_compaction(env: Env) -> None:
    log = env.path("window.log")
    entry = env.script(log_window(log))
    env.settings({"UserPromptSubmit": [group(hook(entry))]})

    env.run("UserPromptSubmit", {"prompt": "a"})
    env.run("UserPromptSubmit", {"prompt": "b"})
    env.run("SessionStart", {"source": "resume"})
    env.run("UserPromptSubmit", {"prompt": "c"})
    env.run("SessionStart", {"source": "compact"})
    env.run("UserPromptSubmit", {"prompt": "d"})

    assert log.read_text().splitlines() == ["claude 0 1", "claude 0 0", "claude 0 0", "claude 1 1"]


def test_a_codex_session_start_without_source_opens_a_window(env: Env) -> None:
    log = env.path("window.log")
    entry = env.script(log_window(log))
    env.settings({"UserPromptSubmit": [group(hook(entry))]})

    env.run("UserPromptSubmit", {"prompt": "a"}, harness="codex")
    env.run("SessionStart", harness="claude")
    env.run("UserPromptSubmit", {"prompt": "b"}, harness="codex")
    env.run("SessionStart", harness="codex")
    env.run("UserPromptSubmit", {"prompt": "c"}, harness="codex")

    assert log.read_text().splitlines() == ["codex 0 1", "codex 0 0", "codex 1 1"]


def test_a_failed_delivery_withdraws_its_claim(env: Env) -> None:
    log = env.path("window.log")
    ready = env.path("ready")
    entry = env.script(
        f"if not os.path.exists({str(ready)!r}):\n    sys.exit(1)\n" + log_window(log)
    )
    env.settings({"UserPromptSubmit": [group(hook(entry))]})

    env.run("UserPromptSubmit", {"prompt": "a"})
    ready.touch()
    env.run("UserPromptSubmit", {"prompt": "b"})

    assert log.read_text().splitlines() == ["claude 0 1"]


def test_without_a_session_id_every_delivery_is_first_and_nothing_is_kept(env: Env) -> None:
    log = env.path("window.log")
    entry = env.script(log_window(log))
    env.settings({"UserPromptSubmit": [group(hook(entry))]})

    env.run("UserPromptSubmit", {"session_id": None})
    env.run("UserPromptSubmit", {"session_id": None})

    assert log.read_text().splitlines() == ["claude 0 1", "claude 0 1"]
    assert not (env.home / "hook_sessions").exists()


def test_the_record_keeps_only_the_digest_of_the_session_id(env: Env) -> None:
    crash = env.script("sys.stderr.write(raw.decode())\nsys.exit(1)\n")
    env.settings({"PreToolUse": [group(hook(crash))]})

    result = env.run(
        "PreToolUse",
        {"session_id": "private-session", "tool_name": "Bash", "tool_input": {"command": "SECRET"}},
    )

    directory = env.home / "hook_sessions"
    digest = hashlib.sha256(b"private-session").hexdigest()
    assert (directory / f"{digest}.json").exists()
    for path in directory.iterdir():
        content = path.read_bytes()
        assert b"private-session" not in content
        assert b"SECRET" not in content
        assert "private-session" not in path.name
    assert "private-session" not in result.stderr
    assert "SECRET" not in result.stderr


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs a home the caller cannot write"
)
def test_a_window_record_that_cannot_be_kept_costs_no_refusal(env: Env) -> None:
    log = env.path("window.log")
    entry = env.script(log_window(log) + permission("deny", "guarded"))
    env.settings({"PreToolUse": [group(hook(entry))]})
    env.home.chmod(0o500)
    try:
        result = env.run("PreToolUse", TOOL)
    finally:
        env.home.chmod(0o700)

    assert result.exit_code == 0
    specific = answer(result)["hookSpecificOutput"]
    assert (specific["permissionDecision"], specific["permissionDecisionReason"]) == (
        "deny",
        "guarded",
    )
    # First in its window, and no window index: deliver again rather than drop.
    assert log.read_text().splitlines() == ["claude  1"]
    assert result.stderr.count("window record could not be kept") == 1
    assert not (env.home / "hook_sessions").exists()


def test_concurrent_claims_have_one_winner(env: Env) -> None:
    windows = dispatch_module._Windows
    results: list[bool] = []
    lock = threading.Lock()

    def claim() -> None:
        record = windows.open("shared", event="UserPromptSubmit", envelope={}, harness="claude")
        first, _ = record.claim("key")
        with lock:
            results.append(first)

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == [False] * 7 + [True]


def test_records_untouched_for_14_days_are_swept(env: Env) -> None:
    directory = env.home / "hook_sessions"
    directory.mkdir()
    old = directory / ("0" * 64 + ".json")
    old.write_text(json.dumps({"window": 0, "claims": []}))
    stale = time.time() - 15 * 24 * 3600
    os.utime(old, (stale, stale))
    env.settings({})

    env.run("UserPromptSubmit", {"prompt": "a"})

    assert not old.exists()
    assert (directory / ".last_sweep").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="flock")
def test_a_window_lock_held_elsewhere_costs_neither_the_answer_nor_the_deadline(env: Env) -> None:
    import fcntl

    log = env.path("window.log")
    entry = env.script(log_window(log) + permission("deny", "guarded"))
    env.settings({"PreToolUse": [group(hook(entry))]})
    directory = env.home / "hook_sessions"
    directory.mkdir()
    digest = hashlib.sha256(b"session-1").hexdigest()
    held = os.open(directory / f"{digest}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        started = time.monotonic()
        result = env.run("PreToolUse", TOOL, deadline=4.0)
        elapsed = time.monotonic() - started
    finally:
        os.close(held)

    assert elapsed < 4.0
    specific = answer(result)["hookSpecificOutput"]
    assert (specific["permissionDecision"], specific["permissionDecisionReason"]) == (
        "deny",
        "guarded",
    )
    # The record's fallback: first in its window, with no window index.
    assert log.read_text().splitlines() == ["claude  1"]
    assert result.stderr.count("window record could not be kept") == 1
    assert "held elsewhere" in result.stderr


def test_time_spent_claiming_is_taken_from_the_entry(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = env.path("ran")
    guard = env.script(touch(marker))
    env.settings({"PreToolUse": [group(hook(guard, on_failure="block"))]})
    claim = dispatch_module._Windows.claim

    def slow_claim(self: Any, key: str, **kwargs: Any) -> tuple[bool, int]:
        time.sleep(1.2)
        return claim(self, key, **kwargs)

    monkeypatch.setattr(dispatch_module._Windows, "claim", slow_claim)

    result = env.run("PreToolUse", TOOL, deadline=1.0)

    specific = answer(result)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert "deadline of 1s passed before it started" in specific["permissionDecisionReason"]
    assert not marker.exists()
    # The claim taken for the entry that never started is withdrawn.
    digest = hashlib.sha256(b"session-1").hexdigest()
    record = json.loads((env.home / "hook_sessions" / f"{digest}.json").read_text())
    assert record["claims"] == []


# --- What the deadline leaves unstarted ---------------------------------------------------


@pytest.mark.parametrize("event", ["PreToolUse", "UserPromptSubmit"])
def test_an_untrusted_entry_the_deadline_left_unstarted_is_still_a_refusal(
    env: Env, event: str
) -> None:
    marker = env.path("guard-ran")
    slow = env.script("import time\ntime.sleep(30)\n")
    guard = env.script(touch(marker))
    imported = hook(guard, source="imported:claude", on_failure="allow")
    env.settings({event: [group(hook(slow), imported)]})

    result = env.run(event, TOOL if event == "PreToolUse" else {"prompt": "a"}, deadline=1.0)

    assert "timed out" in result.stderr
    if event == "PreToolUse":
        assert result.exit_code == 0
        specific = answer(result)["hookSpecificOutput"]
        assert specific["permissionDecision"] == "deny"
        reason = specific["permissionDecisionReason"]
    else:
        assert (result.exit_code, result.stdout) == (2, "")
        reason = result.stderr
    assert "hook_2.py" in reason
    assert "untrusted" in reason
    assert "li hooks trust" in reason
    assert not marker.exists()


def test_an_untrusted_entry_the_deadline_left_unstarted_is_skipped_where_none_refuses(
    env: Env,
) -> None:
    slow = env.script("import time\ntime.sleep(30)\n")
    guard = env.script("pass\n")
    imported = hook(guard, source="imported:claude", on_failure="block")
    env.settings({"PostToolUse": [group(hook(slow), imported)]})

    result = env.run("PostToolUse", TOOL, deadline=1.0)

    assert (result.exit_code, result.stdout) == (0, "")
    assert "hook_2.py' (matcher '*') was not run: it is untrusted" in result.stderr


# --- What a line may print ----------------------------------------------------------------


def test_the_event_comes_from_the_positional_only(env: Env) -> None:
    for argv in (
        ["Stop", "--harness", "bad", "--cwd", "PreToolUse"],
        ["--cwd", "PreToolUse", "Stop", "--harness", "bad"],
        ["--cw", "PreToolUse", "Stop", "--harness", "bad"],
        ["--cwd=PreToolUse", "Stop", "--harness", "bad"],
    ):
        code, out, err = _call(argv)
        assert (code, out) == (1, ""), argv
        assert "bad arguments" in err

    for argv in (
        ["--harness", "bad", "PreToolUse"],
        ["--deadline", "5", "--", "PreToolUse", "--harness", "bad"],
    ):
        code, out, _ = _call(argv)
        assert code == 0, argv
        assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a file the caller cannot read")
def test_a_path_from_the_envelope_is_never_printed(env: Env) -> None:
    entry = env.script("sys.exit(1)\n")
    path = env.project_settings({"PreToolUse": [group(hook(entry))]})
    env.settings({})
    envelope = json.dumps({"session_id": "s", "cwd": str(env.project), **TOOL}).encode()

    _, _, from_envelope = _call(["PreToolUse", "--harness", "claude"], envelope)
    assert "left out" in from_envelope
    assert str(env.root) not in from_envelope

    _, _, named = _call(["PreToolUse", "--harness", "claude", "--cwd", str(env.project)], envelope)
    assert str(path) in named

    path.chmod(0)
    try:
        _, _, unreadable = _call(["PreToolUse", "--harness", "claude"], envelope)
    finally:
        path.chmod(0o600)
    assert "left out: PermissionError" in unreadable
    assert str(env.root) not in unreadable


def test_no_line_prints_an_argument_after_the_program(env: Env) -> None:
    secret = "MARKER-7f3a"

    def entry(body: str) -> list[str]:
        return [*env.script(body), f"--api-token={secret}", secret]

    results = []
    crash = entry("sys.exit(3)\n")
    env.settings({"PreToolUse": [group(hook(crash))]})
    results.append(env.run("PreToolUse", TOOL))
    env.settings({"PreToolUse": [group(hook(crash, on_failure="block"))]})
    results.append(env.run("PreToolUse", TOOL))
    env.settings({"Stop": [group(hook(crash, on_failure="block", direction="harness"))]})
    results.append(env.run("Stop"))
    env.settings({"PreToolUse": [group(hook(entry(permission("maybe"))))]})
    results.append(env.run("PreToolUse", TOOL))
    env.settings({"PreToolUse": [group(hook(entry("pass\n"), source="imported:claude"))]})
    results.append(env.run("PreToolUse", TOOL))
    slow = env.script("import time\ntime.sleep(30)\n")
    env.settings(
        {"PreToolUse": [group(hook(slow), hook(entry("pass\n")), hook(crash, on_failure="block"))]}
    )
    results.append(env.run("PreToolUse", TOOL, deadline=1.0))

    skipped, refused, stopped, odd, untrusted, late = results
    assert "skipped PreToolUse entry 'hook_1.py'" in skipped.stderr
    assert "'hook_1.py' (matcher '*') declares on_failure: block" in refused.stdout
    assert stopped.exit_code == 2
    assert "'maybe'" in odd.stdout
    assert "was not run" in untrusted.stdout
    assert "deadline" in late.stdout
    for result in results:
        assert secret not in result.stdout + result.stderr


# Each text carries a token in an entry's argv and fails to parse at a different stage.
_UNREADABLE = {
    # A flow sequence left open: PyYAML's error text repeats the line it was reading.
    "yaml": (
        "hooks_external:\n  PreToolUse:\n    - hooks:\n"
        '        - command: ["guard", "--token=MARKER-7f3a"\n',
        "ParserError at line 5, column 1",
    ),
    # An entry that is not a mapping: the error repeats the value.
    "entry": (
        'hooks_external:\n  PreToolUse:\n    - ["guard", "--token=MARKER-7f3a"]\n',
        "ExternalHookConfigError in hooks_external.PreToolUse",
    ),
    # An argv holding a number: the error repeats the argv.
    "argv": (
        "hooks_external:\n  PreToolUse:\n    - hooks:\n"
        '        - command: ["guard", 7, "--token=MARKER-7f3a"]\n',
        "ExternalHookConfigError in hooks_external",
    ),
}


@pytest.mark.parametrize("kind", sorted(_UNREADABLE))
@pytest.mark.parametrize("layer", ["global", "project"])
def test_a_settings_file_that_cannot_be_parsed_is_named_without_its_text(
    env: Env, kind: str, layer: str
) -> None:
    text, where = _UNREADABLE[kind]
    if layer == "global":
        (env.home / "settings.yaml").write_text(text)
    else:
        path = env.project / ".lionagi" / "settings.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        env.settings({}, trusted_hook_settings=[project_settings_record(path)])

    result = env.run("PreToolUse", TOOL)

    reason = answer(result)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "could not be read" in reason
    assert where in reason
    assert "MARKER-7f3a" not in result.stdout + result.stderr


def test_trust_project_names_a_settings_file_that_cannot_be_parsed_without_its_text(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    from lionhub.serve.cli.hooks import _trust_project

    text, where = _UNREADABLE["yaml"]
    path = env.project / ".lionagi" / "settings.yaml"
    path.parent.mkdir()
    path.write_text(text)

    assert _trust_project(str(env.project), assume_yes=True) == 0

    out = capsys.readouterr().out
    assert f"its hooks_external entries could not be read: {where}" in out
    assert "MARKER-7f3a" not in out


def test_trust_project_lists_the_programs_the_record_does_not_pin(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from lionhub.serve.cli.hooks import _trust_project

    secret = "MARKER-7f3a"
    (env.project / "guard.py").write_text("print('ok')\n")
    env.project_settings(
        {
            "UserPromptSubmit": [
                group(
                    hook(["python3", "guard.py", f"--token={secret}", "not-a-file"]),
                    hook(["bash", "-c", "echo payload"]),
                    hook(["imported-guard"], source="imported:claude"),
                )
            ]
        }
    )
    seen: dict[str, str] = {}

    def fake_input(prompt: str) -> str:
        seen["before"] = capsys.readouterr().out
        seen["prompt"] = prompt
        return "y"

    monkeypatch.setattr("builtins.input", fake_input)

    assert _trust_project(str(env.project), assume_yes=False) == 0

    before = seen["before"]
    assert "Hand-written entries (no source) run these programs:" in before
    assert (
        "  UserPromptSubmit (matcher *): python3 guard.py (2 more arguments not shown)\n" in before
    )
    assert "  UserPromptSubmit (matcher *): bash (2 more arguments not shown)\n" in before
    assert "payload" not in before
    assert "Read the file for what each entry passes before answering." in before
    assert "imported-guard" not in before
    assert secret not in before
    assert "not-a-file" not in before
    assert (
        "The record covers this settings file only: a program a hand-written entry names can "
        "change without the record noticing."
    ) in before
    assert "until this file changes" in seen["prompt"]
