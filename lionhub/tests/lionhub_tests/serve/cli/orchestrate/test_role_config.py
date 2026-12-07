# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0043 wiring: pack-backed mode resolution + casts role/mode composition."""

from __future__ import annotations

import pytest

from lionhub.serve.cli.orchestrate._orchestration import (
    _warn_worker_config_collision,
    build_worker_branch,
    casts_role_system,
    mode_roster,
    resolve_modes,
    role_config,
    setup_orchestration,
)


class TestModeRoster:
    def test_lists_all_mode_names(self):
        from lionhub.agent.casts.pattern import list_modes

        text = mode_roster()
        for m in list_modes():
            assert m in text

    def test_surfaces_role_allowlists(self):
        # analyst restricts modes in the default pack; the planner prompt must
        # advertise that restriction so it never assigns a mode resolve_modes
        # would drop.
        cfg = role_config("analyst")
        assert cfg is not None and cfg.modes_allow
        text = mode_roster()
        assert f"analyst accepts only {', '.join(sorted(cfg.modes_allow))}" in text

    def test_allowlists_match_enforcement(self):
        # Every advertised allowlist must accept its own modes at execution.
        cfg = role_config("critic")
        assert cfg is not None and cfg.modes_allow
        for m in cfg.modes_allow:
            assert resolve_modes("critic", [m]) == [m]

    def test_custom_pack_unknown_mode_not_advertised(self):
        # A custom pack may allowlist a name the mode catalog doesn't know;
        # resolve_modes drops it, so the roster must never advertise it.
        from lionhub.agent.casts.pack import Pack, RoleConfig

        pack = Pack(
            name="custom",
            configs={
                "critic": RoleConfig(modes_allow=("not_a_mode", "premortem")),
                "analyst": RoleConfig(modes_allow=("also_fake",)),
            },
        )
        text = mode_roster(pack)
        assert "not_a_mode" not in text
        assert "also_fake" not in text
        assert "critic accepts only premortem" in text
        assert "analyst accepts no per-task modes (leave empty)" in text
        # Coherence: every advertised entry survives enforcement on the SAME pack.
        assert resolve_modes("critic", ["premortem"], pack) == ["premortem"]
        assert resolve_modes("critic", ["not_a_mode"], pack) == []


class TestResolveModes:
    def test_pack_defaults(self):
        # critic ships with default_modes: [adversarial] in the default pack
        assert resolve_modes("critic") == ["adversarial"]

    def test_override_within_allowlist(self):
        assert resolve_modes("critic", ["premortem"]) == ["premortem"]

    def test_override_outside_allowlist_dropped(self):
        # 'fast' is not in critic's modes_allow
        assert resolve_modes("critic", ["fast"]) == []

    def test_unknown_mode_dropped(self):
        assert resolve_modes("critic", ["not_a_mode"]) == []

    def test_role_with_no_default_modes(self):
        # writer is in the pack but declares no default_modes
        assert resolve_modes("writer") == []

    def test_role_absent_from_pack(self):
        # a name with no pack config resolves to no modes (no crash)
        assert resolve_modes("definitely_not_a_role") == []


class TestCastsRoleSystem:
    def test_modes_extend_the_prompt(self):
        base = casts_role_system("critic")
        with_mode = casts_role_system("critic", modes=["adversarial"])
        assert base is not None and with_mode is not None
        assert len(with_mode) > len(base)  # adversarial behaviors appended

    def test_unknown_role_is_none(self):
        assert casts_role_system("not_a_role") is None

    def test_lion_system_prepended(self):
        sys = casts_role_system("critic")
        assert "LION" in sys[:200] or "lionagi" in sys[:200].lower()


def test_role_config_model_unset_in_default_pack():
    # the shipped pack must not pin a provider
    assert role_config("critic").model is None


def test_casts_reference_describes_model_and_mode_fallbacks():
    from pathlib import Path

    doc = (Path(__file__).resolve().parents[6] / "docs/reference/casts.md").read_text(
        encoding="utf-8"
    )

    assert "role name when a profile has no model" in doc
    assert "without a profile, the orchestration default applies" in doc
    assert "only when `modes_allow` is non-empty" in doc


