# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Every copy of the whole environment, and every process started with all of it, is classed.

A new one fails here until someone says what it is for (ADR-0041 Amendment 20). If it is a child
agent's environment, build it with ``lionhub.providers._child_environment`` and not with a copy.
"""

import ast
import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from lionhub.providers._child_environment import _COMMON_NAMES

ROOT = Path(__file__).resolve().parents[4]
SOURCES = ("lionagi", "lionhub/src", "apps/studio/backend/src")

CHILD_AGENT = "the list or its record is applied to it"
OWN_PROCESS = "a lionagi process, which applies the list to the agents it starts"
HOOK = "a command the operator configured, under its own policy"
NOT_A_SPAWN = "read or searched, never handed to a process"
TOOL = "a fixed command that is no provider's program"

_AGENT, _PROVIDERS = "lionhub/src/lionhub/agent/", "lionhub/src/lionhub/providers/"
_SERVE = "lionhub/src/lionhub/serve/"

WHOLE_USES = {
    "lionagi/ln/_proc.py::env_without_state_store_settings": CHILD_AGENT,
    "lionagi/ln/_proc.py::prepare_process_group_env": CHILD_AGENT,
    "lionagi/service/accounts/_secret_resolution.py::_fill_from_resolution": CHILD_AGENT,
    _PROVIDERS + "_child_environment.py::with_child_values": CHILD_AGENT,
    _PROVIDERS + "_cli_subprocess.py::_apply_child_env": CHILD_AGENT,
    _PROVIDERS + "_cli_subprocess.py::_warn_of_the_list": CHILD_AGENT,
    _PROVIDERS + "_cli_subprocess.py::ndjson_from_cli": CHILD_AGENT,
    _SERVE + "daemon/leg_host.py::_codex_mcp_refusals": CHILD_AGENT,
    "lionhub/src/lionhub/orchestration/scheduler/subprocess.py::spawn_and_wait": OWN_PROCESS,
    _SERVE + "cli/orchestrate/__init__.py::run_orchestrate": OWN_PROCESS,
    _SERVE + "cli/studio.py::_launch_vite_dev": OWN_PROCESS,
    _SERVE + "daemon/services/launches.py::_spawn_detached": OWN_PROCESS,
    _SERVE + "daemon/services/run_resume_worker.py::run_worker": OWN_PROCESS,
    _SERVE + "mcp/dispatch.py::_run_machine": OWN_PROCESS,
    _SERVE + "mcp/jobs.py::submit": OWN_PROCESS,
    "lionhub/src/lionhub/hooks/external.py::_run_hook_process": HOOK,
    "lionhub/src/lionhub/tools/command_env_metadata.py::command_environment": HOOK,
    _PROVIDERS + "anthropic/accounts/_credentials.py::_resolve_account_key": HOOK,
    _SERVE + "daemon/leg_host.py::_git": HOOK,
    _SERVE + "mcp/_notify_hook.py::_delivery_env": HOOK,
    "lionagi/testing/_env.py::subprocess_env": NOT_A_SPAWN,
    _AGENT + "factory.py::apply_forwarded_mcp_servers": NOT_A_SPAWN,
    _AGENT + "factory.py::create_agent": NOT_A_SPAWN,
    _AGENT + "interactive_sessions.py::resume_session": NOT_A_SPAWN,
    _AGENT + "subscription_accounts.py::logins_dir": NOT_A_SPAWN,
    "lionhub/src/lionhub/orchestration/scheduler/command_credentials.py::credential_entries": NOT_A_SPAWN,
    _PROVIDERS + "_cli_subprocess.py::claude_code_auth_env": NOT_A_SPAWN,
    _PROVIDERS + "_subagent_admission.py::admit_subagent": NOT_A_SPAWN,
    _PROVIDERS + "_subagent_admission.py::subagent_admission_status": NOT_A_SPAWN,
    _PROVIDERS + "openai/_codex_permissions.py::probe_record_report": NOT_A_SPAWN,
    _PROVIDERS + "openai/_codex_permissions.py::refuse_a_second_sandbox_setting": NOT_A_SPAWN,
    _PROVIDERS + "openai/_codex_permissions.py::require_passing_probe_record": NOT_A_SPAWN,
    _PROVIDERS + "openai/_codex_profile.py::codex_home_for_env": NOT_A_SPAWN,
    _PROVIDERS + "openai/codex.py::_ndjson_from_cli": NOT_A_SPAWN,
    _PROVIDERS + "openai/codex.py::_refuse_hooks_that_will_not_run": NOT_A_SPAWN,
    _PROVIDERS + "openai/codex.py::_refuse_project_layer_disagreement": NOT_A_SPAWN,
    _PROVIDERS + "openai/codex.py::_refuse_scratch_under_read_only_temp": NOT_A_SPAWN,
    _PROVIDERS + "openai/codex.py::refuse_declaring_project_layer": NOT_A_SPAWN,
    _SERVE + "cli/agent.py::_read_api_account": NOT_A_SPAWN,
    _SERVE + "cli/doctor.py::_check_codex_hooks": NOT_A_SPAWN,
    _SERVE + "cli/doctor.py::_check_codex_probe_record": NOT_A_SPAWN,
    _SERVE + "daemon/services/redact.py::known_secret_values": NOT_A_SPAWN,
}

#: Calls that start a process and pass no ``env``, so the process inherits all of it. None may start
#: a provider's program.
SPAWNS_WITHOUT_ENV = {
    "lionagi/_paths.py::_find_git_root": TOOL,
    "lionagi/backends/credentials.py::Keychain._read": TOOL,
    "lionagi/handlers/code.py::LocalTree.search": TOOL,
    "lionagi/ln/_group_launcher.py::_start_sentinel": "the launcher's own helper",
    "lionagi/ln/_group_launcher.py::main": "becomes the child, in the environment built for it",
    "lionagi/ln/_proc.py::GroupLaunch.spawn._create": "passes on the env its caller names",
    "lionhub/src/lionhub/orchestration/project.py::_git_remote_slug": TOOL,
    "lionhub/src/lionhub/orchestration/scheduler/liveness.py::_ps_snapshot": TOOL,
    "lionhub/src/lionhub/state/completion_evidence.py::_run_git": TOOL,
    "lionhub/src/lionhub/tools/seatbelt_link_probe.py::_mount_point": TOOL,
    "lionhub/src/lionhub/tools/seatbelt_link_probe.py::volume_identity": TOOL,
    _AGENT + "subscription_accounts.py::_read_keychain": TOOL,
    _PROVIDERS + "openai/codex.py::_linked_worktree_git_writable_roots": TOOL,
    _PROVIDERS + "openai/codex_sandbox_probe.py::_outside_connect": TOOL,
    _PROVIDERS + "openai/codex_sandbox_probe.py::_outside_fetch": TOOL,
    _SERVE + "cli/orchestrate/_github_pr.py::_run_gh": TOOL,
    _SERVE + "cli/studio.py::_ensure_frontend_built": TOOL,
    _SERVE + "cli/studio.py::_start_docker": TOOL,
    _SERVE + "diagnostics.py::_git": TOOL,
    _SERVE + "mcp/jobs.py::_read_lifecycle": OWN_PROCESS,
    _SERVE + "mcp/jobs.py::_resolve_submitter_identity": OWN_PROCESS,
}

#: The ``LIONAGI_`` names the source reads that a child agent does not inherit, and why.
NOT_PASSED = {
    "LIONAGI_STUDIO_*": "settings and credentials of the Studio process",
    "LIONAGI_SCHEDULER_*": "settings of the scheduler process",
    "LIONAGI_REMOTE_*": "credentials for a remote host",
    "LIONAGI_STATE_*": "state-store settings, withheld from every child",
    "LIONAGI_OPERATOR_*": "set for the Studio operator's own child",
    "LIONAGI_NOTIFY_*": "set for one notification command",
    "LIONAGI_MCP_*": "settings of the MCP server, and values it sets on one process",
    "LIONAGI_TOOLS_*": "set for one tool bridge",
    "LIONAGI_HOOK_*": "set for one hook command",
    "LIONAGI_HOOKS_DISPATCH_FAIL_OPEN": "a setting of the hook dispatcher",
    "LIONAGI_AGENT_DEPTH": "set on every child after the list",
    "LIONAGI_INTERNAL_PROCESS_GROUP_TOKEN": "set on every child after the list",
    "LIONAGI_SUBAGENT_ACCOUNT*": "set for a child on a capped account",
    "LIONAGI_CHILD_ENV_INHERITED": "taken out before the spawn",
    "LIONAGI_RUN_ID": "names the launching run",
    "LIONAGI_SESSION_ID": "names the launching session",
    "LIONAGI_INVOCATION_ID": "names the launching invocation",
    "LIONAGI_LEG_ARTIFACTS": "names the launching run's files",
    "LIONAGI_API_ACCOUNT": "names the launching process's account",
    "LIONAGI_CHAT_*": "defaults of the launching process",
    "LIONAGI_EMBEDDING_*": "defaults of the launching process",
    "LIONAGI_AUTO_*": "logging of the launching process",
    "LIONAGI_STORAGE_PROVIDER": "logging of the launching process",
    "LIONAGI_QDRANT_URL": "logging of the launching process",
    "LIONAGI_DEFAULT_QDRANT_COLLECTION": "logging of the launching process",
    "LIONAGI_*_CACHE_SIZE": "tuning of the launching process",
    "LIONAGI_STRUCTURAL_CACHE_VALUE_LIMIT": "tuning of the launching process",
    "LIONAGI_FIELD_META_LIMIT": "tuning of the launching process",
    "LIONAGI_MAX_CONCURRENCY": "tuning of the launching process",
    "LIONAGI_SQLITE_BUSY_TIMEOUT_MS": "tuning of the launching process",
    "LIONAGI_WORKER_*": "tuning of the launching process",
    "LIONAGI_ANTIGRAVITY_PRINT_TIMEOUT": "tuning of the launching process",
    "LIONAGI_KHIVE_INJECTION": "a setting of the launching process",
    "LIONAGI_SEAT_PROFILES": "gives a named profile depth 0, which a child must not inherit",
    "LIONAGI_SHOWS_ROOT": "a setting of the launching process",
    "LIONAGI_USAGE_LEDGER_DIR": "a setting of the launching process",
    "LIONAGI_TEST_SCRIPT": "used by tests",
}
#: Listed names the source builds from an engine's name, so no literal of them is there to find.
_BUILT_NAMES = {f"LIONAGI_MAX_SUBAGENTS_{engine}" for engine in ("CLAUDE", "CODEX", "GEMINI", "PI")}

_STARTS = {
    "subprocess": {"run", "Popen", "call", "check_call", "check_output"},
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
    "anyio": {"open_process", "run_process"},
    "os": {"system", "popen", "execv", "execvp", "execl", "execlp"},
}


def walk(tree):
    """The functions of a module that use the whole environment, and those that start a process with
    no ``env``."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    names = {
        (alias.asname or alias.name): (node.module, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    modules = {
        (alias.asname or alias.name): alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    def resolved(node):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return modules.get(node.value.id), node.attr
        return names.get(node.id, (None, None)) if isinstance(node, ast.Name) else (None, None)

    def where(node):
        scopes = []
        while node in parents:
            node = parents[node]
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                scopes.append(node.name)
        return ".".join(reversed(scopes)) or "<module>"

    def one_name(node):
        user = parents[node]
        if isinstance(user, ast.Subscript):
            return user.value is node
        if isinstance(user, ast.Attribute) and user.attr in ("get", "pop", "setdefault"):
            return isinstance(parents[user], ast.Call) and parents[user].func is user
        if isinstance(user, ast.Compare) and node in user.comparators:
            return isinstance(user.ops[user.comparators.index(node)], ast.In | ast.NotIn)
        return False

    uses, spawns = set(), set()
    for node in ast.walk(tree):
        if resolved(node) == ("os", "environ") and not one_name(node):
            uses.add(where(node))
        if isinstance(node, ast.Call):
            module, name = resolved(node.func)
            if name in _STARTS.get(module, ()) and all(k.arg != "env" for k in node.keywords):
                spawns.add(where(node))
    return uses, spawns


@pytest.fixture(scope="module")
def modules():
    return {
        path.relative_to(ROOT).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
        for source in SOURCES
        for path in sorted((ROOT / source).rglob("*.py"))
    }


@pytest.fixture(scope="module")
def found(modules):
    walked = {path: walk(tree) for path, tree in modules.items()}
    return tuple(
        {f"{path}::{where}" for path, pair in walked.items() for where in pair[kind]}
        for kind in (0, 1)
    )


def test_the_walk_sees_a_copy_and_a_bare_spawn():
    uses, spawns = walk(
        ast.parse(
            "import os, subprocess as sp\n"
            "from os import environ as e\n"
            "from asyncio import create_subprocess_exec\n"
            "def copied(): return dict(os.environ)\n"
            "def imported(): return {**e}\n"
            "def method(): return os.environ.copy()\n"
            "def looked_up(): return os.environ['A'], os.environ.get('B'), 'C' in os.environ\n"
            "def bare(): sp.run(['x'])\n"
            "async def awaited(): await create_subprocess_exec('x')\n"
            "def given(): sp.run(['x'], env={})\n"
        )
    )
    assert uses == {"copied", "imported", "method"}
    assert spawns == {"bare", "awaited"}


def test_every_whole_use_of_the_environment_is_classed(found):
    assert found[0] == WHOLE_USES.keys()


def test_every_spawn_that_names_no_environment_is_classed(found):
    assert found[1] == SPAWNS_WITHOUT_ENV.keys()


def test_every_lionagi_name_is_listed_or_recorded_as_not_passed(modules):
    read = set()
    for path, tree in modules.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                read.add(node.value)
            elif (
                path == "lionagi/config.py"  # its settings fields are read by their own names
                and isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
            ):
                read.add(node.target.id)
    read = {name for name in read if re.fullmatch(r"LIONAGI_[A-Z0-9_]+", name)}
    listed = {name for name in _COMMON_NAMES if name.startswith("LIONAGI_")}
    matched = {name: [p for p in NOT_PASSED if fnmatchcase(name, p)] for name in read - listed}
    assert not [name for name, patterns in matched.items() if not patterns]
    assert {p for patterns in matched.values() for p in patterns} == NOT_PASSED.keys()
    assert listed - read == _BUILT_NAMES
    assert not [
        name
        for name in listed - {"LIONAGI_MCP_JOB_RUN_ID"}
        for p in NOT_PASSED
        if fnmatchcase(name, p)
    ]
