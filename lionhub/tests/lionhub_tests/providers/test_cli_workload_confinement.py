# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A CLI request's ``confinement`` sets its sandbox and ``workload`` only its admission class.

Each builder renders a request with a confinement as it renders a request whose workload is
that class, and a request without one exactly as before: confined by its workload. A request
counted light that asks for the heavy sandbox is refused before anything starts.
"""

from __future__ import annotations

import itertools

import pytest

from lionagi._errors import CLIInputRefusedError
from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest
from lionhub.providers.google.gemini_code import GeminiCodeRequest
from lionhub.providers.openai.codex import CodexCodeRequest
from tests._provider_cli_fixtures import sandbox_on as sandbox_on

_CLASSES = ("light", "heavy")
# Every pair a request may carry: a light workload confined heavy is refused.
_PAIRS = [pair for pair in itertools.product(_CLASSES, _CLASSES) if pair != ("light", "heavy")]


@pytest.fixture(autouse=True)
def _no_host_probe_record(monkeypatch):
    """The codex launch gate would run the host's codex binary to read its version."""
    import lionhub.providers.openai.codex as codex_module

    monkeypatch.setattr(
        codex_module,
        "require_passing_probe_record",
        lambda binary, env=None, cwd=None, table=None, scratch=False: "probe-record",
    )


def _codex_home(tmp_path) -> dict[str, str]:
    # Beside the working directory, not inside it: a write root over CODEX_HOME is refused.
    home = tmp_path.parent / f"{tmp_path.name}-codex-home"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text("")
    return {"CODEX_HOME": str(home)}


def _codex(tmp_path, **kw) -> list[str]:
    return CodexCodeRequest(
        prompt="hi", repo=tmp_path, env=_codex_home(tmp_path), **kw
    ).as_cmd_args()


def _claude(tmp_path, **kw) -> list[str]:
    return ClaudeCodeRequest(prompt="hi", repo=tmp_path, **kw).as_cmd_args()


def _agy(tmp_path, **kw) -> list[str]:
    return GeminiCodeRequest(prompt="hi", repo=tmp_path, **kw).as_cmd_args()


_BUILDERS = pytest.mark.parametrize(
    "build", [_codex, _claude, _agy], ids=["codex", "claude", "agy"]
)


@_BUILDERS
@pytest.mark.parametrize(("workload", "confinement"), _PAIRS)
def test_the_sandbox_is_the_confinements_whatever_the_workload(
    tmp_path, build, workload, confinement
):
    assert build(tmp_path, workload=workload, confinement=confinement) == build(
        tmp_path, workload=confinement
    )


@pytest.mark.parametrize(("workload", "confinement"), _PAIRS)
def test_a_codex_permission_profile_is_the_confinements_whatever_the_workload(
    tmp_path, sandbox_on, workload, confinement
):
    assert _codex(tmp_path, workload=workload, confinement=confinement) == _codex(
        tmp_path, workload=confinement
    )


@_BUILDERS
@pytest.mark.parametrize("workload", _CLASSES)
def test_a_request_without_a_confinement_is_confined_by_its_workload(tmp_path, build, workload):
    assert build(tmp_path, workload=workload) == build(
        tmp_path, workload=workload, confinement=workload
    )


@_BUILDERS
def test_light_confinement_is_a_different_command_line_from_heavy(tmp_path, build):
    # The control for the comparisons above: the two classes do render differently.
    assert build(tmp_path, workload="heavy", confinement="light") != build(
        tmp_path, workload="heavy"
    )


@_BUILDERS
def test_a_light_workload_confined_heavy_is_refused(tmp_path, build):
    with pytest.raises(
        CLIInputRefusedError, match="confinement 'heavy' is refused at workload 'light'"
    ):
        build(tmp_path, workload="light", confinement="heavy")


def test_a_light_codex_confinement_keeps_its_refusals_at_workload_heavy(tmp_path):
    with pytest.raises(CLIInputRefusedError, match="bypass_approvals"):
        _codex(tmp_path, workload="heavy", confinement="light", bypass_approvals=True)


def test_the_confinement_is_not_a_request_field_of_the_payload(tmp_path):
    request = CodexCodeRequest(prompt="hi", repo=tmp_path, workload="heavy", confinement="light")
    assert "confinement" not in request.model_dump()


async def _drain_pi(pi_cli, request):
    async for _ in pi_cli._ndjson_from_cli(request):
        pass


@pytest.fixture
def pi_launches(tmp_path, monkeypatch):
    """Pi's launch point replaced by a recorder; the list holds each command it was handed."""
    import lionhub.providers.pi.cli as pi_cli

    launched: list[list[str]] = []

    async def fake_ndjson(cmd, **_kw):
        launched.append(list(cmd))
        if False:
            yield {}

    monkeypatch.setattr(pi_cli, "PI_CLI", str(tmp_path / "pi-must-not-run"))
    monkeypatch.setattr(pi_cli, "ndjson_from_cli", fake_ndjson)
    return launched


@pytest.mark.asyncio
@pytest.mark.parametrize("workload", _CLASSES)
async def test_pi_refuses_light_confinement_whatever_the_workload(tmp_path, pi_launches, workload):
    import lionhub.providers.pi.cli as pi_cli

    request = pi_cli.PiCodeRequest(
        prompt="hi", repo=tmp_path, workload=workload, confinement="light"
    )
    with pytest.raises(CLIInputRefusedError, match="workload 'light' needs a sandbox"):
        await _drain_pi(pi_cli, request)
    assert pi_launches == []


def test_pi_refuses_a_light_workload_confined_heavy(tmp_path, pi_launches):
    import lionhub.providers.pi.cli as pi_cli

    with pytest.raises(
        CLIInputRefusedError, match="confinement 'heavy' is refused at workload 'light'"
    ):
        pi_cli.PiCodeRequest(prompt="hi", repo=tmp_path, workload="light", confinement="heavy")
    assert pi_launches == []


@pytest.mark.asyncio
async def test_pi_runs_a_heavy_workload_confined_heavy(tmp_path, pi_launches):
    import lionhub.providers.pi.cli as pi_cli

    request = pi_cli.PiCodeRequest(
        prompt="hi", repo=tmp_path, workload="heavy", confinement="heavy"
    )
    await _drain_pi(pi_cli, request)
    assert len(pi_launches) == 1


@pytest.mark.asyncio
async def test_the_agy_model_probe_refuses_a_light_workload_confined_heavy(monkeypatch):
    import lionhub.providers.google.gemini_code as gemini_code

    monkeypatch.setattr(gemini_code, "AGY_CLI", "/agy-must-not-run")
    with pytest.raises(
        CLIInputRefusedError, match="confinement 'heavy' is refused at workload 'light'"
    ):
        await gemini_code._probe_agy_model("m", {"workload": "light", "confinement": "heavy"})
