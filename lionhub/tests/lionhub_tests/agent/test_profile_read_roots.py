# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""An agent profile's ``read_roots`` denies its children every read outside them.

Only an API model's write tool set holds the roots, in the read rules of the macOS sandbox
policy its bash commands and editor writes run under; every other route refuses the run, naming
what is missing (ADR-0041 Amendment 14). HOME is a throwaway directory in every test.
"""

from __future__ import annotations

import importlib
import os
import re
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi._errors import ConfigurationError

from .test_profile_deny_read import (
    OFF,
    SETTINGS,
    _model,
    _role,
    _stage_profile,
    _wire_run,
    _work,
    _worker_profile,
)

child_sandbox = importlib.import_module("lionhub.agent.child_sandbox")
seatbelt = importlib.import_module("lionhub.tools._seatbelt")
spawn = importlib.import_module("lionhub.orchestration.spawn")
factory = importlib.import_module("lionhub.agent.factory")

DOCS = "/opt/docs"
#: The sentence every route's refusal of the roots ends with.
REMEDY = "Run the profile on an API model with 'api_tools: write', or remove read_roots from it."
_ROOTS = f"read_roots:\n  - {DOCS}\n"


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    home = tmp_path.resolve() / "home"
    agents = home / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    (agents / "roots.md").write_text(f"---\nname: roots\n{_ROOTS}---\n")
    (agents / "plain.md").write_text("---\nname: plain\n---\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home / ".lionagi")
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", home / ".lionagi" / "state.db")
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("LIONAGI_LOGINS_DIR", raising=False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: SETTINGS)
    return home


@pytest.fixture
def sandbox_off(monkeypatch):
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: OFF)


# --------------------------------------------------------------------------- the profile key


def test_entries_are_absolute_or_home_relative_and_kept_once():
    assert child_sandbox.profile_read_roots("p", ["~/docs", "/opt/docs//", "~/docs"]) == (
        "~/docs",
        "/opt/docs",
    )


def test_an_empty_list_leaves_only_the_writable_roots_and_the_system_set():
    assert child_sandbox.profile_read_roots("p", []) == ()


def test_a_path_that_does_not_exist_is_accepted(tmp_path):
    absent = str(tmp_path.resolve() / "not-yet" / "docs")
    assert child_sandbox.profile_read_roots("p", [absent]) == (absent,)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (None, "must be a list of non-empty paths"),
        (DOCS, "must be a list of non-empty paths"),
        ([DOCS, ""], "must be a list of non-empty paths"),
        ([3], "must be a list of non-empty paths"),
        (["docs"], "'docs' must be an absolute path or start with '~/'"),
        (["./docs"], "'./docs' must be an absolute path or start with '~/'"),
        (["~/a/../b"], "'~/a/../b' must not contain '.' or '..'"),
        (["/opt/./docs"], "'/opt/./docs' must not contain '.' or '..'"),
    ],
)
def test_a_malformed_value_is_refused_naming_the_entry(value, message):
    with pytest.raises(ConfigurationError, match=re.escape(message)) as refused:
        child_sandbox.profile_read_roots("p", value)
    assert "read_roots" in str(refused.value)


@pytest.mark.parametrize("character", list("*?[]{}"))
def test_a_pattern_is_refused(character):
    with pytest.raises(ConfigurationError, match="is a pattern; name each directory"):
        child_sandbox.profile_read_roots("p", [f"~/docs{character}"])


@pytest.mark.parametrize("where", ["is", "holds"])
def test_a_root_spelling_the_home_in_another_case_is_refused(home, where):
    # The home is <base>/home; the entry names it, or the base above it, in another case.
    target = home if where == "is" else home.parent
    entry = target.parent / target.name.swapcase()
    if not entry.exists():
        pytest.skip("the volume is case-sensitive")
    with pytest.raises(ConfigurationError, match="is the home directory or holds it"):
        child_sandbox.profile_read_roots("p", [str(entry)])


def test_an_entry_through_a_link_is_refused_with_the_spelling_to_write(tmp_path):
    real = tmp_path.resolve() / "real"
    real.mkdir()
    (tmp_path.resolve() / "link").symlink_to(real)
    with pytest.raises(ConfigurationError) as refused:
        child_sandbox.profile_read_roots("p", [str(tmp_path.resolve() / "link" / "docs")])
    assert repr(str(real / "docs")) in str(refused.value)
    assert child_sandbox.profile_read_roots("p", [str(real / "docs")]) == (str(real / "docs"),)


@pytest.mark.parametrize("which", ["~", "~/", "/", "//", "home", "above"])
def test_the_home_directory_and_what_holds_it_are_refused(home, which):
    entry = {"home": str(home), "above": str(home.parent)}.get(which, which)
    with pytest.raises(ConfigurationError, match="home directory or holds it"):
        child_sandbox.profile_read_roots("p", [entry])
    # Control: a directory inside the home directory is a root like any other.
    assert child_sandbox.profile_read_roots("p", [str(home / "docs")]) == (str(home / "docs"),)


def test_the_profile_carries_its_roots_and_reports_them():
    roots = spawn.load_agent_profile("roots")
    assert roots.read_roots == (DOCS,)
    assert "read_roots" not in roots.extra
    assert spawn.profile_config(roots)["read_roots"] == [DOCS]
    plain = spawn.load_agent_profile("plain")
    assert plain.read_roots is None
    assert "read_roots" not in spawn.profile_config(plain)


def test_an_empty_list_is_carried_apart_from_a_key_left_out(home):
    (home / ".lionagi" / "agents" / "empty.md").write_text("---\nread_roots: []\n---\n")
    assert spawn.load_agent_profile("empty").read_roots == ()


def test_a_key_written_with_no_value_refuses_the_profile(home):
    (home / ".lionagi" / "agents" / "bare.md").write_text("---\nread_roots:\n---\n")
    with pytest.raises(ConfigurationError, match="read_roots must be a list"):
        spawn.load_agent_profile("bare")


def test_a_malformed_entry_refuses_the_profile_at_load(home):
    (home / ".lionagi" / "agents" / "bad.md").write_text("---\nread_roots:\n  - docs\n---\n")
    with pytest.raises(ConfigurationError, match="'docs' must be an absolute path"):
        spawn.load_agent_profile("bad")


def test_a_frontmatter_that_does_not_read_refuses_when_it_names_read_roots(home):
    text = "---\nname: [broken\nread_roots:\n  - /opt/docs\n---\nReview.\n"
    (home / ".lionagi" / "agents" / "broken.md").write_text(text)
    with pytest.raises(ConfigurationError, match="read_roots could not be read"):
        spawn.load_agent_profile("broken")


def test_read_roots_in_a_hidden_leading_block_refuses(home):
    # A first line that is not a bare --- hides the block; a line in it setting the key refuses.
    text = "--- # agent\nread_roots:\n  - /opt/docs\n---\nReview.\n"
    (home / ".lionagi" / "agents" / "hidden.md").write_text(text)
    with pytest.raises(ConfigurationError, match="read_roots could not be read"):
        spawn.load_agent_profile("hidden")
    # Control: the same block naming no limiting key loads.
    (home / ".lionagi" / "agents" / "hidden.md").write_text("--- # agent\nname: x\n---\nHi.\n")
    assert spawn.load_agent_profile("hidden").read_roots is None


def test_read_roots_after_the_leading_frontmatter_refuses(home):
    text = "---\nname: late\n---\nReview.\n\n---\nread_roots:\n  - /opt/docs\n---\n"
    (home / ".lionagi" / "agents" / "late.md").write_text(text)
    with pytest.raises(ConfigurationError, match="sets read_roots outside the leading"):
        spawn.load_agent_profile("late")


def test_the_files_searched_report_read_roots(home):
    agents = home / ".lionagi" / "agents"
    names = spawn._profile_files_naming_deny_read
    assert names("roots") == (f"{agents / 'roots.md'} names read_roots",)
    assert names("plain") == ()


# --------------------------------------------------------------------------- routes


def test_only_the_api_write_set_holds_the_roots(monkeypatch):
    refusal = child_sandbox.profile_read_roots_refusal
    assert refusal("anthropic", is_cli=False, api_tools="write") is None
    assert "Claude Code 2.1.337" in refusal("claude_code", is_cli=True)
    assert "Read tool" in refusal("claude_code", is_cli=True)
    assert "codex 0.173.0" in refusal("codex", is_cli=True)
    assert "code 134" in refusal("codex", is_cli=True)
    assert "read tool set" in refusal("anthropic", is_cli=False, api_tools="read")
    # An API model whose tools were not built with the roots, as a flow's worker is not.
    assert "write tool set runs under" in refusal("anthropic", is_cli=False)
    assert "pi provider" in refusal("pi", is_cli=True)
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    assert "has not been measured" in refusal("gemini_code", is_cli=True)
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    assert "sandbox-exec" in refusal("gemini_code", is_cli=True)


def test_every_route_words_the_refusal_one_way():
    refusal = child_sandbox.read_roots_refusal
    assert str(refusal("p", "why")) == (
        f"agent profile 'p' declares read_roots, which this run cannot hold: why. {REMEDY}"
    )
    assert str(refusal(None, "why")).startswith("the agent profile declares read_roots")


def test_the_route_check_refuses_with_the_sandbox_off_first(monkeypatch):
    refuse = child_sandbox.refuse_unheld_read_roots
    refuse("p", "anthropic", is_cli=False, api_tools="write")
    with pytest.raises(ConfigurationError, match="read tool set") as refused:
        refuse("p", "anthropic", is_cli=False, api_tools="read")
    assert str(refused.value).endswith(REMEDY)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: OFF)
    # Even the write set, which holds the roots, is refused: nothing would apply them.
    with pytest.raises(ConfigurationError, match="declares read_roots, which only the child"):
        refuse("p", "anthropic", is_cli=False, api_tools="write")
    # A run refused for its own reason as well names the switched-off sandbox, checked first.
    for provider, is_cli, tools in (("anthropic", False, "read"), ("claude_code", True, None)):
        with pytest.raises(ConfigurationError, match="declares read_roots, which only the child"):
            refuse("p", provider, is_cli=is_cli, api_tools=tools)


@pytest.mark.parametrize("provider", ["claude_code", "codex", "gemini_code", "pi"])
def test_a_cli_model_refuses_the_build(monkeypatch, provider):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    model = _model(provider)
    with pytest.raises(ConfigurationError, match="'roots' declares read_roots") as refused:
        factory._hold_profile_read_roots([model], None, "roots")
    assert str(refused.value).endswith(REMEDY)
    assert model.endpoint.config.kwargs == {}


def test_a_profile_without_the_key_builds_on_any_model():
    factory._hold_profile_read_roots([_model("pi"), _model("claude_code")], None, "plain")


def test_an_api_model_builds_only_when_its_spec_holds_the_same_roots():
    model = _model("anthropic", is_cli=False)
    factory._hold_profile_read_roots([model], SimpleNamespace(_profile_read_roots=(DOCS,)), "roots")
    for spec in (None, SimpleNamespace(_profile_read_roots=("/opt/other",))):
        with pytest.raises(ConfigurationError, match="tools were not given one"):
            factory._hold_profile_read_roots([model], spec, "roots")


@pytest.mark.asyncio
async def test_create_agent_refuses_a_cli_model_for_a_profile_with_roots():
    from lionhub.agent.factory import create_agent
    from lionhub.agent.spec import AgentSpec

    # Control: the same build for a profile that names no roots.
    await create_agent(
        AgentSpec.compose("implementer", model="claude_code/sonnet"),
        load_settings=False,
        sandbox_profile="plain",
    )
    with pytest.raises(ConfigurationError, match="'roots' declares read_roots"):
        await create_agent(
            AgentSpec.compose("implementer", model="claude_code/sonnet"),
            load_settings=False,
            sandbox_profile="roots",
        )


def test_roots_are_refused_while_the_sandbox_is_off_even_an_empty_list(sandbox_off):
    model = _model("anthropic", is_cli=False)
    spec = SimpleNamespace(_profile_read_roots=())
    with pytest.raises(ConfigurationError, match="declares read_roots, which only the child"):
        factory._hold_profile_read_roots([model], spec, "orc", entries=())


# --------------------------------------------------------------------------- API-model tools


@pytest.fixture
def probes_pass(monkeypatch):
    """Both probe records pass; the read record check's arguments are kept."""
    calls: list[dict] = []
    monkeypatch.setattr(
        "lionhub.tools.seatbelt_link_probe.require_passing_link_record", lambda policy: None
    )
    monkeypatch.setattr(
        "lionhub.tools.seatbelt_read_probe.require_passing_read_record",
        lambda policy, **kw: calls.append({"policy": policy, **kw}),
    )
    return calls


