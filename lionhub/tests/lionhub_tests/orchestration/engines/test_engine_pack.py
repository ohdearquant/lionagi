# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Engine(pack=...): a pack's role settings and policy text reach the agents an engine builds."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

import lionhub.agent.casts.pattern as pattern
import lionhub.orchestration.engines.engine as engine_mod
from lionagi import Branch
from lionagi._errors import ConfigurationError
from lionhub.agent.casts.pack import Pack, RoleConfig, RolePolicy
from lionhub.orchestration.engines.checkpoint import CheckpointError
from lionhub.orchestration.engines.coding import CodingEngine
from lionhub.orchestration.engines.engine import Engine
from lionhub.orchestration.engines.review import ReviewEngine

_CRITIC_MODEL = "openai/gpt-4.1"
_IMPL_MODEL = "openai/gpt-4.1-mini"


def _pack(**configs: RoleConfig) -> Pack:
    base = {
        "critic": RoleConfig(model=_CRITIC_MODEL, effort="high", default_modes=("evidential",)),
        "implementer": RoleConfig(model=_IMPL_MODEL, effort="low", default_modes=("systematic",)),
    }
    base.update(configs)
    return Pack(
        name="team",
        policies={
            "critic": RolePolicy(authority=("Rule on findings only.",)),
            "implementer": RolePolicy(boundaries=("Edit inside the workspace only.",)),
        },
        configs=base,
    )


def _with(
    pack: Pack, role: str, config: RoleConfig | None = None, policy: RolePolicy | None = None
) -> Pack:
    configs, policies = dict(pack.configs), dict(pack.policies)
    if config is not None:
        configs[role] = config
    if policy is not None:
        policies[role] = policy
    return Pack(name=pack.name, policies=policies, configs=configs)


def _modes(spec) -> list[str]:
    return [mode.name for mode in spec.profile.modes]


@pytest.fixture
def built(monkeypatch):
    specs = []

    async def create(spec, **kwargs):
        specs.append(spec)
        return Branch()

    monkeypatch.setattr(engine_mod, "create_agent", create)
    monkeypatch.setattr(engine_mod, "role_profile_route", lambda role: (None, None))
    monkeypatch.setattr(engine_mod, "role_profile_injection", lambda role: None)
    return specs


# -- the agents an engine builds ------------------------------------------------


@pytest.mark.asyncio
async def test_each_role_gets_its_own_pack_settings_and_policy_text(built):
    run = Engine(pack=_pack()).new_run()
    await run.make_agent("critic")
    await run.make_agent("implementer")
    critic, implementer = built

    assert (critic.model, critic.effort, _modes(critic)) == (_CRITIC_MODEL, "high", ["evidential"])
    assert (critic._model_origin, critic._effort_origin) == ("profile", "profile")
    assert "Rule on findings only." in critic._render_policy_block()

    assert (implementer.model, implementer.effort, _modes(implementer)) == (
        _IMPL_MODEL,
        "low",
        ["systematic"],
    )
    block = implementer._render_policy_block()
    assert "Edit inside the workspace only." in block
    assert "Rule on findings only." not in block


@pytest.mark.asyncio
async def test_call_and_engine_settings_outrank_the_pack(built):
    run = Engine(pack=_pack(), model="openai/o3", effort="medium").new_run()
    await run.make_agent("critic")
    await run.make_agent("critic", model="openai/o4-mini", effort="low")
    engine_wide, call = built
    assert (engine_wide.model, engine_wide.effort) == ("openai/o3", "medium")
    assert (call.model, call.effort) == ("openai/o4-mini", "low")
    assert engine_wide._model_origin == "explicit"