@pytest.mark.parametrize(
    (
        "case",
        "role",
        "model_override",
        "effort_override",
        "prompt_override",
        "modes",
        "raw_body",
        "expected",
    ),
    [
        (
            "worker model override",
            "researcher",
            "openai/task-model",
            None,
            None,
            None,
            "profile prompt",
            "model=worker override",
        ),
        (
            "effort override",
            "researcher",
            None,
            "high",
            None,
            None,
            "profile prompt",
            "effort=orchestration override",
        ),
        (
            "mode override without allowlist",
            "researcher",
            None,
            None,
            None,
            ["adversarial"],
            "profile prompt",
            "modes=task override",
        ),
        (
            "prompt override",
            "researcher",
            None,
            None,
            "task prompt",
            None,
            "profile prompt",
            "prompt=worker override",
        ),
        (
            "casts role prompt",
            "critic",
            None,
            None,
            None,
            None,
            "",
            "prompt=cast role with pack policy",
        ),
        (
            "generic prompt",
            "custom_worker",
            None,
            None,
            None,
            None,
            "",
            "prompt=generic worker",
        ),
    ],
)
def test_collision_notice_names_resolved_sources(
    monkeypatch,
    case,
    role,
    model_override,
    effort_override,
    prompt_override,
    modes,
    raw_body,
    expected,
):
    from types import SimpleNamespace

    from lionhub.agent.casts.pack import Pack, RoleConfig

    pack = Pack(name="selected", configs={role: RoleConfig()})
    resolved_modes = resolve_modes(role, modes, pack) if modes else None
    profile = SimpleNamespace(
        name=role,
        model="openai/profile-model",
        effort="medium",
        raw_body=raw_body,
    )
    env = SimpleNamespace(
        bare=False,
        effort=effort_override,
        pack=pack,
    )
    notices = []
    monkeypatch.setattr("lionhub.serve.cli.orchestrate._orchestration.warn", notices.append)

    _warn_worker_config_collision(
        env,
        role,
        model_override=model_override,
        model=model_override or profile.model,
        system_prompt_override=prompt_override,
        modes=resolved_modes,
        profile=profile,
        pack_config=pack.config(role),
    )

    assert len(notices) == 1, case
    assert expected in notices[0], case
    if case == "mode override without allowlist":
        assert "validated by pack" not in notices[0]


def test_collision_notice_is_emitted_once_per_environment(monkeypatch):
    from types import SimpleNamespace

    from lionhub.agent.casts.pack import Pack, RoleConfig

    role = "researcher"
    pack = Pack(name="selected", configs={role: RoleConfig()})
    profile = SimpleNamespace(
        name=role,
        model="openai/profile-model",
        effort="medium",
        raw_body="profile prompt",
    )
    notices = []
    monkeypatch.setattr("lionhub.serve.cli.orchestrate._orchestration.warn", notices.append)

    for _ in range(2):
        env = SimpleNamespace(bare=False, effort=None, pack=pack)
        for _ in range(2):
            _warn_worker_config_collision(
                env,
                role,
                model_override=None,
                model=profile.model,
                system_prompt_override=None,
                modes=None,
                profile=profile,
                pack_config=pack.config(role),
            )

    assert len(notices) == 2


@pytest.mark.asyncio
async def test_selected_pack_reaches_worker_prompt(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from lionagi import iModel
    from lionhub.agent.casts.pack import Pack, RoleConfig, RolePolicy

    class _Session:
        def __init__(self):
            self.branches = []

        def include_branches(self, branch):
            self.branches.append(branch)

    pack = Pack(
        name="selected",
        configs={"researcher": RoleConfig()},
        policies={"researcher": RolePolicy(boundaries=("selected-pack-worker-boundary",))},
    )
    env = SimpleNamespace(
        mcp_disabled_by_profile=False,
        run=SimpleNamespace(agent_artifact_dir=lambda name: tmp_path / name),
        worker_artifact_dirs={},
        session=_Session(),
        default_model_spec="openai/gpt-4o-mini",
        bare=False,
        effort=None,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=str(tmp_path),
        command=None,
        reported_completion_markers=set(),
        reported_completion_status=set(),
        team_data=None,
        exchange=None,
        messenger=None,
        roster=None,
        messenger_names=None,
        pack=pack,
        _live_persist=None,
        register_name=lambda _name: None,
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.build_imodel_from_spec",
        lambda *_a, **_kw: iModel(provider="openai", model="gpt-4o-mini", api_key="dummy-key"),
    )

    def missing_profile(_name):
        raise FileNotFoundError

    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", missing_profile
    )

    branch, *_ = await build_worker_branch(
        env, agent_id="researcher", role="researcher", explicit_name="researcher"
    )

    assert "selected-pack-worker-boundary" in branch.system.rendered