def _spec(tmp_path: Path, **kw):
    from lionhub.serve.cli.agent import _make_api_agent_spec

    common = dict(cwd=str(_work(tmp_path)), effort=None, system_prompt=None, role="reviewer")
    return _make_api_agent_spec(**common, **kw)


def test_the_write_tool_set_reads_only_under_the_roots(tmp_path, probes_pass):
    docs = str(tmp_path.resolve() / "docs")
    # Control: without the key the policy reads everywhere and asks for no read record.
    control = _spec(tmp_path, tools="write")
    assert control.seatbelt.read_roots is None
    assert seatbelt._UNRESTRICTED_READ in control.seatbelt.profile()
    assert probes_pass == []
    spec = _spec(tmp_path, tools="write", profile_read_roots=(docs,))
    assert spec.seatbelt.read_roots[0] == docs
    text = spec.seatbelt.profile()
    assert seatbelt._UNRESTRICTED_READ not in text
    assert '(subpath (param "READ_ROOT_0"))' in text
    assert f"READ_ROOT_0={docs}" in spec.seatbelt.wrap(["/usr/bin/true"])
    assert spec._profile_read_roots == (docs,)
    (call,) = probes_pass
    assert call["policy"] is spec.seatbelt
    assert call["workspace"] == str(_work(tmp_path))
    assert call["read_roots"] == (docs,)