_LUNA = "codex/gpt-5.6-luna"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "profile_route", "engine_kwargs", "call_kwargs", "expected"),
    [
        pytest.param(
            RoleConfig(model=_CRITIC_MODEL, effort="low"),
            ("openai/o3", "high"),
            {},
            {},
            (_CRITIC_MODEL, "low"),
            id="the pack's model and effort over the profile's",
        ),
        pytest.param(
            RoleConfig(model=_CRITIC_MODEL),
            ("openai/o3", "high"),
            {},
            {},
            (_CRITIC_MODEL, "high"),
            id="the pack's model at the profile's effort",
        ),
        pytest.param(
            RoleConfig(model=_CRITIC_MODEL, effort="low"),
            ("openai/o3", "high"),
            {"effort": "medium"},
            {},
            (_CRITIC_MODEL, "medium"),
            id="an engine-wide effort over both",
        ),
        pytest.param(
            RoleConfig(model=_CRITIC_MODEL, effort="low"),
            ("openai/o3", "high"),
            {},
            {"effort": "xhigh"},
            (_CRITIC_MODEL, "xhigh"),
            id="a call's effort over both",
        ),
        pytest.param(
            RoleConfig(model=f"{_LUNA}-low"),
            (None, "high"),
            {},
            {},
            (f"{_LUNA}-low", None),
            id="the pack model's suffix over the profile's effort",
        ),
        pytest.param(
            RoleConfig(model=f"{_LUNA}-low", effort="high"),
            (None, None),
            {},
            {},
            (f"{_LUNA}-low", "high"),
            id="the pack's effort over its own model's suffix",
        ),
        pytest.param(
            RoleConfig(model=_LUNA),
            (f"{_LUNA}-high", None),
            {},
            {},
            (_LUNA, None),
            id="a displaced model's suffix is not used",
        ),
        pytest.param(
            RoleConfig(effort="low"),
            (None, "medium"),
            {},
            {"model": f"{_LUNA}-high"},
            (f"{_LUNA}-high", None),
            id="a call model's suffix over both role efforts",
        ),
        pytest.param(
            RoleConfig(effort="low"),
            (None, "medium"),
            {"model": f"{_LUNA}-high"},
            {},
            (f"{_LUNA}-high", None),
            id="an engine-wide model's suffix over both role efforts",
        ),
        pytest.param(
            RoleConfig(effort="low"),
            (f"{_LUNA}-high", None),
            {},
            {},
            (f"{_LUNA}-high", "low"),
            id="the pack's effort over the profile model's suffix",
        ),
        pytest.param(
            RoleConfig(),
            (f"{_LUNA}-low", "high"),
            {},
            {},
            (f"{_LUNA}-low", "high"),
            id="the profile's effort over its own model's suffix",
        ),
    ],
)
async def test_an_agent_takes_model_and_effort_in_one_order(
    built, monkeypatch, config, profile_route, engine_kwargs, call_kwargs, expected
):
    # An effort of None leaves the suffix on the model in force when the agent is built.
    monkeypatch.setattr(engine_mod, "role_profile_route", lambda role: profile_route)
    run = Engine(pack=_pack(critic=config), **engine_kwargs).new_run()
    await run.make_agent("critic", **call_kwargs)
    (spec,) = built
    assert (spec.model, spec.effort) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "origin"),
    [
        pytest.param(_CRITIC_MODEL, "profile", id="no effort anywhere"),
        pytest.param(f"{_LUNA}-low", "explicit", id="the effort is the model's suffix"),
    ],
)
async def test_an_agent_with_no_role_effort_keeps_its_recorded_effort_origin(built, model, origin):
    await Engine(pack=_pack(critic=RoleConfig(model=model))).new_run().make_agent("critic")
    (spec,) = built
    assert (spec.effort, spec._effort_origin) == (None, origin)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "profile_effort", "runs_at"),
    [
        pytest.param(RoleConfig(model=f"{_LUNA}-low"), "high", "low", id="pack suffix"),
        pytest.param(
            RoleConfig(model=f"{_LUNA}-low", effort="high"), None, "high", id="pack effort"
        ),
    ],
)
async def test_the_built_agent_runs_at_the_effort_the_order_picks(
    monkeypatch, config, profile_effort, runs_at
):
    monkeypatch.setattr(engine_mod, "role_profile_route", lambda role: (None, profile_effort))
    monkeypatch.setattr(engine_mod, "role_profile_injection", lambda role: None)
    branch = await Engine(pack=_pack(critic=config)).new_run().make_agent("critic")
    assert branch.chat_model.endpoint.config.kwargs.get("reasoning_effort") == runs_at


@pytest.mark.asyncio
async def test_the_profile_model_applies_when_the_pack_names_none(built, monkeypatch):
    monkeypatch.setattr(engine_mod, "role_profile_route", lambda role: ("openai/o3", None))
    await Engine(pack=_pack(critic=RoleConfig(effort="high"))).new_run().make_agent("critic")
    (spec,) = built
    assert (spec.model, spec.effort) == ("openai/o3", "high")