@pytest.mark.asyncio
async def test_pack_profile_collision_discloses_each_setting_source(tmp_path, monkeypatch):
    """A same-named pack role/profile must not silently compose two configs."""
    from types import SimpleNamespace

    from lionagi import iModel
    from lionhub.agent.casts.pack import Pack, RoleConfig
    from lionhub.orchestration.spawn import AgentProfile

    class _Session:
        def include_branches(self, _branch):
            pass

    profile = AgentProfile(
        name="researcher",
        model="openai/profile-model",
        effort="high",
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    pack = Pack(
        name="selected",
        configs={
            "researcher": RoleConfig(
                model="openai/pack-model",
                effort="low",
                default_modes=("adversarial",),
                modes_allow=("adversarial",),
            )
        },
    )
    env = SimpleNamespace(
        mcp_disabled_by_profile=False,
        run=SimpleNamespace(agent_artifact_dir=lambda name: tmp_path / name),
        worker_artifact_dirs={},
        session=_Session(),
        default_model_spec="openai/default-model",
        bare=False,
        effort=None,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=str(tmp_path),
        command=None,
        reported_completion_markers=set(),
        reported_completion_status=set(),
        team_data=None,
        exchange=None,
        messenger=None,
        roster=None,
        messenger_names=None,
        pack=pack,
        _live_persist=None,
        register_name=lambda _name: None,
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.build_imodel_from_spec",
        lambda *_a, **_kw: iModel(provider="openai", model="gpt-4o-mini", api_key="dummy-key"),
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    notices: list[str] = []
    monkeypatch.setattr("lionhub.serve.cli.orchestrate._orchestration.warn", notices.append)

    await build_worker_branch(
        env,
        agent_id="researcher",
        role="researcher",
        explicit_name="researcher",
    )
    await build_worker_branch(
        env,
        agent_id="researcher-2",
        role="researcher",
        explicit_name="researcher-2",
    )

    assert len(notices) == 1
    notice = notices[0]
    assert "pack 'selected'" in notice
    assert "profile 'researcher'" in notice
    assert "model=pack (over profile)" in notice
    assert "effort=pack (over profile)" in notice
    assert "modes=pack" in notice
    assert "prompt=profile" in notice


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_model", [None, ""])
async def test_pack_profile_collision_model_source_is_profile_when_profile_has_no_model(
    tmp_path, monkeypatch, profile_model
):
    """When the profile contributes no model, the resolved model is the role name
    (via resolve_worker_spec's fallback), not the orchestration default -- the
    disclosure must say so. Both spellings of "no model" are covered: the field
    absent (None) and the field present but empty, which YAML admits and which
    `profile.model or token` treats identically."""
    from types import SimpleNamespace

    from lionagi import iModel
    from lionhub.agent.casts.pack import Pack, RoleConfig
    from lionhub.orchestration.spawn import AgentProfile

    class _Session:
        def include_branches(self, _branch):
            pass

    profile = AgentProfile(
        name="researcher",
        model=profile_model,
        effort="high",
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    pack = Pack(
        name="selected",
        configs={
            "researcher": RoleConfig(
                effort="low",
                default_modes=("adversarial",),
                modes_allow=("adversarial",),
            )
        },
    )
    env = SimpleNamespace(
        mcp_disabled_by_profile=False,
        run=SimpleNamespace(agent_artifact_dir=lambda name: tmp_path / name),
        worker_artifact_dirs={},
        session=_Session(),
        default_model_spec="openai/default-model",
        bare=False,
        effort=None,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=str(tmp_path),
        command=None,
        reported_completion_markers=set(),
        reported_completion_status=set(),
        team_data=None,
        exchange=None,
        messenger=None,
        roster=None,
        messenger_names=None,
        pack=pack,
        _live_persist=None,
        register_name=lambda _name: None,
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.build_imodel_from_spec",
        lambda *_a, **_kw: iModel(provider="openai", model="gpt-4o-mini", api_key="dummy-key"),
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    notices: list[str] = []
    monkeypatch.setattr("lionhub.serve.cli.orchestrate._orchestration.warn", notices.append)

    await build_worker_branch(
        env,
        agent_id="researcher",
        role="researcher",
        explicit_name="researcher",
    )

    assert len(notices) == 1
    notice = notices[0]
    # The role name is what actually resolves as the model spec here (see
    # resolve_worker_spec), never the orchestration default -- pin that.
    assert "model=orchestration default" not in notice
    assert "model=profile (no effective model; role name used as spec)" in notice


def _worker_env(tmp_path, pack, *, effort=None):
    from types import SimpleNamespace

    class _Session:
        def include_branches(self, _branch):
            pass

    return SimpleNamespace(
        mcp_disabled_by_profile=False,
        run=SimpleNamespace(agent_artifact_dir=lambda name: tmp_path / name),
        worker_artifact_dirs={},
        session=_Session(),
        default_model_spec="openai/default-model",
        bare=False,
        effort=effort,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=str(tmp_path),
        command=None,
        reported_completion_markers=set(),
        reported_completion_status=set(),
        team_data=None,
        exchange=None,
        messenger=None,
        roster=None,
        messenger_names=None,
        pack=pack,
        _live_persist=None,
        register_name=lambda _name: None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pack_config", "profile_route", "run_effort", "override", "expected", "notice"),
    [
        pytest.param(
            {"model": "codex/pack-model", "effort": "low"},
            ("codex/profile-model", "high"),
            None,
            None,
            ("codex/pack-model", "low"),
            "effort=pack (over profile)",
            id="the pack's model and effort over the profile's",
        ),
        pytest.param(
            {"model": "codex/pack-model"},
            ("codex/profile-model", "high"),
            None,
            None,
            ("codex/pack-model", "high"),
            "effort=profile, modes=",
            id="the pack's model at the profile's effort",
        ),
        pytest.param(
            {"model": "codex/pack-model", "effort": "low"},
            ("codex/profile-model", "high"),
            "medium",
            None,
            ("codex/pack-model", "medium"),
            "effort=orchestration override (over pack, profile)",
            id="a run-wide effort over both",
        ),
        pytest.param(
            {"model": "codex/pack-model-low"},
            ("codex/profile-model", "high"),
            None,
            None,
            ("codex/pack-model-low", "low"),
            "effort=pack model (over profile)",
            id="the pack model's suffix over the profile's effort",
        ),
        pytest.param(
            {"model": "codex/pack-model-low", "effort": "high"},
            ("codex/profile-model", None),
            None,
            None,
            ("codex/pack-model-low", "high"),
            "effort=pack (over pack model)",
            id="the pack's effort over its own model's suffix",
        ),
        pytest.param(
            {"model": "codex/pack-model"},
            ("codex/profile-model-high", None),
            None,
            None,
            ("codex/pack-model", None),
            "effort=provider default",
            id="a displaced model's suffix is not used",
        ),
        pytest.param(
            {"effort": "low"},
            ("codex/profile-model", "medium"),
            None,
            "codex/task-model-high",
            ("codex/task-model-high", "high"),
            "effort=worker override model (over pack, profile)",
            id="an override model's suffix over both role efforts",
        ),
        pytest.param(
            {"effort": "low"},
            ("codex/profile-model-high", None),
            None,
            None,
            ("codex/profile-model-high", "low"),
            "effort=pack (over profile model)",
            id="the pack's effort over the profile model's suffix",
        ),
        pytest.param(
            {},
            ("codex/profile-model-low", "high"),
            None,
            None,
            ("codex/profile-model-low", "high"),
            "effort=profile (over profile model)",
            id="the profile's effort over its own model's suffix",
        ),
    ],
)
async def test_a_worker_takes_model_and_effort_in_one_order(
    tmp_path, monkeypatch, pack_config, profile_route, run_effort, override, expected, notice
):
    from lionagi import iModel
    from lionhub.agent.casts.pack import Pack, RoleConfig
    from lionhub.orchestration.spawn import AgentProfile

    profile_model, profile_effort = profile_route
    profile = AgentProfile(
        name="researcher",
        model=profile_model,
        effort=profile_effort,
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    pack = Pack(name="selected", configs={"researcher": RoleConfig(**pack_config)})
    built: list[tuple[str, str | None]] = []

    def build(spec, **kwargs):
        built.append((spec, kwargs["effort_override"]))
        return iModel(provider="openai", model="gpt-4o-mini", api_key="dummy-key")

    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.build_imodel_from_spec", build
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    notices: list[str] = []
    monkeypatch.setattr("lionhub.serve.cli.orchestrate._orchestration.warn", notices.append)

    await build_worker_branch(
        _worker_env(tmp_path, pack, effort=run_effort),
        agent_id="researcher",
        role="researcher",
        model_override=override,
        explicit_name="researcher",
    )

    assert built == [expected]
    assert len(notices) == 1
    assert notice in notices[0]


def test_a_spec_that_does_not_parse_lends_no_effort():
    from lionhub.serve.cli.orchestrate._orchestration import _spec_effort

    assert _spec_effort("codex/gpt-5.6-luna-high") == "high"
    # This provider takes no effort, so the spec is refused when its model is built.
    assert _spec_effort("gemini/gemini-2.5-pro-high") is None


@pytest.mark.asyncio
async def test_selected_pack_reaches_orchestrator_prompt(tmp_path):
    pack_path = tmp_path / "selected.yaml"
    pack_path.write_text(
        """\
name: selected
roles:
  orchestrator:
    boundaries:
      - selected-pack-orchestrator-boundary
""",
        encoding="utf-8",
    )

    env = await setup_orchestration(
        pattern_name="PackContinuity",
        model_spec="openai/gpt-4o-mini",
        agent_name=None,
        save_dir=str(tmp_path / "run"),
        cwd=str(tmp_path),
        yolo=False,
        verbose=False,
        effort=None,
        theme=None,
        pack=str(pack_path),
    )

    assert env.pack is not None
    assert "selected-pack-orchestrator-boundary" in env.orc_branch.system.rendered
