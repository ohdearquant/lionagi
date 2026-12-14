# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The scan of global agent profiles for the Codex homes a sandboxed child must not read, and
the profile list, enumerate the same names; a name no role can load is skipped by both; an
unreadable directory, an ambiguous global name, and a frontmatter whose account cannot be read
are refused by name; and the scan's parse warnings come once per version of a file."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent.subscription_accounts import SubscriptionAccountError
from lionhub.orchestration import spawn

# The resource-fork file macOS leaves beside a copy through a volume without extended attributes.
APPLE_DOUBLE = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        \xff\xfe\x80"


def _role(**keys: str) -> str:
    lines = "".join(f"{k}: {v}\n" for k, v in keys.items())
    return f"---\n{lines}---\nYou are a role.\n"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """A global profile directory under a stand-in home, a checkout with its own, and an empty
    parse record, so no other test's files count."""
    home = tmp_path / "home"
    global_agents = home / ".lionagi" / "agents"
    global_agents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    (checkout / ".lionagi" / "agents").mkdir(parents=True)
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(spawn, "_GLOBAL_CODEX_HOMES", {}, raising=False)
    monkeypatch.setattr(spawn, "_plugin_agent_profiles", lambda: {})
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    return SimpleNamespace(
        global_agents=global_agents,
        checkout=checkout,
        checkout_agents=checkout / ".lionagi" / "agents",
        codex_home=str(codex_home),
    )


@pytest.mark.parametrize("layout", ["flat", "nested"])
def test_a_file_no_profile_can_load_does_not_stop_the_scan(dirs, layout):
    if layout == "flat":
        (dirs.global_agents / "._reviewer.md").write_bytes(APPLE_DOUBLE)
    else:
        nested = dirs.global_agents / "._reviewer"
        nested.mkdir()
        (nested / "._reviewer.md").write_bytes(APPLE_DOUBLE)
    (dirs.global_agents / "reviewer.md").write_text(_role(codex_home=dirs.codex_home))

    assert spawn.global_profile_codex_homes() == (dirs.codex_home,)


def test_the_profile_list_leaves_out_a_name_no_profile_can_load(dirs):
    (dirs.global_agents / "._junk.md").write_bytes(APPLE_DOUBLE)
    (dirs.global_agents / "good.md").write_text(_role(model="codex/gpt-5.5"))

    assert spawn.list_agents() == ["good"]
    assert list(spawn.build_agent_profile_catalog()) == ["good"]


def test_the_list_and_the_scan_enumerate_the_same_names(dirs, tmp_path):
    """Both read names through one enumeration: both layouts, a linked nested profile, and a
    flat file whose link cannot be read, which neither lists nor reads."""
    (dirs.global_agents / "flat.md").write_text(_role(codex_home=dirs.codex_home))
    target = tmp_path / "elsewhere" / "linked.md"
    target.parent.mkdir()
    target.write_text(_role(model="codex/gpt-5.5"))
    (dirs.global_agents / "linked").mkdir()
    (dirs.global_agents / "linked" / "linked.md").symlink_to(target)
    (dirs.global_agents / "gone.md").symlink_to(tmp_path / "unmounted" / "gone.md")
    (dirs.global_agents / "notes.txt").write_text("not a profile\n")

    assert spawn._profile_names(dirs.global_agents) == {"flat", "linked", "gone"}
    assert spawn.list_agents() == ["flat", "linked"]
    assert spawn.global_profile_codex_homes() == (dirs.codex_home,)


@pytest.mark.skipif(os.geteuid() == 0, reason="a superuser reads a directory whatever its mode")
def test_an_unreadable_global_directory_refuses_naming_it(dirs, request):
    (dirs.global_agents / "r.md").write_text(_role(codex_home=dirs.codex_home))
    dirs.global_agents.chmod(0)
    request.addfinalizer(lambda: dirs.global_agents.chmod(0o700))

    with pytest.raises(SubscriptionAccountError, match="cannot be listed") as caught:
        spawn.global_profile_codex_homes()
    assert str(dirs.global_agents) in str(caught.value)


