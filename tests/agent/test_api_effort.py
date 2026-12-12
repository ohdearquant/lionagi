# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Agent effort reaches API request payloads."""

from copy import copy, deepcopy
from dataclasses import fields, replace

import pytest
import yaml

from lionagi._errors import ConfigurationError
from lionhub.agent.factory import create_agent
from lionhub.agent.spec import AgentSpec
from lionhub.providers._chat_schemas import CHAT_MODELS


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["low", "max"])
async def test_anthropic_effort_merges_existing_output_format(monkeypatch, effort):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    branch = await create_agent(
        AgentSpec.compose("implementer", model="anthropic/claude-haiku-5-5", effort=effort),
        load_settings=False,
    )
    output_format = {"type": "json_schema", "schema": {"type": "object"}}
    payload, _ = branch.chat_model.endpoint.create_payload(
        {
            "messages": [{"role": "user", "content": "hi"}],
            "output_config": {"format": output_format},
        }
    )
    assert payload["output_config"] == {"effort": effort, "format": output_format}


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["high", "xhigh"])
async def test_openai_chat_agent_carries_effort(monkeypatch, effort):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    branch = await create_agent(
        AgentSpec.compose("implementer", model="openai/gpt-6-luna", effort=effort),
        load_settings=False,
    )
    endpoint = branch.chat_model.endpoint
    for _ in range(2):
        payload, _ = endpoint.create_payload({"messages": [{"role": "user", "content": "hi"}]})
        assert payload["reasoning_effort"] == effort


@pytest.mark.asyncio
async def test_unknown_effort_provider_is_refused():
    with pytest.raises(ConfigurationError, match="groq.*model.*high"):
        await create_agent(
            AgentSpec.compose("implementer", model="groq/example-model", effort="high"),
            load_settings=False,
        )


def test_known_reasoning_model_remains_reasoning_across_repeated_requests():
    from lionhub.providers._chat_schemas import OpenAIChatCompletionsRequest

    for model in ("gpt-5", "o3", "gpt-5"):
        payload = OpenAIChatCompletionsRequest(
            model=model, messages=[{"role": "user", "content": "hi"}], reasoning_effort="high"
        )
        assert payload.reasoning_effort == "high"


def test_chat_request_drops_effort_only_for_listed_non_reasoning_models():
    from lionhub.providers._chat_schemas import OpenAIChatCompletionsRequest

    def dumped(model):
        return OpenAIChatCompletionsRequest(
            model=model, messages=[{"role": "user", "content": "hi"}], reasoning_effort="low"
        ).model_dump(exclude_none=True)

    assert "reasoning_effort" not in dumped("gpt-4.1")
    assert dumped("gpt-5")["reasoning_effort"] == "low"
    assert dumped("gpt-6-luna")["reasoning_effort"] == "low"


def test_responses_preserves_reasoning_siblings(monkeypatch):
    from lionagi.service.imodel import iModel

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    model = iModel(
        provider="openai", endpoint="responses", model="gpt-6-luna", reasoning={"effort": "high"}
    )
    reasoning = {"summary": "auto"}
    payload, _ = model.endpoint.create_payload({"input": "hello", "reasoning": reasoning})
    assert payload["reasoning"] == {"effort": "high", "summary": "auto"}
    assert reasoning == {"summary": "auto"}


