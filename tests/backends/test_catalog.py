"""The backend catalog (lionagi ADR-0157 D9): validated whole when built, resolution failing closed
on a provider it does not hold, a model's facts read by its longest entry, and the output limit a
resolved backend sends."""

import pytest

from lionagi.backends import (
    CATALOG,
    Catalog,
    CatalogError,
    Model,
    OpenRouter,
    Provider,
    _configs,
    catalog,
)
from lionagi.backends.anthropic import Anthropic
from lionagi.backends.catalog import DEFAULT_MAX_TOKENS


def _made(**kw):
    return kw


def test_a_provider_and_model_resolve_to_that_providers_backend_for_the_model():
    got = CATALOG.resolve("openrouter/deepseek/deepseek-v4")
    assert isinstance(got.backend, OpenRouter) and got.backend.model == "deepseek/deepseek-v4"
    assert (got.provider, got.model) == ("openrouter", "deepseek/deepseek-v4")
    # given apart, the model keeps whatever it holds
    assert CATALOG.resolve("OpenRouter", "deepseek/deepseek-v4").model == "deepseek/deepseek-v4"


def test_a_provider_the_catalog_does_not_hold_is_refused_naming_the_ones_it_does():
    for name in ("nope/some-model", "/some-model"):
        with pytest.raises(
            CatalogError, match="in this catalog, which holds anthropic, deepseek, gemini"
        ):
            CATALOG.resolve(name)
    with pytest.raises(CatalogError, match="which holds none"):
        Catalog(providers=()).resolve("openrouter/x")


def test_a_name_with_no_model_is_refused_before_any_backend_is_made():
    made = []
    catalog = Catalog(providers=(Provider(key="p", factory=lambda **kw: made.append(kw)),))
    for name, model in (("p", None), ("p/", None), ("p", " "), ("p", 3)):
        with pytest.raises(CatalogError, match="no model named"):
            catalog.resolve(name, model)
    assert made == []


def test_a_listed_model_carries_its_facts_and_an_unlisted_one_is_sent_with_none_known():
    got = CATALOG.resolve("openrouter/anthropic/claude-opus-5.5")
    assert got.facts == Model(context_window=1_000_000)
    unlisted = CATALOG.resolve("openrouter/some-lab/a-model-nobody-lists")
    assert unlisted.facts == Model() and unlisted.backend.model == "some-lab/a-model-nobody-lists"


def test_a_model_name_reads_the_longest_entry_it_contains():
    provider = Provider(
        key="p",
        factory=_made,
        models={
            "claude-opus": Model(context_window=200_000),
            "claude-opus-5-5": Model(context_window=1_000_000),
        },
    )
    assert provider.model("Claude-Opus-5-5-20261001").context_window == 1_000_000  # a dated release
    assert provider.model("claude-opus-4").context_window == 200_000
    assert provider.model("gpt-6") == Model()


def test_two_entries_of_one_length_both_in_a_name_are_refused_not_guessed():
    provider = Provider(
        key="p",
        factory=_made,
        models={"ab": Model(context_window=1), "bc": Model(context_window=2)},
    )
    with pytest.raises(CatalogError, match=r"reads \['ab', 'bc'\] alike"):
        provider.model("abc")


def test_the_output_limit_is_the_models_ceiling_else_the_default_else_what_the_caller_asks():
    catalog = Catalog(
        providers=(Provider(key="p", factory=_made, models={"small": Model(max_output=8192)}),)
    )
    assert (
        catalog.resolve("p/small").backend["max_tokens"] == 8192
    )  # a ceiling lower than the default
    assert catalog.resolve("p/other").backend["max_tokens"] == DEFAULT_MAX_TOKENS == 32768
    assert catalog.resolve("p/small", max_tokens=1000).backend["max_tokens"] == 1000
    assert catalog.resolve("p/other", max_tokens=100_000).backend["max_tokens"] == 100_000
    with pytest.raises(CatalogError, match="over the model's ceiling of 8192"):
        catalog.resolve("p/small", max_tokens=8193)
    for bad in (0, -1, True, 2.0, "10"):
        with pytest.raises(CatalogError, match="max_tokens is a positive int"):
            catalog.resolve("p/other", max_tokens=bad)


def test_the_callers_options_reach_the_factory_with_the_model_and_limit():
    catalog = Catalog(providers=(Provider(key="p", factory=_made),))
    assert catalog.resolve("p/m", temperature=0.2).backend == {
        "model": "m",
        "max_tokens": DEFAULT_MAX_TOKENS,
        "max_input_tokens": None,
        "temperature": 0.2,
    }


def test_aliases_resolve_to_their_provider_and_names_are_canonical():
    catalog = Catalog(providers=(Provider(key="open-router", factory=_made, aliases=("or",)),))
    assert catalog.resolve("OR/m").provider == "open-router"
    assert Provider(key="p", factory=_made, aliases="q").aliases == ("q",)
    for key in ("Open", "", "-p", "a b", "p/q", 3):
        with pytest.raises(CatalogError, match="is not a key"):
            Provider(key=key, factory=_made)
    with pytest.raises(CatalogError, match="given twice"):
        Provider(key="p", factory=_made, aliases=("q", "q"))


