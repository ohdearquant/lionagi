# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The settings probe against a stand-in for Claude Code that needs no port."""

import contextlib
import http.client
import json
import os
import ssl
import sys
from pathlib import Path

import pytest

from lionhub.agent.child_sandbox import _probe_record_dir_entries
from lionhub.providers.anthropic import claude_settings_probe as probe_module
from lionhub.providers.anthropic._child_env import MANAGED_BY_HOST

_PROXIES = {
    "http": ("HTTP_PROXY", "http_proxy"),
    "https": ("HTTPS_PROXY", "https_proxy"),
}


class _Claude:
    """Claude Code as documented, or with one thing broken."""

    def __init__(self, broken=None):
        self.broken = broken
        self.apps = {}
        self.runs = 0

    @contextlib.contextmanager
    def serve(self, app, tls):
        host = f"listener-{len(self.apps)}"
        self.apps[host] = app
        yield host

    def _env(self, env, cwd, settings):
        def block(path):
            return json.loads(Path(path).read_text()).get("env", {})

        pinned = block(settings) if settings else {}
        project = {}
        for name in ("settings.json", "settings.local.json"):
            path = cwd / ".claude" / name
            if path.exists():
                project.update(block(path))
        if self.broken == "settings_replace_the_block" and settings:
            project = {}
        switch = {**env, **project, **pinned}.get(MANAGED_BY_HOST)
        if self.broken == "file_turns_the_switch_off":
            switch = {**env, **pinned, **project}.get(MANAGED_BY_HOST)
        if switch == "1" and self.broken != "no_switch":
            project.pop("ANTHROPIC_BASE_URL", None)
        for scheme, names in _PROXIES.items():
            if self.broken == f"project_{scheme}_proxy_wins":
                pinned = {k: v for k, v in pinned.items() if k not in names}
        return {**env, **project, **pinned}

    def __call__(self, argv, env, cwd):
        self.runs += 1
        settings = argv[argv.index("--settings") + 1] if "--settings" in argv else None
        first = self._env(env, cwd, settings)
        messages = []
        while True:
            now = first if self.broken == "never_reads_again" else self._env(env, cwd, settings)
            url = now["ANTHROPIC_BASE_URL"]
            url = next((now[n] for n in _PROXIES[url.split(":")[0]] if now.get(n)), url)
            body = json.dumps({"tools": [{}], "messages": messages}).encode()
            _, _, answer = self.apps[url.split("://")[1]].answer(
                "POST", "/v1/messages?beta=true", body
            )
            call = json.loads(answer)["content"][0]
            if call["type"] != "tool_use":
                return 0
            now = first if self.broken == "never_reads_again" else self._env(env, cwd, settings)
            text = "rc=0"
            if "printf" in call["input"]["command"]:
                text = f"ordinary={now.get('PROBE_ORDINARY', '')}\nrc=0"
            result = {"type": "tool_result", "tool_use_id": call["id"], "content": text}
            messages.append({"role": "user", "content": [result]})


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home"))

    def _run(broken=None):
        claude = _Claude(broken)
        monkeypatch.setattr(probe_module, "_serve", claude.serve)
        arms, runs = probe_module.probe("/x/claude", runner=claude)
        assert len(runs) == claude.runs
        return {name for name, arm in arms.items() if not arm["passed"]}, runs

    return _run


def test_every_arm_passes_where_the_documentation_holds(run):
    failed, runs = run()
    assert not failed
    assert set(probe_module.REQUIRED_ARMS) - {
        "ordinary_variable_before",
        "ordinary_variable_during",
    } == {name for name in runs if not name.endswith("_control")}
    assert all(
        bool(seen["named_by_project"]) is name.endswith("_control") for name, seen in runs.items()
    )


def _named(*parts):
    return {n for n in probe_module.REQUIRED_ARMS if all(p in n for p in parts)}


@pytest.mark.parametrize(
    "broken, expected",
    [
        ("no_switch", _named("address")),
        ("file_turns_the_switch_off", _named("address", "switch")),
        ("project_http_proxy_wins", _named("http_proxy")),
        ("project_https_proxy_wins", _named("https_proxy")),
        # The control never reaches the listener either, so the case proves nothing.
        ("never_reads_again", _named("during")),
        ("settings_replace_the_block", _named("ordinary")),
    ],
)
def test_each_way_it_can_fail_fails_its_own_arms(run, broken, expected):
    failed, _ = run(broken)
    assert expected and failed == expected