def test_the_scan_warns_once_per_version_of_a_file(dirs, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", warnings.append)
    profile = dirs.global_agents / "r.md"
    profile.write_text(
        "---\ncontain_user_settings: true\ncontain_user_settings: false\n---\nRole.\n"
    )

    for _ in range(3):
        assert spawn.global_profile_codex_homes() == ()
    assert len(warnings) == 1 and "contain_user_settings is set 2 times" in warnings[0]

    profile.write_text(
        "---\ncontain_user_settings: true\ncontain_user_settings: false\n"
        f"codex_home: {dirs.codex_home}\n---\nRole.\n"
    )
    assert spawn.global_profile_codex_homes() == (dirs.codex_home,)
    assert len(warnings) == 2


def test_a_rewrite_keeping_size_inode_and_mtime_is_read_again(dirs, tmp_path):
    """A changed codex_home is denied even when the file's metadata do not show the change."""
    other_home = tmp_path / "codex-hom2"
    other_home.mkdir()
    assert len(str(other_home)) == len(dirs.codex_home)
    profile = dirs.global_agents / "r.md"
    profile.write_text(_role(codex_home=dirs.codex_home))
    assert spawn.global_profile_codex_homes() == (dirs.codex_home,)
    before = profile.stat()

    with profile.open("r+") as stream:
        stream.write(_role(codex_home=str(other_home)))
    os.utime(profile, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = profile.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )

    assert spawn.global_profile_codex_homes() == (str(other_home),)
    assert len(spawn._GLOBAL_CODEX_HOMES) == 1


def test_a_checkout_profile_hiding_an_ambiguous_global_name_is_refused(dirs):
    """With two other spellings of the name globally, which one the name reaches is not known,
    so whether the profile it hides names an account cannot be checked."""
    (dirs.global_agents / "a_b_c.md").write_text(_role(account="alpha"))
    (dirs.global_agents / "a-b-c.md").write_text(_role(model="codex/gpt-5.5"))
    local = dirs.checkout_agents / "a-b_c.md"
    local.write_text(_role(model="codex/gpt-5.5"))

    with pytest.raises(SubscriptionAccountError, match="ambiguous") as caught:
        spawn.load_agent_profile("a-b_c", cwd=dirs.checkout)
    assert str(local) in str(caught.value)


@pytest.mark.parametrize("key", ["account", "codex_home"])
@pytest.mark.parametrize(
    "shape",
    [
        "---\n{key}: {value}\nnotes: [unfinished\n---\nRole.\n",
        "text ahead ---\n{key}: {value}\n---\nRole.\n",
    ],
    ids=["unparsable", "hidden"],
)
def test_a_frontmatter_whose_account_cannot_be_read_is_refused(dirs, key, shape):
    """Read without the key, the role would run on this machine's own login."""
    value = "alpha" if key == "account" else dirs.codex_home
    (dirs.global_agents / "r.md").write_text(shape.format(key=key, value=value))

    with pytest.raises(ConfigurationError, match=f"{key} could not be read"):
        spawn.load_agent_profile("r", cwd=dirs.checkout)


@pytest.mark.parametrize("key", ["account_connectors", "contain_account_integrations"])
def test_a_longer_key_holding_the_word_does_not_refuse(dirs, monkeypatch, key):
    warnings: list[str] = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", warnings.append)
    (dirs.global_agents / "r.md").write_text(f"---\n{key}: true\nnotes: [unfinished\n---\nRole.\n")

    profile = spawn.load_agent_profile("r", cwd=dirs.checkout)
    assert profile.account is None and profile.codex_home is None
    assert any("does not read as YAML settings" in w for w in warnings)


def test_a_misplaced_block_naming_an_account_is_refused(dirs):
    (dirs.global_agents / "r.md").write_text("Role text first.\n\n---\naccount: alpha\n---\n")

    with pytest.raises(ConfigurationError, match="its account declaration would be ignored"):
        spawn.load_agent_profile("r", cwd=dirs.checkout)