def test_the_write_tool_set_is_refused_when_the_read_record_check_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "lionhub.tools.seatbelt_link_probe.require_passing_link_record", lambda policy: None
    )

    def refuse(policy, **kw):
        raise ConfigurationError("has no read probe record")

    monkeypatch.setattr("lionhub.tools.seatbelt_read_probe.require_passing_read_record", refuse)
    with pytest.raises(ConfigurationError, match="has no read probe record"):
        _spec(tmp_path, tools="write", profile_read_roots=())


def test_the_read_tool_set_is_refused(tmp_path, probes_pass):
    with pytest.raises(ConfigurationError, match="declares read_roots.*read tool set") as refused:
        _spec(tmp_path, tools="read", profile_read_roots=(DOCS,))
    assert str(refused.value).endswith(REMEDY)


def test_a_denied_path_inside_a_read_root_stays_denied(tmp_path, probes_pass):
    docs = tmp_path.resolve() / "docs"
    secret = str(docs / "secret.txt")
    spec = _spec(
        tmp_path, tools="write", profile_read_roots=(str(docs),), profile_deny_read=(secret,)
    )
    assert secret in spec.seatbelt.deny_read
    text = spec.seatbelt.profile()
    grant = text.index('(subpath (param "READ_ROOT_0"))')
    # A later rule wins in Seatbelt, so the denial must come after the grant.
    assert text.index('(deny file-read* file-write* (subpath (param "DENY_READ_') > grant


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["reader", "editor"])
async def test_the_path_guard_holds_the_reader_and_editor_to_the_working_directory(
    tmp_path, probes_pass, tool
):
    # The reader and the editor's own reads run in lionagi's process, outside the sandbox: a
    # read root must not widen what they reach, so the path guard keeps them to the working
    # directory.
    docs = tmp_path.resolve() / "docs"
    docs.mkdir()
    (docs / "notes.md").write_text("notes")
    (_work(tmp_path) / "inside.md").write_text("inside")
    spec = _spec(tmp_path, tools="write", profile_read_roots=(str(docs),))
    guards = spec.hook_handlers[f"security_pre:{tool}"]
    for guard in guards:
        assert await guard(tool, "read", {"path": str(_work(tmp_path) / "inside.md")}) is None
    refused = []
    for guard in guards:
        try:
            await guard(tool, "read", {"path": str(docs / "notes.md")})
        except PermissionError as exc:
            refused.append(exc)
    assert refused, f"no guard on {tool} refused a path in a read root outside the cwd"