def test_a_name_held_by_two_providers_leaves_no_catalog():
    with pytest.raises(CatalogError, match="'q' names both 'p' and 'q'"):
        Catalog(
            providers=(
                Provider(key="p", factory=_made, aliases=("q",)),
                Provider(key="q", factory=_made),
            )
        )
    with pytest.raises(CatalogError, match="holds Providers, not a dict"):
        Catalog(providers=({"key": "p"},))


def test_a_model_table_is_validated_when_its_provider_is_built_and_cannot_change_after():
    for models, said in (
        ({"Opus": Model()}, "is not lowercase text"),
        ({" ": Model()}, "is not lowercase text"),
        ({"m": {"context_window": 1}}, "is a dict, not a Model"),
    ):
        with pytest.raises(CatalogError, match=said):
            Provider(key="p", factory=_made, models=models)
    with pytest.raises(CatalogError, match="factory is not callable"):
        Provider(key="p", factory="OpenRouter")
    table = {"m": Model(context_window=1)}
    provider = Provider(key="p", factory=_made, models=table)
    table["m"] = Model(context_window=2)  # the caller's dict is copied
    assert provider.model("m").context_window == 1
    with pytest.raises(TypeError):
        provider.models["n"] = Model()


def test_a_fact_is_a_positive_token_count_or_unknown():
    for bad in (0, -5, True, 1.5, "1000"):
        with pytest.raises(CatalogError, match="is a positive int or None"):
            Model(context_window=bad)
        with pytest.raises(CatalogError, match="is a positive int or None"):
            Model(max_output=bad)


def test_the_shipped_catalog_is_each_providers_own_endpoint_and_the_chat_completions_servers():
    keys = [p.key for p in CATALOG.providers]
    assert keys == [
        "anthropic",
        "deepseek",
        "gemini",
        "groq",
        "nvidia_nim",
        "ollama",
        "openai",
        "openai_responses",
        "openrouter",
        "perplexity",
    ]


def test_a_server_of_the_chat_protocol_needs_no_more_than_its_file(tmp_path, monkeypatch):
    (tmp_path / "a_new_one.toml").write_text(
        """
protocol = "chat_completions"
url = "https://api.example.com/v1/chat/completions"
key_variable = "A_NEW_ONES_KEY"

[models]
"large-2.5" = { context_window = 64_000, max_output = 8_000 }
"""
    )
    monkeypatch.setattr(_configs, "_FILES", tmp_path)
    monkeypatch.setenv("A_NEW_ONES_KEY", "made.up.key")
    try:
        made = Catalog((catalog._provider("a_new_one"),)).resolve("a_new_one/large-2.5-mini")
    finally:
        _configs.of.cache_clear()
    assert made.facts == Model(context_window=64_000, max_output=8_000)
    assert made.backend.url == "https://api.example.com/v1/chat/completions"
    assert made.backend.credentials().value == "made.up.key"
    assert made.backend.max_tokens == 8_000 and not made.backend.routing


def test_an_anthropic_model_resolves_to_the_messages_backend_with_its_window():
    got = CATALOG.resolve("anthropic/claude-opus-5-5-20261001")
    assert isinstance(got.backend, Anthropic)
    assert got.provider == "anthropic" and got.model == "claude-opus-5-5-20261001"
    # a dated release reads its family's row, and the input ceiling is that window
    assert got.facts == Model(context_window=1000000)
    assert got.backend.model == "claude-opus-5-5-20261001"
    assert got.backend.max_input_tokens == 1000000
    assert got.backend.max_tokens == DEFAULT_MAX_TOKENS
    assert CATALOG.resolve("anthropic/claude-haiku-4-5").facts.context_window == 200000
    unlisted = CATALOG.resolve("anthropic/claude-next")
    assert unlisted.facts == Model() and unlisted.backend.max_input_tokens is None


@pytest.mark.parametrize(
    "option", [{"url": "https://elsewhere.example/v1/chat/completions"}, {"routing": True}]
)
def test_a_providers_server_is_the_catalogs_and_never_moved_by_an_option(option):
    # the provider's key is read for its own server: an address given at resolution would carry it on
    with pytest.raises(CatalogError, match="is the catalog's own"):
        CATALOG.resolve("openai/gpt-6-luna", **option)


def test_the_input_ceiling_is_the_models_context_window_and_a_callers_is_held_under_it():
    catalog = Catalog(
        providers=(Provider(key="p", factory=_made, models={"big": Model(context_window=200_000)}),)
    )
    assert catalog.resolve("p/big").backend["max_input_tokens"] == 200_000
    assert catalog.resolve("p/other").backend["max_input_tokens"] is None  # unknown: unchecked
    assert catalog.resolve("p/big", max_input_tokens=150_000).backend["max_input_tokens"] == 150_000
    assert catalog.resolve("p/other", max_input_tokens=9).backend["max_input_tokens"] == 9
    # None, asked for, checks nothing even where the window is known
    assert catalog.resolve("p/big", max_input_tokens=None).backend["max_input_tokens"] is None
    with pytest.raises(CatalogError, match="over the model's context window of 200000"):
        catalog.resolve("p/big", max_input_tokens=200_001)
    for bad in (0, -1, 1.5, True, "100"):
        with pytest.raises(CatalogError, match="max_input_tokens is a positive int"):
            catalog.resolve("p/other", max_input_tokens=bad)


def test_every_backend_of_the_catalog_takes_the_input_ceiling():
    for provider in CATALOG.providers:
        backend = CATALOG.resolve(provider.key, "m", max_input_tokens=1000).backend
        assert backend.max_input_tokens == 1000