@pytest.mark.asyncio
async def test_anthropic_call_layers_keep_effort_and_do_not_mutate_inputs(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    branch = await create_agent(
        AgentSpec.compose("implementer", model="anthropic/claude-haiku-5-5", effort="max"),
        load_settings=False,
    )
    endpoint = branch.chat_model.endpoint
    request = {
        "messages": [{"role": "user", "content": "hi"}],
        "output_config": {"format": {"type": "json_schema"}, "effort": None},
    }
    payload, _ = endpoint.create_payload(request, output_config={"effort": "low"})
    assert payload["output_config"] == {"format": {"type": "json_schema"}, "effort": "low"}
    assert request["output_config"]["effort"] is None
    payload, _ = endpoint.create_payload({**request, "output_config": None})
    assert payload["output_config"]["effort"] == "max"
    assert endpoint.config.kwargs["output_config"] == {"effort": "max"}


def test_responses_null_does_not_erase_default_effort(monkeypatch):
    from lionagi.service.imodel import iModel

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    endpoint = iModel(
        provider="openai", endpoint="responses", model="gpt-6-luna", reasoning={"effort": "high"}
    ).endpoint
    for value in (None, {"effort": None, "summary": "auto"}):
        payload, _ = endpoint.create_payload({"input": "hello", "reasoning": value})
        assert payload["reasoning"]["effort"] == "high"


def test_responses_maps_flat_effort_to_reasoning(monkeypatch):
    from lionagi.service.imodel import iModel

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    endpoint = iModel(
        provider="openai", endpoint="responses", model="gpt-6-luna", reasoning_effort="high"
    ).endpoint
    payload, _ = endpoint.create_payload({"input": "hello", "reasoning": {"summary": "auto"}})
    assert payload["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "reasoning_effort" not in payload


@pytest.mark.asyncio
async def test_invalid_anthropic_intermediate_layer_is_refused(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    branch = await create_agent(
        AgentSpec.compose("implementer", model="anthropic/claude-haiku-5-5", effort="high"),
        load_settings=False,
    )
    with pytest.raises(ValueError, match="output_config"):
        branch.chat_model.endpoint.create_payload(
            {"messages": [{"role": "user", "content": "hi"}], "output_config": "bad"},
            output_config={"format": {"type": "json_schema"}},
        )


def test_invalid_responses_intermediate_layer_is_refused(monkeypatch):
    from lionagi.service.imodel import iModel

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    endpoint = iModel(
        provider="openai", endpoint="responses", model="gpt-6-luna", reasoning_effort="high"
    ).endpoint
    with pytest.raises(ValueError, match="reasoning"):
        endpoint.create_payload({"input": "hi", "reasoning": "bad"}, reasoning={"summary": "auto"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-4.1",
        "openai/gpt-6-luna",
        "anthropic/claude-haiku-5-5",
        "groq/example-model",
    ],
)
async def test_coding_default_does_not_send_api_effort(monkeypatch, model):
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setenv(key, "synthetic-key")
    spec = AgentSpec.coding(model=model, secure=False)
    assert spec.effort == "high"
    branch = await create_agent(spec, load_settings=False)
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert "reasoning_effort" not in payload
    assert "effort" not in (payload.get("output_config") or {})


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai/gpt-4.1", "groq/example-model"])
async def test_explicit_effort_on_unsupported_api_raises(model):
    with pytest.raises(ConfigurationError, match=r"(openai|groq).*model.*high"):
        await create_agent(
            AgentSpec.coding(model=model, effort="high", secure=False), load_settings=False
        )


@pytest.mark.asyncio
async def test_unlisted_openai_model_forwards_explicit_effort(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    branch = await create_agent(
        AgentSpec.coding(model="openai/new-reasoning-model", effort="high", secure=False),
        load_settings=False,
    )
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert payload["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_assigning_default_effort_explicitly_changes_its_origin():
    spec = AgentSpec.coding(model="groq/example-model", secure=False)
    spec.effort = "high"
    with pytest.raises(ConfigurationError, match="groq.*model.*high"):
        await create_agent(spec, load_settings=False)


@pytest.mark.asyncio
async def test_model_suffix_overrides_coding_default(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    branch = await create_agent(
        AgentSpec.coding(model="openai/gpt-6-luna-xhigh", secure=False), load_settings=False
    )
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert payload["reasoning_effort"] == "xhigh"


def test_origins_are_declared_but_excluded_from_repr_and_equality():
    default = AgentSpec.coding(model="openai/gpt-6-luna", secure=False)
    explicit = replace(default, _model_origin="profile", _effort_origin="explicit")
    assert default == explicit
    assert repr(default) == repr(explicit)
    origins = {f.name for f in fields(default) if f.kw_only and not f.compare and not f.repr}
    assert {"_effort_origin", "_model_origin"} <= origins


@pytest.mark.parametrize("clone", [copy, deepcopy, replace])
def test_copy_preserves_origins_and_reassignment_is_explicit(clone, tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("model: openai/gpt-4.1\neffort: high\n")
    source = AgentSpec.from_yaml(path)
    source.set_origins(effort="default", effort_in_model=True)
    spec = clone(source)
    assert spec._model_origin == "profile"
    assert spec._effort_origin == "default"
    assert spec._effort_in_supplied_model
    spec.model = source.model
    assert spec._model_origin == "explicit"
    assert spec._effort_origin == "default"
    assert spec._effort_in_supplied_model
    spec.effort = source.effort
    assert spec._effort_origin == "explicit"
    assert not spec._effort_in_supplied_model
    assert (source._model_origin, source._effort_origin) == ("profile", "default")


def test_replace_marks_only_changed_setting_explicit(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("model: openai/gpt-4.1\neffort: high\n")
    source = AgentSpec.from_yaml(path)
    source.set_origins(effort="profile", effort_in_model=True)
    other = replace(source, yolo=True)
    assert (other._model_origin, other._effort_origin) == ("profile", "profile")
    changed = replace(other, model=None)
    assert (changed._model_origin, changed._effort_origin) == ("explicit", "profile")
    assert changed._effort_in_supplied_model
    changed = replace(other, effort="low")
    assert (changed._model_origin, changed._effort_origin) == ("profile", "explicit")
    assert not changed._effort_in_supplied_model


@pytest.mark.asyncio
async def test_explicit_unsupported_provider_model_suffix_raises_setting_error():
    with pytest.raises(ConfigurationError, match="gemini.*model.*high"):
        await create_agent(
            AgentSpec.coding(model="gemini/example-model-high", secure=False), load_settings=False
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,expected",
    [
        ("openai/gpt-4.1", None),
        ("anthropic/claude-haiku-5-5", "high"),
    ],
)
async def test_yaml_roundtrip_uses_profile_effort_origin(monkeypatch, tmp_path, model, expected):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    original = AgentSpec.coding(model=model, secure=False)
    path = tmp_path / "agent.yaml"
    original.to_yaml(path)
    loaded = AgentSpec.from_yaml(path)
    branch = await create_agent(loaded, load_settings=False)
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert "reasoning_effort" not in payload
    assert (payload.get("output_config") or {}).get("effort") == expected
    restored = await create_agent(
        AgentSpec.from_yaml(path, trust_origins=True), load_settings=False
    )
    payload, _ = restored.chat_model.endpoint.create_payload(
        {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert "reasoning_effort" not in payload
    assert "effort" not in (payload.get("output_config") or {})


@pytest.mark.asyncio
async def test_explicit_spec_yaml_load_is_profile_origin(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    path = tmp_path / "agent.yaml"
    AgentSpec.compose("implementer", model="openai/gpt-4.1", effort="high").to_yaml(path)
    loaded = AgentSpec.from_yaml(path)
    branch = await create_agent(loaded, load_settings=False)
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert "reasoning_effort" not in payload
    restored = AgentSpec.from_yaml(path, trust_origins=True)
    with pytest.raises(ConfigurationError, match="openai.*gpt-4.1.*high"):
        await create_agent(restored, load_settings=False)
    loaded.effort = "high"
    with pytest.raises(ConfigurationError, match="openai.*gpt-4.1.*high"):
        await create_agent(loaded, load_settings=False)


def test_trusted_yaml_restores_setting_origins_only(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("effort: low\n")
    original = AgentSpec.from_yaml(path, trust_origins=True)
    assert (original._model_origin, original._effort_origin) == ("profile", "profile")
    original.set_origins(effort="default", effort_in_model=True)
    original.to_yaml(path)
    data = yaml.safe_load(path.read_text())
    assert data["setting_origins"] == {
        "model": "profile",
        "effort": "default",
        "effort_in_model": True,
    }
    assert "_effort_in_supplied_model" not in data
    data.update(trust_origins=True, _effort_in_supplied_model=True)
    path.write_text(yaml.safe_dump(data))
    loaded = AgentSpec.from_yaml(path)
    assert (loaded._model_origin, loaded._effort_origin) == ("profile", "profile")
    assert not loaded._effort_in_supplied_model
    restored = AgentSpec.from_yaml(path, trust_origins=True)
    assert (restored._model_origin, restored._effort_origin) == ("profile", "default")
    assert restored._effort_in_supplied_model
    with pytest.raises(TypeError, match="trust_origins"):
        AgentSpec.from_yaml(path, trust_origins="false")


@pytest.mark.parametrize(
    "metadata",
    [
        '"explicit"',
        "null",
        "{effort: explicit}",
        '{model: "true", effort: default}',
        "{model: explicit, effort: [profile]}",
        "{model: explicit, effort: profile, prepared: true}",
        '{model: explicit, effort: profile, effort_in_model: "true"}',
        "{model: explicit, effort: profile, effort_in_model: null}",
        "{model: explicit, effort: profile, effort_in_model: 1}",
        "{model: explicit, effort_in_model: true}",
    ],
)
def test_invalid_origin_metadata_requires_trusted_load_to_be_rejected(tmp_path, metadata):
    path = tmp_path / "profile.yaml"
    path.write_text(f"trust_origins: true\nsetting_origins: {metadata}\n")
    spec = AgentSpec.from_yaml(path)
    assert (spec._model_origin, spec._effort_origin) == ("profile", "profile")
    with pytest.raises(ValueError, match="setting_origins"):
        AgentSpec.from_yaml(path, trust_origins=True)


@pytest.mark.asyncio
async def test_explicit_model_suffix_after_yaml_load_is_explicit(tmp_path):
    path = tmp_path / "agent.yaml"
    AgentSpec.compose("implementer", model="openai/gpt-4.1").to_yaml(path)
    loaded = AgentSpec.from_yaml(path)
    loaded.model = "openai/gpt-4.1-high"
    with pytest.raises(ConfigurationError, match="openai.*gpt-4.1.*high"):
        await create_agent(loaded, load_settings=False)


@pytest.mark.asyncio
async def test_yaml_model_suffix_keeps_profile_origin_after_effort_assignment(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    path = tmp_path / "agent.yaml"
    AgentSpec.compose("implementer", model="openai/gpt-4.1-high").to_yaml(path)
    loaded = AgentSpec.from_yaml(path)
    loaded.effort = None
    branch = await create_agent(loaded, load_settings=False)
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert "reasoning_effort" not in payload


def _openai_model_names_to_walk():
    return (*CHAT_MODELS, "gpt-6-luna", "new-reasoning-model")


def _request_keeps_effort(model):
    from lionhub.providers._chat_schemas import OpenAIChatCompletionsRequest

    request = OpenAIChatCompletionsRequest(
        model=model, messages=[{"role": "user", "content": "hi"}], reasoning_effort="low"
    )
    return request.reasoning_effort == "low"


def _agent_forwards_effort(model):
    from lionhub.agent.factory import _api_effort_kwargs

    try:
        update = _api_effort_kwargs("openai", model, "low")
    except ConfigurationError:
        return False
    return update == {"reasoning_effort": "low"}


def test_request_validator_and_agent_factory_agree_on_every_openai_model_name():
    disagree = [
        model
        for model in _openai_model_names_to_walk()
        if _request_keeps_effort(model) != _agent_forwards_effort(model)
    ]
    assert disagree == []


@pytest.mark.parametrize("model", ["gpt-5", "gpt-4.1", "new-reasoning-model"])
@pytest.mark.parametrize(
    ("verdict", "carries"),
    [("reasoning", True), ("non_reasoning", False), ("unlisted", True)],
)
def test_both_effort_call_sites_follow_one_classifier(monkeypatch, model, verdict, carries):
    from lionhub.providers import _chat_schemas

    monkeypatch.setattr(_chat_schemas, "classify_openai_chat_model", lambda _name: verdict)
    assert _request_keeps_effort(model) is carries
    assert _agent_forwards_effort(model) is carries


def test_classifier_separates_reasoning_non_reasoning_and_unlisted_names():
    from lionhub.providers._chat_schemas import classify_openai_chat_model

    assert classify_openai_chat_model("gpt-5") == "reasoning"
    assert classify_openai_chat_model("o3") == "reasoning"
    assert classify_openai_chat_model("gpt-4.1") == "non_reasoning"
    assert classify_openai_chat_model("gpt-6-luna") == "unlisted"


def _spellings(model: str) -> tuple[str, ...]:
    return (
        model,
        model.upper(),
        f"openai/{model}",
        f"openrouter/openai/{model}",
        f"ft:{model}:acme:custom:abc123",
    )


@pytest.mark.parametrize("model", CHAT_MODELS)
def test_developer_messages_and_the_classifier_agree_on_every_spelling_of_a_listed_model(model):
    from lionhub.providers._chat_schemas import (
        classify_openai_chat_model,
        uses_developer_messages,
    )

    for spelling in _spellings(model):
        verdict = classify_openai_chat_model(spelling)
        assert verdict != "unlisted", spelling
        assert uses_developer_messages(spelling) is (verdict == "reasoning"), spelling


@pytest.mark.parametrize("model", ["openrouter/openai/o3-mini", "ft:o3-mini:acme:custom:abc123"])
def test_a_routed_or_fine_tuned_reasoning_model_drops_sampling_parameters(model):
    from lionhub.providers._chat_schemas import OpenAIChatCompletionsRequest

    payload = OpenAIChatCompletionsRequest(
        model=model,
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.2,
        reasoning_effort="high",
    )
    assert payload.temperature is None
    assert payload.reasoning_effort == "high"
    assert payload.model == model


def test_a_fine_tuned_non_reasoning_model_drops_reasoning_effort():
    from lionhub.providers._chat_schemas import OpenAIChatCompletionsRequest

    payload = OpenAIChatCompletionsRequest(
        model="ft:gpt-4o:acme:custom:abc123",
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.2,
        reasoning_effort="high",
    )
    assert payload.reasoning_effort is None
    assert payload.temperature == 0.2


def _origins(spec: AgentSpec) -> tuple:
    return (spec._model_origin, spec._effort_origin, spec._effort_in_supplied_model)


@pytest.mark.parametrize("setting", ["model", "effort"])
@pytest.mark.parametrize("origin", ["stored", "Explicit", "", 1, ["profile"]])
def test_an_origin_the_trusted_loader_refuses_is_refused_where_it_is_written(setting, origin):
    """The trusted loader takes explicit, profile or default. A spec refuses any other
    origin when it is set or copied in, rather than writing a file its own loader refuses."""
    spec = AgentSpec.compose("implementer", model="openai/gpt-4.1", effort="high")
    spec.set_origins(model="profile", effort="default")
    before = _origins(spec)
    with pytest.raises(ValueError, match=f"the {setting} origin"):
        spec.set_origins(**{setting: origin})
    assert _origins(spec) == before
    with pytest.raises(ValueError, match=f"the {setting} origin"):
        replace(spec, **{f"_{setting}_origin": origin})


@pytest.mark.parametrize("origin", ["explicit", "profile", "default"])
def test_every_origin_a_spec_takes_reloads_from_its_own_yaml(tmp_path, origin):
    spec = AgentSpec.compose("implementer", model="openai/gpt-4.1", effort="high")
    spec.set_origins(model=origin, effort=origin)
    path = tmp_path / "agent.yaml"
    spec.to_yaml(path)
    # A spec without the flag saves the two keys it saved before the flag existed.
    assert yaml.safe_load(path.read_text())["setting_origins"] == {
        "model": origin,
        "effort": origin,
    }
    restored = AgentSpec.from_yaml(path, trust_origins=True)
    assert _origins(restored) == (origin, origin, False)


def test_effort_in_model_is_recorded_only_with_the_effort_origin():
    """The flag says the spec's effort came with a supplied model, so it is recorded with the
    effort's origin: without one it is ignored, and an effort origin set without it clears it.
    Every caller that sets the flag also sets the effort origin."""
    spec = AgentSpec.compose("implementer", model="openai/gpt-4.1", effort="high")
    before = _origins(spec)
    spec.set_origins(effort_in_model=True)
    assert _origins(spec) == before
    spec.set_origins(model="profile", effort_in_model=True)
    assert _origins(spec) == ("profile", "explicit", False)
    with pytest.raises(TypeError, match="effort_in_model"):
        spec.set_origins(effort="profile", effort_in_model=1)
    with pytest.raises(TypeError, match="effort_in_model"):
        spec.set_origins(effort_in_model="true")
    assert _origins(spec) == ("profile", "explicit", False)
    spec.set_origins(effort="profile", effort_in_model=True)
    assert _origins(spec) == ("profile", "profile", True)
    spec.set_origins(model="explicit")
    assert _origins(spec) == ("explicit", "profile", True)
    spec.set_origins(effort="explicit")
    assert _origins(spec) == ("explicit", "explicit", False)


@pytest.mark.parametrize("value", ['"true"', "null", "1", "[true]"])
def test_a_trusted_load_names_effort_in_model_when_it_is_not_a_boolean(tmp_path, value):
    path = tmp_path / "agent.yaml"
    path.write_text(
        f"setting_origins: {{model: profile, effort: default, effort_in_model: {value}}}\n"
    )
    with pytest.raises(ValueError, match="effort_in_model"):
        AgentSpec.from_yaml(path, trust_origins=True)
    assert _origins(AgentSpec.from_yaml(path)) == ("profile", "profile", False)


def test_a_trusted_file_saved_without_the_flag_loads_it_false(tmp_path):
    path = tmp_path / "agent.yaml"
    path.write_text("effort: low\nsetting_origins: {model: profile, effort: default}\n")
    restored = AgentSpec.from_yaml(path, trust_origins=True)
    assert _origins(restored) == ("profile", "default", False)


@pytest.mark.asyncio
async def test_an_effort_already_in_the_supplied_model_is_not_applied_after_a_trusted_reload(
    monkeypatch, tmp_path
):
    """The effort is already in the model the caller supplies, so create_agent sends that
    model as it is. A reload from the spec's own file keeps that; a reload that does not
    trust the file reads the effort as a profile setting and applies it to the model again."""
    from lionagi import iModel
    from lionhub.agent import factory

    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    spec = AgentSpec.compose("implementer", effort="high")
    spec.set_origins(effort="explicit", effort_in_model=True)
    path = tmp_path / "agent.yaml"
    spec.to_yaml(path)
    applied = []
    apply_effort = factory._apply_resolved_model_effort

    def counted(model, effort, **kwargs):
        applied.append(effort)
        return apply_effort(model, effort, **kwargs)

    monkeypatch.setattr(factory, "_apply_resolved_model_effort", counted)

    async def build(loaded: AgentSpec):
        applied.clear()
        supplied = iModel(
            provider="anthropic", model="claude-haiku-5-5", output_config={"effort": "high"}
        )
        branch = await create_agent(loaded, chat_model=supplied, load_settings=False)
        payload, _ = branch.chat_model.endpoint.create_payload(
            {"messages": [{"role": "user", "content": "hi"}]}
        )
        assert payload["output_config"] == {"effort": "high"}
        return branch.chat_model is supplied, list(applied)

    assert await build(AgentSpec.from_yaml(path, trust_origins=True)) == (True, [])
    assert await build(AgentSpec.from_yaml(path)) == (False, ["high"])