@pytest.mark.skipif(not seatbelt.seatbelt_available(), reason="needs macOS sandbox-exec")
def test_a_read_inside_a_root_works_and_a_read_outside_fails(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    # A temporary directory of the test's own: the real one is a writable root, and every
    # path under it would read.
    (base / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(base / "tmp"))
    work, docs, outside = base / "work", base / "docs", base / "outside"
    for directory in (work, docs, outside):
        directory.mkdir()
    (docs / "inside.txt").write_text("inside-content")
    (docs / "secret.txt").write_text("secret-content")
    (outside / "target.txt").write_text("outside-content")
    policy = seatbelt.SeatbeltPolicy.for_workspace(
        work, per_leg_uv_cache=True, read_roots=[docs], deny_read=[docs / "secret.txt"]
    )
    script = (
        f'cat "{docs / "inside.txt"}"; echo; cat "{outside / "target.txt"}"; echo "rc=$?"; '
        f'cat "{docs / "secret.txt"}"; echo "rc=$?"'
    )
    result = subprocess.run(
        policy.wrap(["/bin/sh", "-c", script]),
        capture_output=True,
        text=True,
        timeout=60,
        cwd=work,
        check=False,
    )
    assert "inside-content" in result.stdout, result.stderr
    assert "outside-content" not in result.stdout
    assert "secret-content" not in result.stdout
    assert len(re.findall(r"rc=[1-9]", result.stdout)) == 2, result.stdout


# --------------------------------------------------------------------------- before the run


@pytest.mark.asyncio
async def test_li_agent_refuses_the_roots_on_a_cli_model_before_the_run(monkeypatch, tmp_path):
    import lionhub.serve.cli.agent as agent_mod

    state = _wire_run(monkeypatch, tmp_path, _role(_ROOTS))
    with pytest.raises(ConfigurationError, match="'role' declares read_roots") as refused:
        await agent_mod._run_agent(None, "review", agent_name="role")
    # The settings declare no single tenant, so Claude Code cannot hold the roots
    # (ADR-0041 Amendment 16); the launch with the declaration is tested beside the probe.
    assert "child_sandbox.single_tenant_uid" in str(refused.value)
    assert str(refused.value).endswith(REMEDY)
    assert state["allocated"] == 0


@pytest.mark.asyncio
async def test_li_agent_runs_the_same_role_without_the_key(monkeypatch, tmp_path):
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch

    state = _wire_run(monkeypatch, tmp_path, _role(""))

    async def fake_operate(self, instruction=None, **kw):
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    await agent_mod._run_agent(None, "review", agent_name="role")
    assert state["allocated"] == 1


@pytest.mark.asyncio
async def test_li_agent_refuses_the_roots_while_the_sandbox_is_off_before_the_run(
    monkeypatch, tmp_path
):
    import lionhub.serve.cli.agent as agent_mod

    state = _wire_run(monkeypatch, tmp_path, _role(_ROOTS))
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: OFF)
    with pytest.raises(ConfigurationError, match="declares read_roots, which only the child"):
        await agent_mod._run_agent(None, "review", agent_name="role")
    assert state["allocated"] == 0


