# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A CLI account's own model list, read now, decides whether a model is available to it. A list
that cannot be trusted (no sign-in, a model cache the call did not rewrite, any failure to run
or read the listing) is unknown, never unavailable."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

import lionhub.providers.model_availability as availability
import lionhub.providers.openai.codex as codex_mod
from lionhub.providers.model_availability import check_model_availability

LISTED = ("gpt-listed", "gpt-hidden")

# Signed in, codex rewrites <home>/models_cache.json with the time of the fetch and prints the
# account's list; FAKE_MODE picks the other behaviours a check must not trust.
FAKE_CODEX = """#!{python}
import json, os, sys, time
from datetime import datetime, timezone
home = os.environ["CODEX_HOME"]
with open(os.path.join(home, "calls"), "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
time.sleep(float(os.environ.get("FAKE_DELAY", "0")))
mode = os.environ.get("FAKE_MODE", "fetch")
if mode == "sleep":
    with open(os.path.join(home, "pid"), "w") as pid:
        pid.write(str(os.getpid()))
    time.sleep(60)
if mode == "fail":
    sys.exit(3)
if mode in ("fetch", "garbage", "deep"):
    # The shape codex-cli 0.173.0 writes: six fraction digits, then Z.
    stamp = os.environ.get("FAKE_STAMP") or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    with open(os.path.join(home, "models_cache.json"), "w") as cache:
        json.dump({{"fetched_at": stamp, "models": []}}, cache)
if mode == "garbage":
    print("no list here")
    sys.exit(0)
if mode == "deep":
    print("[" * 100000 + "]" * 100000)
    sys.exit(0)
slugs = [s for s in os.environ.get("FAKE_SLUGS", "{listed}").split(",") if s]
rows = [{{"slug": s, "visibility": "hide" if "hidden" in s else "list"}} for s in slugs]
print(json.dumps({{"models": rows}}))
"""


