"""The credential providers a backend asks for its key (ADR-0157 D5)."""

import asyncio
import subprocess

import pytest

from lionagi.backends import credentials as mod
from lionagi.backends.credentials import CredentialError, Environment, Key, Keychain, ask, named


def _tool(monkeypatch, tmp_path, line: bytes):
    """A stand-in keychain tool that writes its arguments beside itself and then runs *line*."""
    tool = tmp_path / "security"
    tool.write_bytes(b'#!/bin/sh\nprintf "%s\\n" "$*" > "$0.argv"\n' + line + b"\n")
    tool.chmod(0o755)
    monkeypatch.setattr(mod, "SECURITY", str(tool))
    return tmp_path / "security.argv"


def test_the_environment_provider_reads_its_variable_at_each_call(monkeypatch):
    provider = Environment("EXAMPLE_KEY")
    monkeypatch.delenv("EXAMPLE_KEY", raising=False)
    with pytest.raises(CredentialError, match="^EXAMPLE_KEY: not in the environment$"):
        provider()
    monkeypatch.setenv("EXAMPLE_KEY", "first-made-up-key")
    assert provider() == Key("first-made-up-key", source="EXAMPLE_KEY in the environment")
    monkeypatch.setenv("EXAMPLE_KEY", "second-made-up-key")
    assert provider().value == "second-made-up-key" and provider().account is None
    monkeypatch.setenv("EXAMPLE_KEY", "")
    with pytest.raises(CredentialError, match="not in the environment"):
        provider()  # an empty value is no key


def test_the_keychain_provider_reads_its_item_by_both_names(monkeypatch, tmp_path):
    argv = _tool(monkeypatch, tmp_path, b'printf "sk-ant-made.up.item.0123456789\\n"')
    key = asyncio.run(Keychain("ANTHROPIC_API_KEY", "anthropic_api_key_a")())
    assert key.value == "sk-ant-made.up.item.0123456789" and key.account == "anthropic_api_key_a"
    assert key.source == "the keychain item of account 'anthropic_api_key_a'"
    assert (
        argv.read_text().strip()
        == "find-generic-password -a anthropic_api_key_a -s ANTHROPIC_API_KEY -w"
    )
    assert "made.up.item" not in repr(key)  # the value is left out of the representation


def test_the_keychain_tool_runs_by_its_absolute_path_never_by_a_name_on_path(monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=b"sk-or-v1-made.up.item.0123456789\n")

    monkeypatch.setattr(mod.subprocess, "run", run)
    assert asyncio.run(Keychain("OPENROUTER_API_KEY", "router-pool")()).value == (
        "sk-or-v1-made.up.item.0123456789"
    )
    (argv,) = seen
    assert argv[0] == "/usr/bin/security" and argv[argv.index("-a") + 1] == "router-pool"


@pytest.mark.parametrize(
    "account",
    ["two words", "a;rm", "my-SK-ANT-pool", "sk-or-lookalike", "", "x" * 65],
    ids=["spaced", "shell", "messages-stem", "router-stem", "empty", "long"],
)
def test_a_keychain_account_outside_the_label_form_is_refused_before_the_tool_runs(
    monkeypatch, account
):
    ran = []
    monkeypatch.setattr(mod.subprocess, "run", lambda argv, **kw: ran.append(argv))
    with pytest.raises(ValueError, match="letters, digits") as e:
        Keychain("ANTHROPIC_API_KEY", account)
    assert ran == [] and (not account or account not in str(e.value))
    with pytest.raises(ValueError, match="letters, digits"):
        Keychain(account, "pool-a")  # the service rides the same argv


def test_a_missing_item_names_the_account_and_never_a_value(monkeypatch, tmp_path):
    _tool(monkeypatch, tmp_path, b"exit 44")
    with pytest.raises(
        CredentialError,
        match="^account 'anthropic_api_key_b' has no keychain item under ANTHROPIC_API_KEY$",
    ):
        asyncio.run(Keychain("ANTHROPIC_API_KEY", "anthropic_api_key_b")())

    def timed_out(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(mod.subprocess, "run", timed_out)
    with pytest.raises(CredentialError, match="has no keychain item"):
        asyncio.run(Keychain("ANTHROPIC_API_KEY", "anthropic_api_key_b")())


def test_the_keychain_tool_runs_off_the_event_loop(monkeypatch, tmp_path):
    # the tool takes a while: other coroutines keep running beside the read, where a read on the
    # loop held them all until the tool exited
    _tool(monkeypatch, tmp_path, b'sleep 0.5; printf "sk-ant-made.up.item.0123456789\\n"')
    ticks = []

    async def main():
        async def tick():
            while True:
                ticks.append(None)
                await asyncio.sleep(0.01)

        ticker = asyncio.create_task(tick())
        await asyncio.sleep(0)  # the ticker's first tick
        before = len(ticks)
        key = await Keychain("ANTHROPIC_API_KEY", "anthropic_api_key_a")()
        during = len(ticks) - before
        ticker.cancel()
        return key, during

    key, during = asyncio.run(main())
    assert key.value == "sk-ant-made.up.item.0123456789" and during >= 10


def test_an_account_is_named_only_in_the_label_form():
    assert named("pool-a.1_b") and named("x" * 64)
    assert named("_pool") and named("7-a")
    for name in ("sk-ANT-pool", "pool-sk-or", "a b", "", "x" * 65, "é", 7, None, "-w", ".pool"):
        assert not named(name), name


def test_a_key_refuses_an_account_outside_the_form_and_never_shows_its_value():
    with pytest.raises(CredentialError, match="letters, digits") as e:
        Key("made-up-key-value", account="has space")
    assert "made-up-key-value" not in str(e.value)
    with pytest.raises(CredentialError, match="^a key is a string$"):
        Key(b"made-up-key-value")
    assert "made-up-key-value" not in repr(Key("made-up-key-value", account="a"))


def test_ask_takes_a_key_a_string_or_an_awaitable_of_either_and_nothing_else():
    async def later():
        return Key("made-up-key-value", account="a")

    async def later_text():
        return "made-up-key-value"

    assert asyncio.run(ask(lambda: "made-up-key-value")) == Key("made-up-key-value")
    assert asyncio.run(ask(later)).account == "a"
    assert asyncio.run(ask(later_text)) == Key("made-up-key-value")
    with pytest.raises(CredentialError, match="returns a Key or a string, not NoneType"):
        asyncio.run(ask(lambda: None))
    # a Key built around its own check is refused here, before any envelope could carry the name
    bent = Key("made-up-key-value", account="a")
    object.__setattr__(bent, "account", "sk-ant-lookalike")
    with pytest.raises(CredentialError, match="letters, digits") as e:
        asyncio.run(ask(lambda: bent))
    assert "lookalike" not in str(e.value)