@pytest.mark.asyncio
async def test_an_orchestrator_with_roots_is_refused_before_its_run(monkeypatch, tmp_path):
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod

    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    profile = spawn._parse_profile("orc", _role(_ROOTS, model="gemini-cli/gemini-2.5-pro"))
    allocated: list = []
    monkeypatch.setattr(orch_mod, "load_agent_profile", lambda name, *a, **kw: profile)
    monkeypatch.setattr(orch_mod, "allocate_run", lambda *a, **kw: allocated.append(1))
    with pytest.raises(ConfigurationError, match="'orc' declares read_roots") as refused:
        await orch_mod.setup_orchestration(
            pattern_name="Fanout",
            model_spec=None,
            agent_name="orc",
            save_dir=tmp_path / "runs",
            cwd=str(tmp_path),
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
            no_mcp_config=True,
        )
    assert "has not been measured" in str(refused.value)
    assert str(refused.value).endswith(REMEDY)
    assert allocated == []


def _roots_worker(roots: tuple[str, ...] | None) -> SimpleNamespace:
    profile = _worker_profile(())
    profile.read_roots = roots
    return profile


@pytest.mark.parametrize("roots", [(DOCS,), ()])
def test_a_worker_whose_role_declares_roots_is_refused_when_built(tmp_path, roots):
    from ..serve.cli.orchestrate.test_worker_artifact_directive import _build_worker

    worker = {"agent_id": "reader", "role": "reader", "bare": False, "is_cli": False}
    # Control: the same worker on the same API model builds when its role declares no roots.
    _env, _imodel, built = _build_worker(
        tmp_path, profile=_roots_worker(None), provider="anthropic", **worker
    )
    assert "imodel_kwargs" in built
    with pytest.raises(ConfigurationError, match="'reader' declares read_roots") as refused:
        _build_worker(tmp_path, profile=_roots_worker(roots), provider="anthropic", **worker)
    assert "tools were not given one" in str(refused.value)
    assert str(refused.value).endswith(REMEDY)