def test_the_runs_use_what_a_launch_uses_and_keep_no_value(run):
    _, runs = run()
    protected, control = runs["address_project_before"], runs["address_project_before_control"]
    assert "--settings" in protected["argv"] and MANAGED_BY_HOST in protected["env_names"]
    assert "--settings" not in control["argv"] and MANAGED_BY_HOST not in control["env_names"]
    assert "--bare" not in protected["argv"]
    assert probe_module.read_probe.PLACEHOLDER_API_KEY not in json.dumps(runs)


@pytest.fixture
def binary(tmp_path, monkeypatch):
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home"))
    path = tmp_path / "claude"
    path.write_text(f"#!{sys.executable}\nprint('2.1.400 (Claude Code)')\n")
    path.chmod(0o755)
    return str(path)


_PASSED = {name: {"passed": True, "evidence": ""} for name in probe_module.REQUIRED_ARMS}


def test_a_passing_record_counts_for_the_binary_it_names(binary):
    problem = probe_module.settings_record_problem
    assert problem(None) == "claude is not on PATH"
    assert "there is no record" in problem(binary)
    path = probe_module.write_record(binary, _PASSED, {})
    assert problem(binary) is None
    # The same path and version with other bytes is another binary.
    with open(binary, "a") as handle:
        handle.write("# changed\n")
    assert "there is no record" in problem(binary)
    os.replace(path, probe_module.settings_record_path(*_identity(binary)))
    assert "another format or binary" in problem(binary).replace("of another", "another")


def test_a_binary_changed_in_place_is_read_again_whatever_its_times_say(binary):
    probe_module.write_record(binary, _PASSED, {})
    assert probe_module.settings_record_problem(binary) is None
    before = os.stat(binary)
    text = Path(binary).read_text()
    Path(binary).write_text(text.replace("'", '"'))
    os.utime(binary, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(binary)
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (
        before.st_size,
        before.st_mtime_ns,
        before.st_ino,
    )
    assert "there is no record" in probe_module.settings_record_problem(binary)


def _identity(binary):
    read = probe_module.read_probe
    resolved = os.path.realpath(binary)
    return resolved, read._binary_version(resolved), read._sha256(resolved)


@pytest.mark.parametrize("arm", [{"passed": False}, {"passed": "yes"}, None])
def test_a_record_with_an_arm_that_did_not_pass_does_not_count(binary, arm):
    arms = dict(_PASSED)
    del arms["https_proxy_local_during"]
    if arm is not None:
        arms["https_proxy_local_during"] = arm
    probe_module.write_record(binary, arms, {})
    assert "did not pass the check of them (https_proxy_local_during)" in (
        probe_module.settings_record_problem(binary)
    )


def test_a_record_that_cannot_be_read_does_not_count_and_is_not_quoted(binary):
    path = probe_module.write_record(binary, _PASSED, {})
    path.write_text("{hidden-value")
    problem = probe_module.settings_record_problem(binary)
    assert "cannot be read (JSONDecodeError)" in problem and "hidden" not in problem


def test_a_confined_child_may_not_edit_the_records(binary):
    assert str(probe_module.settings_record_dir()) in {
        os.path.expanduser(entry) for entry in _probe_record_dir_entries()
    }


@pytest.mark.parametrize("tunnel", [False, True])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_the_listener_answers_both_schemes_directly_and_in_a_tunnel(tmp_path, scheme, tunnel):
    trusted, tls = probe_module._certificate(tmp_path)
    app = probe_module._Listener([])
    with probe_module._serve(app, tls) as host:
        if scheme == "https":
            trust = ssl.create_default_context(cafile=trusted)
            connection = http.client.HTTPSConnection(host, timeout=10, context=trust)
        else:
            connection = http.client.HTTPConnection(host, timeout=10)
        if tunnel:
            connection.set_tunnel("127.0.0.1", 443)
        # The second request goes over the same connection.
        for _ in range(2):
            connection.request("POST", "/v1/messages", b"{}")
            response = connection.getresponse()
            assert response.status == 200 and response.read()
        connection.close()
    assert app.seen == ["CONNECT 127.0.0.1:443"] * tunnel + ["POST /v1/messages"] * 2