@pytest.mark.asyncio
async def test_modes_a_stage_names_replace_the_pack_defaults(built):
    await Engine(pack=_pack()).new_run().make_agent("critic", modes=["adversarial"])
    assert _modes(built[0]) == ["adversarial"]


@pytest.mark.asyncio
async def test_without_a_pack_the_default_pack_is_used_and_no_role_settings_apply(built):
    engine = Engine()
    assert engine.pack is None
    await engine.new_run().make_agent("critic")
    (spec,) = built
    assert spec.pack == "default"
    assert (spec.model, spec.effort, _modes(spec)) == (None, None, [])


@pytest.mark.asyncio
async def test_a_role_the_pack_does_not_name_is_refused_before_it_counts(built):
    run = Engine(pack=_pack()).new_run()
    with pytest.raises(ConfigurationError, match="'synthesizer' has no entry in pack 'team'"):
        await run.make_agent("synthesizer")
    assert run.agents_made == 0
    assert built == []


# -- the pack itself ------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "message"),
    [
        (RoleConfig(default_modes=("telepathic",)), "default mode 'telepathic' is unknown"),
        (RoleConfig(default_modes=("fast", "slow")), "default modes 'fast' and 'slow' conflict"),
        (RoleConfig(default_modes=(3,)), "default mode 3 is not a mode name"),
        (
            RoleConfig(default_modes=("evidential", "evidential")),
            "default mode 'evidential' is named twice",
        ),
        (RoleConfig(model=5), "role 'critic': model must be text"),
        (RoleConfig(effort=["high"]), "role 'critic': effort must be text"),
    ],
)
def test_an_invalid_role_setting_is_refused_when_the_engine_is_built(config, message):
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        Engine(pack=_pack(critic=config))


@pytest.mark.parametrize("declared_by", ["first", "second"])
def test_a_conflict_either_mode_declares_is_refused(monkeypatch, declared_by):
    # The shipped modes declare each conflict on both sides; a conflict counts when
    # either side declares it, as it does when the agent's profile is composed.
    other = {"first": "second", "second": "first"}

    def load(name):
        conflicts = {other[name]} if name == declared_by else set()
        return SimpleNamespace(name=name, conflicts_with=frozenset(conflicts))

    monkeypatch.setattr(pattern.Mode, "load", staticmethod(load))
    pack = Pack(
        name="team",
        policies={"critic": RolePolicy()},
        configs={"critic": RoleConfig(default_modes=("first", "second"))},
    )
    with pytest.raises(ConfigurationError, match="default modes 'first' and 'second' conflict"):
        Engine(pack=pack)


def test_a_pack_file_is_read_when_the_engine_is_built(tmp_path):
    path = tmp_path / "team.yaml"
    path.write_text(
        "name: team\n"
        "roles:\n"
        "  critic:\n"
        "    model: openai/gpt-4.1\n"
        "    effort: high\n"
        "    default_modes: [evidential]\n"
        "    authority: [Rule on findings only.]\n"
    )
    for source in (path, str(path)):
        pack = Engine(pack=source).pack
        assert pack.name == "team"
        assert pack.config("critic") == RoleConfig(
            model="openai/gpt-4.1", effort="high", default_modes=("evidential",)
        )
        assert pack.policy("critic").authority == ("Rule on findings only.",)


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "- not\n- a mapping\n",
        "roles: [critic]\n",
        "roles: {critic: [\n",
        "roles: {critic: {authority: 5}}\n",
        b"\xff\xfe\x00",
    ],
    ids=["missing", "not-a-mapping", "roles-not-a-mapping", "not-yaml", "not-a-list", "not-utf8"],
)
def test_an_unreadable_pack_file_is_refused(tmp_path, contents):
    path = tmp_path / "team.yaml"
    if isinstance(contents, bytes):
        path.write_bytes(contents)
    elif contents is not None:
        path.write_text(contents)
    with pytest.raises(ConfigurationError, match="could not be read"):
        Engine(pack=path)


def test_a_pack_of_another_type_is_refused():
    with pytest.raises(ConfigurationError, match="got int"):
        Engine(pack=42)