# --------------------------------------------------------------------------- engine stages


@pytest.mark.asyncio
async def test_an_engine_stage_whose_role_declares_roots_is_refused_when_built(home):
    from lionhub.orchestration.engines.engine import Engine

    _stage_profile(home, "critic", _ROOTS)
    run = Engine().new_run()
    with pytest.raises(ConfigurationError, match="'critic' declares read_roots") as refused:
        await run.make_agent("critic", name="c1")
    assert "engine stage takes only the model and effort" in str(refused.value)
    assert str(refused.value).endswith(REMEDY)
    assert run.agents_made == 0


@pytest.mark.asyncio
async def test_an_engine_stage_whose_role_declares_an_empty_list_is_refused(home):
    from lionhub.orchestration.engines.engine import Engine

    _stage_profile(home, "critic", "read_roots: []\n")
    run = Engine().new_run()
    with pytest.raises(ConfigurationError, match="'critic' declares read_roots"):
        await run.make_agent("critic", name="c1")
    # Control: the same role without the key is built.
    _stage_profile(home, "critic")
    branch = await Engine().new_run().make_agent("critic", name="c2")
    assert branch.name == "c2"


@pytest.mark.asyncio
async def test_an_engine_stage_whose_role_has_malformed_roots_is_refused(home):
    from lionhub.orchestration.engines.engine import Engine

    _stage_profile(home, "analyst", "read_roots:\n  - relative/docs\n")
    run = Engine().new_run()
    with pytest.raises(ConfigurationError, match="must be an absolute path"):
        await run.make_agent("analyst", name="a1")
    assert run.agents_made == 0


@pytest.mark.asyncio
async def test_an_engine_stage_whose_role_fails_to_load_and_names_roots_is_refused(home):
    from lionhub.orchestration.engines.engine import Engine

    _stage_profile(home, "critic", _ROOTS + "mcp: everything\n")
    with pytest.raises(Exception) as failed:
        spawn.load_agent_profile("critic")
    assert "read_roots" not in str(failed.value)
    run = Engine().new_run()
    with pytest.raises(ConfigurationError, match="'critic' did not load") as refused:
        await run.make_agent("critic", name="c1")
    assert "critic.md names read_roots" in str(refused.value)
    assert run.agents_made == 0


def test_the_sandbox_off_refusal_names_the_key(home):
    message = str(child_sandbox._sandbox_off_refusal("p", "read_roots"))
    assert "declares read_roots" in message and "remove read_roots" in message
    assert "deny_read" in str(child_sandbox._sandbox_off_refusal("p"))
    assert os.fspath(child_sandbox._settings_file()) in message