def write_fake_codex(path, listed=LISTED):
    path.write_text(FAKE_CODEX.format(python=sys.executable, listed=",".join(listed)))
    path.chmod(0o755)
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A signed-in codex home, with the fake CLI as the codex binary."""
    monkeypatch.setattr(codex_mod, "CODEX_CLI", str(write_fake_codex(tmp_path / "codex")))
    signed_in = tmp_path / "codex-home"
    signed_in.mkdir()
    (signed_in / "auth.json").write_text("{}")
    return signed_in


def _env(home, **extra):
    return {"PATH": "/usr/bin:/bin", "CODEX_HOME": str(home), **extra}


def _check(model, env):
    return asyncio.run(check_model_availability("codex", model, env=env))


@pytest.mark.parametrize("model", LISTED)
def test_a_model_the_accounts_list_names_is_available(home, model):
    """A slug the list marks hidden is still on the list."""
    answer = _check(model, _env(home))
    assert (answer.model, answer.availability) == (model, "available")
    assert (home / "calls").read_text() == "debug models\n"


def test_a_model_the_fetched_list_does_not_name_is_unavailable(home):
    answer = _check("gpt-other", _env(home))
    assert answer.availability == "unavailable"
    assert "names 2 models" in answer.reason


def test_a_home_with_no_sign_in_is_unknown_and_the_cli_is_not_asked(home):
    """Not signed in, the CLI answers from the list bundled with it, exit 0."""
    (home / "auth.json").unlink()
    answer = _check("gpt-other", _env(home))
    assert answer.availability == "unknown"
    assert "no sign-in" in answer.reason
    assert not (home / "calls").exists()


@pytest.mark.parametrize("cache", [None, "2020-01-01T00:00:00Z", "not a time"])
def test_a_list_the_call_did_not_fetch_is_unknown(home, cache):
    """A printed list with no fresh fetch behind it may be the bundled one, so a model missing
    from it is not refused."""
    if cache is not None:
        (home / "models_cache.json").write_text(json.dumps({"fetched_at": cache}))
    answer = _check("gpt-other", _env(home, FAKE_MODE="bundled"))
    assert answer.availability == "unknown"
    assert "cache was not rewritten" in answer.reason


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        ({"FAKE_MODE": "fail"}, "exited 3"),
        ({"FAKE_MODE": "garbage"}, "expected shape"),
        ({"FAKE_SLUGS": ""}, "expected shape"),
        ({"FAKE_MODE": "deep"}, "expected shape"),
    ],
    ids=["exit", "not-json", "empty-list", "nested-past-the-recursion-limit"],
)
def test_a_listing_that_fails_or_cannot_be_read_is_unknown(home, extra, said):
    answer = _check("gpt-listed", _env(home, **extra))
    assert answer.availability == "unknown"
    assert said in answer.reason


def test_a_model_cache_nested_past_the_recursion_limit_is_unknown(home):
    (home / "models_cache.json").write_text("[" * 100000 + "]" * 100000)
    answer = _check("gpt-other", _env(home, FAKE_MODE="bundled"))
    assert answer.availability == "unknown"
    assert "cache was not rewritten" in answer.reason


def test_a_model_cache_stamped_after_the_check_is_unknown(home):
    """A cache written ahead of time with a later stamp does not show a fetch made now."""
    (home / "models_cache.json").write_text(json.dumps({"fetched_at": "2999-01-01T00:00:00Z"}))
    answer = _check("gpt-other", _env(home, FAKE_MODE="bundled"))
    assert answer.availability == "unknown"
    assert "stamped after the check ended" in answer.reason


_ROUTED_PROFILE = '[profiles.routed]\nmodel_provider = "openrouter"\n'


@pytest.mark.parametrize(
    ("request_settings", "config", "routed"),
    [
        ({"config_overrides": {"model_provider": "openrouter"}}, "", "openrouter"),
        ({"profile": "routed"}, _ROUTED_PROFILE, "openrouter"),
        ({}, 'model_provider = "openrouter"\n', "openrouter"),
        ({"oss": True}, "", "oss"),
        (
            {"profile": "routed", "config_overrides": {"profiles.routed.model_provider": "x"}},
            "",
            "x",
        ),
        ({}, 'profile = "routed"\n' + _ROUTED_PROFILE, "openrouter"),
        ({"config_overrides": {"profile": "routed"}}, _ROUTED_PROFILE, "openrouter"),
        (
            {"profile": "routed", "config_overrides": {"model_provider": "openai"}},
            _ROUTED_PROFILE,
            "openrouter",
        ),
        (
            {"config_overrides": {"model_provider": "openrouter"}},
            'profile = "plain"\n[profiles.plain]\nmodel_provider = "openai"\n',
            "openrouter",
        ),
        ({"config_overrides": {"model_provider": 7}}, "", "<a value of type int>"),
    ],
    ids=[
        "override",
        "p-profile",
        "home-root",
        "oss",
        "dotted-profile-override",
        "home-profile-key",
        "override-profile-key",
        "profile-over-root-override",
        "home-profile-cannot-overturn-an-override",
        "not-text",
    ],
)
def test_a_model_sent_to_another_provider_is_unknown_and_the_cli_is_not_asked(
    home, request_settings, config, routed
):
    """The sign-in's list says nothing about a model served on another provider's key, so a
    model missing from it is not refused."""
    (home / "config.toml").write_text(config)
    answer = asyncio.run(
        check_model_availability(
            "codex", "deepseek-flash", env=_env(home), codex_request=request_settings
        )
    )
    assert answer.availability == "unknown"
    assert f"model provider {routed!r}" in answer.reason
    assert not (home / "calls").exists()


def test_the_sign_ins_provider_named_outright_still_refuses_an_unlisted_model(home):
    """An override naming the default provider wins over a home config that names another."""
    (home / "config.toml").write_text('model_provider = "openrouter"\n')
    answer = asyncio.run(
        check_model_availability(
            "codex",
            "gpt-other",
            env=_env(home),
            codex_request={"config_overrides": {"model_provider": "openai"}},
        )
    )
    assert answer.availability == "unavailable"


@pytest.mark.parametrize(
    "overrides", ["model_provider=openrouter", ["model_provider=openrouter"]], ids=["str", "list"]
)
def test_config_overrides_that_are_not_a_table_are_unknown(home, overrides):
    answer = asyncio.run(
        check_model_availability(
            "codex", "gpt-other", env=_env(home), codex_request={"config_overrides": overrides}
        )
    )
    assert answer.availability == "unknown"
    assert "not a table" in answer.reason
    assert not (home / "calls").exists()


def test_a_root_profile_key_that_is_not_a_name_is_unknown(home):
    (home / "config.toml").write_text("profile = 3\n")
    answer = _check("gpt-other", _env(home))
    assert answer.availability == "unknown"
    assert "profile key is of type int" in answer.reason
    assert not (home / "calls").exists()


def test_a_home_config_that_cannot_be_read_is_unknown(home):
    (home / "config.toml").write_text("model_provider = [")
    answer = _check("gpt-other", _env(home))
    assert answer.availability == "unknown"
    assert "could not be read" in answer.reason
    assert not (home / "calls").exists()


def test_a_listing_that_does_not_answer_is_unknown_and_stopped(home, monkeypatch):
    monkeypatch.setattr(availability, "_LISTING_TIMEOUT", 0.5)
    started = time.monotonic()
    answer = _check("gpt-listed", _env(home, FAKE_MODE="sleep"))
    assert answer.availability == "unknown"
    assert "did not answer" in answer.reason
    assert time.monotonic() - started < 10
    pid = int((home / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_no_codex_cli_is_unknown(monkeypatch, tmp_path):
    monkeypatch.setattr(codex_mod, "CODEX_CLI", None)
    answer = _check("gpt-listed", _env(tmp_path))
    assert answer.availability == "unknown"


def test_the_fetch_time_is_read_to_the_microsecond_in_any_offset(tmp_path):
    cache = tmp_path / "models_cache.json"
    for stamp, micro in (
        ("2026-12-05T01:44:56Z", 0),
        ("2026-12-05T01:44:56.348341Z", 348341),
        ("2026-12-05T01:44:56.123456789Z", 123456),
        ("2026-12-05T03:44:56.5+02:00", 500000),
    ):
        cache.write_text(json.dumps({"fetched_at": stamp}))
        expected = datetime(2026, 12, 5, 1, 44, 56, micro, tzinfo=UTC)
        assert availability._cache_fetched_at(cache) == expected, stamp
    cache.write_text(json.dumps({"fetched_at": 1764899096}))
    assert availability._cache_fetched_at(cache) is None


_STARTED = datetime(2026, 12, 5, 1, 44, 56, 400000, tzinfo=UTC)


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("2026-12-05T01:44:56Z", "unknown"),
        ("2026-12-05T01:44:56.300000Z", "unknown"),
        ("2026-12-05T01:44:56.500000Z", "available"),
        ("2026-12-05T01:44:57Z", "available"),
    ],
    ids=["same-second-no-fraction", "before-the-start", "after-the-start", "next-second"],
)
def test_a_cache_written_before_the_check_began_is_not_taken_as_fetched(
    home, monkeypatch, stamp, expected
):
    readings = [_STARTED, _STARTED + timedelta(seconds=2)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return readings.pop(0)

    monkeypatch.setattr(availability, "datetime", Clock)
    answer = _check("gpt-listed", _env(home, FAKE_STAMP=stamp))
    assert answer.availability == expected, answer.reason


def test_claude_code_is_always_unknown():
    answer = asyncio.run(check_model_availability("claude_code", "sonnet"))
    assert answer.availability == "unknown"
    assert "no command that lists" in answer.reason


def test_an_api_model_has_no_account_list_to_ask():
    assert asyncio.run(check_model_availability("openai", "gpt-5.5")) is None


@pytest.mark.parametrize("expected", ["available", "unavailable", "unknown"])
def test_the_antigravity_probe_answer_and_its_reason_are_passed_on(monkeypatch, expected):
    import lionhub.providers.google.gemini_code as gemini_code
    from lionhub.providers.model_availability import ModelAvailability

    seen = {}
    probed = ModelAvailability("Gemini 4 Neon (High)", expected, f"the probe's {expected} reason")

    async def fake_probe(model, profile):
        seen.update(model=model, profile=profile)
        return probed

    monkeypatch.setattr(gemini_code, "_probe_agy_model", fake_probe)
    answer = asyncio.run(
        check_model_availability(
            "gemini_code", "Gemini 4 Neon (High)", profile={"account": "alpha", "workload": "light"}
        )
    )
    assert answer == probed
    assert seen == {
        "model": "Gemini 4 Neon (High)",
        "profile": {"account": "alpha", "workload": "light"},
    }