def test_a_pack_set_after_construction_is_checked_too(tmp_path):
    engine = Engine()
    with pytest.raises(ConfigurationError, match="could not be read"):
        engine.pack = tmp_path / "missing.yaml"
    assert engine.pack is None
    engine.pack = _pack()
    assert engine.pack.name == "team"


# -- stage checkpoints ------------------------------------------------------------

_REVIEW_ROLES = {
    "reviewer_role": "critic",
    "verifier_role": "analyst",
    "synthesis_role": "synthesizer",
}


def _review_store(path, pack):
    engine = ReviewEngine(dimensions=("correctness",), pack=pack, **_REVIEW_ROLES)
    return engine._open_checkpoint(path, "ARTIFACT", ("correctness",))


def test_without_a_pack_the_checkpoint_digest_gains_nothing():
    assert ReviewEngine(dimensions=("correctness",))._pack_digest(("critic",)) == {}


@dataclass(frozen=True, slots=True)
class _TonedPolicy(RolePolicy):
    tone: tuple[str, ...] = ()
    strict: bool = False


def test_the_digest_carries_every_policy_field():
    plain = Engine(pack=_pack())._pack_digest(("critic", "analyst"))
    assert plain["pack"]["analyst"] == {
        "model": None,
        "effort": None,
        "default_modes": [],
        "policy": None,
    }
    assert plain["pack"]["critic"] == {
        "model": _CRITIC_MODEL,
        "effort": "high",
        "default_modes": ["evidential"],
        "policy": {
            "authority": ["Rule on findings only."],
            "boundaries": [],
            "escalations": [],
        },
    }
    toned = _with(_pack(), "critic", policy=_TonedPolicy(tone=("terse",), strict=True))
    policy = Engine(pack=toned)._pack_digest(("critic",))["pack"]["critic"]["policy"]
    assert policy == {
        "authority": [],
        "boundaries": [],
        "escalations": [],
        "tone": ["terse"],
        "strict": True,
    }


@pytest.mark.parametrize(
    ("role", "config", "policy"),
    [
        (
            "critic",
            RoleConfig(model="openai/o3", effort="high", default_modes=("evidential",)),
            None,
        ),
        (
            "critic",
            RoleConfig(model=_CRITIC_MODEL, effort="low", default_modes=("evidential",)),
            None,
        ),
        ("critic", RoleConfig(model=_CRITIC_MODEL, effort="high", default_modes=("slow",)), None),
        ("critic", None, RolePolicy(authority=("Rule on anything.",))),
        ("critic", None, RolePolicy(authority=("Rule on findings only.",), boundaries=("Read.",))),
        ("critic", None, RolePolicy(authority=("Rule on findings only.",), escalations=("Ask.",))),
        ("analyst", RoleConfig(effort="high"), RolePolicy()),
        ("synthesizer", RoleConfig(effort="high"), RolePolicy()),
    ],
    ids=["model", "effort", "modes", "authority", "boundaries", "escalations", "verify", "verdict"],
)
def test_a_review_checkpoint_is_refused_under_another_pack(tmp_path, role, config, policy):
    path = tmp_path / "ckpt.json"
    _review_store(path, _pack()).close()
    _review_store(path, _pack()).close()
    with pytest.raises(CheckpointError, match="different input"):
        _review_store(path, _with(_pack(), role, config, policy))
    with pytest.raises(CheckpointError, match="different input"):
        _review_store(path, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "config", "policy"),
    [
        ("analyst", RoleConfig(effort="high"), RolePolicy()),
        ("implementer", RoleConfig(model=_IMPL_MODEL, effort="high"), None),
    ],
    ids=["plan", "implement"],
)
async def test_a_coding_checkpoint_is_refused_under_another_pack(
    tmp_path, monkeypatch, role, config, policy
):
    path = tmp_path / "ckpt.json"

    async def git(run, args, **kwargs):
        return os.fsencode(tmp_path) + b"\n"

    async def opened(pack):
        engine = CodingEngine(pack=pack)
        monkeypatch.setattr(engine, "_git_bytes", git)
        run = engine.new_run()
        run.task_text, run.experiment_ref, run.workspace = "add foo", "", str(tmp_path)
        (await engine._open_checkpoint(run, path)).close()

    await opened(_pack())
    await opened(_pack())
    with pytest.raises(CheckpointError, match="different input"):
        await opened(_with(_pack(), role, config, policy))
