# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A Claude Code launch holding an agent profile's ``read_roots`` (ADR-0041 Amendment 16).

The launch needs the user settings to declare ``child_sandbox.single_tenant_uid``, and a passing
read record for the exact binary with Bash passed. The child gets Bash alone, no MCP server, the
read rules the probe measured, and a temporary directory of its own. The binaries and records come
from the probe's own tests, run against the fake claude there; HOME is a throwaway directory.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import stat
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError

from ..agent.test_profile_deny_read import _role, _wire_run
from .test_claude_read_probe import _AS_MEASURED, _binary, _isolated, _recorded  # noqa: F401

child_sandbox = importlib.import_module("lionhub.agent.child_sandbox")
claude_code = importlib.import_module("lionhub.providers.anthropic.claude_code")
probe_module = importlib.import_module("lionhub.providers.anthropic.claude_read_probe")

DECLARED = {"child_sandbox": {"single_tenant_uid": True}}
OFF = child_sandbox.ChildSandboxPolicy(False, (), ())
#: How every refusal of the roots begins.
REFUSED = "agent profile 'p' declares read_roots, which this run cannot hold: "


@pytest.fixture(autouse=True)
def _launch(monkeypatch, tmp_path):
    """A throwaway HOME, the declaration in the user settings, a Claude binary at the sandbox's
    floor and no host sandbox backend check. A test that needs other settings replaces them."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "lionagi-home"))
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("LIONAGI_LOGINS_DIR", raising=False)
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "lionagi-home" / "state.db")
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: DECLARED)
    monkeypatch.setattr(
        child_sandbox, "_cli_version", lambda binary: child_sandbox.CLAUDE_CLI_FLOOR
    )
    monkeypatch.setattr(child_sandbox, "check_sandbox_backend", lambda: None)


def _work(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return work


def _docs(tmp_path: Path) -> str:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    return str(docs)


def _temp(tmp_path: Path) -> str:
    temp = tmp_path / "ct"
    temp.mkdir(exist_ok=True)
    return str(temp)


def _admit(binary, tmp_path, settings=DECLARED, policy=None):
    if policy is None:
        policy = child_sandbox.resolve_child_sandbox(None, settings)
    return child_sandbox.admit_claude_read_roots(
        "p", policy, binary=str(binary), workspace=_work(tmp_path), settings=settings
    )


def _launchable(monkeypatch, tmp_path, *leaks):
    """The binary a request resolves, with the read record the probe wrote for it."""
    binary, path = _recorded(tmp_path, *leaks)
    monkeypatch.setattr(claude_code, "resolve_claude_cli", lambda: str(binary))
    return binary, path


def _request(tmp_path, **kwargs):
    kwargs.setdefault("profile_read_roots", (_docs(tmp_path),))
    kwargs.setdefault("read_temp_dir", _temp(tmp_path))
    return claude_code.ClaudeCodeRequest(prompt="hi", repo=_work(tmp_path), **kwargs)


def _settings_json(args):
    values = [args[i + 1] for i, arg in enumerate(args) if arg == "--settings"]
    assert len(values) == 1
    return json.loads(values[0])


def _flag_values(args, flag):
    return [args[i + 1] for i, arg in enumerate(args) if arg == flag]


# ------------------------------------------------------------------------------ the declaration
def test_the_declaration_defaults_to_false_and_is_read_from_the_user_settings():
    assert child_sandbox.single_tenant_uid_declared({}) is False
    assert child_sandbox.single_tenant_uid_declared({"child_sandbox": {}}) is False
    assert child_sandbox.single_tenant_uid_declared(DECLARED) is True
    # With no settings handed in, the user settings file is read (here, the fixture's).
    assert child_sandbox.single_tenant_uid_declared() is True
    # The key is one the settings block accepts.
    assert child_sandbox.resolve_child_sandbox(None, DECLARED).enabled


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_the_declaration_must_be_true_or_false(value):
    settings = {"child_sandbox": {"single_tenant_uid": value}}
    with pytest.raises(ConfigurationError, match="single_tenant_uid must be true or false"):
        child_sandbox.single_tenant_uid_declared(settings)
    with pytest.raises(ConfigurationError, match="single_tenant_uid must be true or false"):
        child_sandbox.resolve_child_sandbox(None, settings)


def test_the_declaration_is_refused_in_a_profile_entry_and_in_an_extends_file(tmp_path):
    entry = {
        "child_sandbox": {"profiles": {"scout": {"allow_read": [], "single_tenant_uid": True}}}
    }
    with pytest.raises(ConfigurationError, match=r"unknown keys \['single_tenant_uid'\]"):
        child_sandbox.resolve_child_sandbox(None, entry)
    layer = tmp_path / "layer.yaml"
    layer.write_text("single_tenant_uid: true\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match=r"unknown keys \['single_tenant_uid'\]"):
        child_sandbox.resolve_child_sandbox(None, {"child_sandbox": {"extends": [str(layer)]}})


# -------------------------------------------------------------------------------- the admission
@pytest.mark.parametrize(
    "settings", [{}, {"child_sandbox": {}}, {"child_sandbox": {"single_tenant_uid": False}}]
)
def test_without_the_declaration_the_launch_is_refused_naming_the_key_and_the_shared_directory(
    tmp_path, settings
):
    binary, _ = _recorded(tmp_path)
    with pytest.raises(ConfigurationError) as refused:
        _admit(binary, tmp_path, settings)
    text = str(refused.value)
    assert text.startswith(REFUSED)
    assert "child_sandbox.single_tenant_uid" in text
    assert probe_module._shared_claude_temp()[0] in text
    assert "Claude Code has no other way to run a read-confined profile" in text


def test_the_declaration_is_checked_before_the_record(tmp_path):
    binary = _binary(tmp_path / "bin")
    with pytest.raises(ConfigurationError, match="single_tenant_uid") as refused:
        _admit(binary, tmp_path, {})
    assert "has no read record" not in str(refused.value)


def test_a_switched_off_sandbox_is_refused_before_anything_else(tmp_path):
    binary = _binary(tmp_path / "bin")
    with pytest.raises(
        ConfigurationError, match="declares read_roots, which only the child sandbox"
    ):
        _admit(binary, tmp_path, {}, policy=OFF)


def test_a_launch_with_no_claude_binary_is_refused(tmp_path):
    policy = child_sandbox.resolve_child_sandbox(None, DECLARED)
    with pytest.raises(ConfigurationError, match="Claude Code CLI cannot be found") as refused:
        child_sandbox.admit_claude_read_roots(
            "p", policy, binary=None, workspace=_work(tmp_path), settings=DECLARED
        )
    assert str(refused.value).startswith(REFUSED)


def _no_record(tmp_path):
    return _binary(tmp_path / "bin")


def _rewritten(tmp_path):
    binary, _ = _recorded(tmp_path)
    binary.write_text(binary.read_text() + "# changed\n")
    return binary


def _other_sha256(tmp_path):
    binary, path = _recorded(tmp_path)
    record = json.loads(path.read_text())
    record["sha256"] = "0" * 64
    path.write_text(json.dumps(record))
    return binary


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (_no_record, "has no read record"),
        (_rewritten, "has no read record"),
        (_other_sha256, "names another binary"),
        (lambda tmp_path: _recorded(tmp_path, "stat")[0], "Bash is failed"),
        (
            lambda tmp_path: _recorded(tmp_path, *_AS_MEASURED)[0],
            "does not show reads denied by default",
        ),
    ],
    ids=["no_record", "rewritten", "other_sha256", "bash_failed", "verdict_fails"],
)
def test_a_launch_without_a_passing_record_is_refused(tmp_path, make, reason):
    binary = make(tmp_path)
    with pytest.raises(ConfigurationError) as refused:
        _admit(binary, tmp_path)
    assert str(refused.value).startswith(REFUSED)
    assert reason in str(refused.value)


def test_a_workspace_holding_the_record_directory_is_refused(tmp_path):
    binary, path = _recorded(tmp_path)
    policy = child_sandbox.resolve_child_sandbox(None, DECLARED)
    with pytest.raises(ConfigurationError, match="could write a record"):
        child_sandbox.admit_claude_read_roots(
            "p", policy, binary=str(binary), workspace=path.parent.parent, settings=DECLARED
        )


def test_a_declared_launch_on_a_passing_record_returns_what_its_run_json_carries(tmp_path):
    binary, path = _recorded(tmp_path)
    record = json.loads(path.read_text())
    assert _admit(binary, tmp_path) == {
        "single_tenant_uid": True,
        "shared_temp": list(probe_module._shared_claude_temp()),
        "binary": record["binary"],
        "version": "2.1.330",
        "sha256": record["sha256"],
        "probed_at": record["probed_at"],
    }


# ----------------------------------------------------------------------------- the read rules
def test_the_launch_reads_under_the_rules_the_probe_measured(tmp_path):
    docs, work, temp = _docs(tmp_path), _work(tmp_path), _temp(tmp_path)
    rules = probe_module.launch_read_rules(
        (docs,),
        cwd=str(work),
        write_roots=("~/.cache/uv",),
        claude_tmp=temp,
        deny_read=("~/.ssh",),
    )
    assert rules["denyRead"] == ["/", "~/.ssh"]
    allow = rules["allowRead"]
    assert allow[:3] == [docs, str(work), os.path.expanduser("~/.cache/uv")]
    assert set(probe_module._system_read_roots()) <= set(allow)
    assert os.path.join(temp, f"claude-{os.getuid()}") in allow
    assert set(probe_module._shared_claude_temp()) <= set(allow)
    # The interpreter's linked directory, outside every root, as in the probe's run.
    assert str(tmp_path / "interp" / "store" / "minor") in allow
    assert len(allow) == len(set(allow))


# --------------------------------------------------------------------------------- the request
def test_a_read_confined_child_is_handed_bash_alone_and_no_mcp_server(monkeypatch, tmp_path):
    _launchable(monkeypatch, tmp_path)
    for tools in (None, ["Read", "Bash"], "default"):
        args = _request(tmp_path, tools=tools).as_cmd_args()
        assert _flag_values(args, "--tools") == ["Bash"]
        assert "--strict-mcp-config" in args
        assert "--mcp-config" not in args
    # An explicit empty server set still names none.
    assert "--strict-mcp-config" in _request(tmp_path, mcp_servers={}).as_cmd_args()


@pytest.mark.parametrize(
    "servers",
    [
        {"mcp_servers": {"x": {"command": "true"}}},
        {"mcp_config": '{"mcpServers": {}}'},
    ],
)
def test_a_read_confined_child_is_refused_an_mcp_server(monkeypatch, tmp_path, servers):
    _launchable(monkeypatch, tmp_path)
    with pytest.raises(ConfigurationError, match="MCP server"):
        _request(tmp_path, **servers).as_cmd_args()


def test_the_settings_carry_the_read_rules_the_probe_measured(monkeypatch, tmp_path):
    _launchable(monkeypatch, tmp_path)
    request = _request(tmp_path)
    fs = _settings_json(request.as_cmd_args())["sandbox"]["filesystem"]
    policy = child_sandbox.resolve_child_sandbox(None)
    rules = probe_module.launch_read_rules(
        request.profile_read_roots,
        cwd=str(request.cwd()),
        write_roots=policy.allow_write,
        claude_tmp=_temp(tmp_path),
        deny_read=policy.deny_read,
    )
    assert fs["denyRead"] == ["/", *policy.deny_read] == rules["denyRead"]
    assert fs["allowRead"] == rules["allowRead"]
    assert fs["allowWrite"] == list(policy.allow_write)
    assert _docs(tmp_path) in fs["allowRead"]
    assert os.path.join(_temp(tmp_path), f"claude-{os.getuid()}") in fs["allowRead"]


def test_a_request_without_read_roots_is_launched_as_before(monkeypatch, tmp_path):
    _launchable(monkeypatch, tmp_path)
    args = _request(tmp_path, profile_read_roots=None, read_temp_dir=None).as_cmd_args()
    assert "--tools" not in args
    assert "allowRead" not in _settings_json(args)["sandbox"]["filesystem"]


def test_a_read_confined_child_without_a_temporary_directory_of_its_own_is_refused(
    monkeypatch, tmp_path
):
    _launchable(monkeypatch, tmp_path)
    with pytest.raises(ConfigurationError, match="temporary directory of its own"):
        _request(tmp_path, read_temp_dir=None).as_cmd_args()


def test_a_scratch_directory_is_the_childs_temporary_directory(monkeypatch, tmp_path):
    _launchable(monkeypatch, tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    request = _request(tmp_path, read_temp_dir=None, scratch_dir=str(scratch))
    fs = _settings_json(request.as_cmd_args())["sandbox"]["filesystem"]
    granted = os.path.join(os.path.realpath(scratch), f"claude-{os.getuid()}")
    assert granted in fs["allowRead"]
    assert request._launch_env()["CLAUDE_CODE_TMPDIR"] == os.path.realpath(scratch)


@pytest.mark.parametrize(
    ("settings", "reason"),
    [
        ({}, "child_sandbox.single_tenant_uid"),
        ({"child_sandbox": {"single_tenant_uid": False}}, "child_sandbox.single_tenant_uid"),
        (
            {"child_sandbox": {"enabled": False, "single_tenant_uid": True}},
            "declares read_roots, which only the child sandbox holds",
        ),
    ],
    ids=["absent", "false", "sandbox_off"],
)
def test_the_request_refuses_what_the_admission_refuses(monkeypatch, tmp_path, settings, reason):
    _launchable(monkeypatch, tmp_path)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: settings)
    with pytest.raises(ConfigurationError, match=reason):
        _request(tmp_path).as_cmd_args()


def test_the_request_refuses_a_binary_without_a_passing_record(monkeypatch, tmp_path):
    _launchable(monkeypatch, tmp_path, "stat")
    with pytest.raises(ConfigurationError, match="Bash is failed"):
        _request(tmp_path).as_cmd_args()


def test_the_spawn_gives_the_child_a_private_temporary_directory_and_removes_it(
    monkeypatch, tmp_path
):
    _launchable(monkeypatch, tmp_path)
    seen: dict = {}

    async def fake_ndjson_from_cli(cmd, **kwargs):
        temp = kwargs["env"]["CLAUDE_CODE_TMPDIR"]
        seen.update(
            temp=temp,
            mode=stat.S_IMODE(os.stat(temp).st_mode),
            allow=_settings_json(cmd)["sandbox"]["filesystem"]["allowRead"],
            tools=_flag_values(cmd, "--tools"),
        )
        yield {"type": "result", "is_error": False, "result": "done"}

    monkeypatch.setattr(claude_code, "ndjson_from_cli", fake_ndjson_from_cli)
    request = _request(tmp_path, read_temp_dir=None)

    async def drain():
        return [obj async for obj in claude_code._ndjson_from_cli(request)]

    assert asyncio.run(drain())[-1]["result"] == "done"
    assert seen["mode"] == 0o700
    assert os.path.join(seen["temp"], f"claude-{os.getuid()}") in seen["allow"]
    assert seen["tools"] == ["Bash"]
    assert not os.path.exists(seen["temp"])


def test_the_endpoint_hands_the_roots_in_its_kwargs_to_the_request(tmp_path):
    endpoint = claude_code.ClaudeCodeCLIEndpoint()
    endpoint.config.kwargs["profile_read_roots"] = [_docs(tmp_path)]
    payload, _ = endpoint.create_payload({"messages": [{"role": "user", "content": "hi"}]})
    assert payload["request"].profile_read_roots == (_docs(tmp_path),)
    # The field never reaches a serialized request.
    assert "profile_read_roots" not in payload["request"].model_dump()


# ------------------------------------------------------------------------------------ li agent
def _wire_li_agent(monkeypatch, tmp_path, settings, *leaks):
    """``li agent`` on a role whose profile names one read root, with ``settings`` as the user
    settings and a binary recorded against a fake with ``leaks``; every manifest the run writes
    is kept."""
    import lionhub.serve.cli.agent as agent_mod

    docs = os.path.realpath(_docs(tmp_path))
    state = _wire_run(monkeypatch, tmp_path, _role(f"read_roots:\n  - {docs}\n"))
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: settings)
    _, path = _launchable(monkeypatch, tmp_path, *leaks)
    manifests: list = []
    allocate = agent_mod.allocate_run

    def recording():
        run = allocate()
        run.write_manifest = lambda data: manifests.append(dict(data))
        return run

    monkeypatch.setattr(agent_mod, "allocate_run", recording)
    return agent_mod, state, manifests, docs, path


@pytest.mark.asyncio
async def test_li_agent_launches_on_the_declaration_and_records_it_in_run_json(
    monkeypatch, tmp_path
):
    from lionagi import Branch

    agent_mod, state, manifests, docs, path = _wire_li_agent(monkeypatch, tmp_path, DECLARED)
    seen: dict = {}

    async def fake_operate(self, instruction=None, **kw):
        seen["kwargs"] = dict(self.chat_model.endpoint.config.kwargs)
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    await agent_mod._run_agent(None, "review", agent_name="role")
    assert state["allocated"] == 1
    assert seen["kwargs"]["profile_read_roots"] == [docs]
    record = json.loads(path.read_text())
    assert manifests[0]["read_roots"] == {
        "roots": [docs],
        "single_tenant_uid": True,
        "shared_temp": list(probe_module._shared_claude_temp()),
        "binary": record["binary"],
        "version": "2.1.330",
        "sha256": record["sha256"],
        "probed_at": record["probed_at"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "leaks", "reason"),
    [({}, (), "child_sandbox.single_tenant_uid"), (DECLARED, ("stat",), "Bash is failed")],
    ids=["undeclared", "bash_failed"],
)
async def test_li_agent_refuses_the_launch_before_the_run(
    monkeypatch, tmp_path, settings, leaks, reason
):
    agent_mod, state, manifests, _, _ = _wire_li_agent(monkeypatch, tmp_path, settings, *leaks)
    with pytest.raises(ConfigurationError, match=reason) as refused:
        await agent_mod._run_agent(None, "review", agent_name="role")
    assert "agent profile 'role' declares read_roots" in str(refused.value)
    assert state["allocated"] == 0
    assert manifests == []
