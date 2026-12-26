# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The child sandbox policy: defaults, additions, exemptions, refusals and Claude settings.

The policy is resolved from the global settings layer only. Every test points HOME at a
temporary directory, so nothing here reads or writes the real home.
"""

from __future__ import annotations

import dataclasses
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import lionhub.agent.child_sandbox as child_sandbox
from lionagi._errors import ConfigurationError
from lionagi._settings import user_settings_path
from lionhub.agent.child_sandbox import (
    CHILD_SANDBOX_OPT_OUT,
    CHILD_SANDBOX_SETTINGS_FIX,
    CLAUDE_CLI_FLOOR,
    DEFAULT_ALLOW_WRITE,
    DEFAULT_DENY_EDIT,
    DEFAULT_DENY_READ,
    PROJECT_CONFIG_NAMES,
    ChildSandboxPolicy,
    bind_resumed_profile,
    check_claude_cli_floor,
    check_sandbox_backend,
    claude_settings_argument,
    claude_settings_for,
    effective_policy,
    lionagi_home_config_paths,
    policy_from_dict,
    resolve_child_sandbox,
    run_state_paths,
    warn_project_child_sandbox,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the policy names POSIX paths")

# The real settings source, captured before the suite-wide fixture replaces it for each test.
_REAL_GLOBAL_SETTINGS = child_sandbox._global_settings

POLICY = ChildSandboxPolicy(True, ("~/.ssh", "/opt/keys"), ("~/.cache/uv",))

#: What a resolved policy denies reading when no layer adds anything: the built-in list,
#: lionagi's own credential file under ``LIONAGI_HOME`` (pointed at the test home below), then
#: the subscription accounts directory under it.
RESOLVED_DENY_READ = (
    *DEFAULT_DENY_READ,
    "~/.lionagi/.env",
    "~/.lionagi/logins",
    "~/.lionagi/studio",
)

#: What the file tools are denied when no layer adds anything: the configuration list, then the
#: read list.
DEFAULT_EDIT = tuple(
    dict.fromkeys(
        [
            *DEFAULT_DENY_EDIT,
            "~/.lionagi/codex-sandbox-probes",
            "~/.lionagi/claude-settings-probes",
            *RESOLVED_DENY_READ,
        ]
    )
)

DEFAULT_POLICY = ChildSandboxPolicy(True, RESOLVED_DENY_READ, DEFAULT_ALLOW_WRITE, DEFAULT_EDIT)

#: Profiles the tests exempt; each has a file in the test home's global agents directory.
GLOBAL_PROFILES = ("builder", "keeper")


def _fixed_edit_rules():
    """The Edit rules every enabled policy ends with: the run files, the lionagi home's loaded
    configuration, then project configuration."""
    return [
        *[
            rule
            for path in (*run_state_paths(), *lionagi_home_config_paths())
            for rule in (f"Edit(/{path})", f"Edit(/{path}/**)")
        ],
        *[
            rule
            for name in PROJECT_CONFIG_NAMES
            for rule in (f"Edit(//**/{name})", f"Edit(//**/{name}/**)")
        ],
    ]


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch, tmp_path):
    """A throwaway HOME, and no inherited uv cache setting."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("LIONAGI_LOGINS_DIR", raising=False)
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home / ".lionagi")
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    # The store path is fixed when lionhub.state.db is first imported, under whichever HOME
    # that was; the reconnect socket directory the deny list names sits beside it.
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", home / ".lionagi" / "state.db")
    agents = home / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    for name in GLOBAL_PROFILES:
        (agents / f"{name}.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
    return home


def _settings(**block):
    return {"child_sandbox": block}


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return str(path)


# --------------------------------------------------------------------------- defaults


def test_the_default_policy_is_on_with_the_generic_lists():
    policy = resolve_child_sandbox(None, {})
    assert policy == DEFAULT_POLICY


def test_the_default_lists_are_valid_policy_input():
    policy = resolve_child_sandbox(None, {})
    assert policy_from_dict(policy.to_dict()) == policy


#: Entries the policy must keep: the sign-ins of the CLIs lionagi launches, the common git,
#: cloud and package-registry credentials, and khive's default home named in the documentation.
_DOCUMENTED_DENY_READ = (
    "~/.ssh",
    "~/.gnupg",
    "~/.netrc",
    "~/.git-credentials",
    "~/.config/gh",
    "~/.aws",
    "~/.config/gcloud",
    "~/.azure",
    "~/.npmrc",
    "~/.pypirc",
    "~/.cargo/credentials.toml",
    "~/.secrets",
    "~/.codex",
    "~/.codex/auth.json",
    "~/.claude/.credentials.json",
    "~/.claude.json",
    "~/.gemini/oauth_creds.json",
    "~/.copilot",
    "~/.khive",
)


def test_every_built_in_deny_entry_names_a_path_under_the_home():
    for entry in DEFAULT_DENY_READ:
        assert entry.startswith("~/"), entry
        parts = entry[2:].split("/")
        assert all(parts) and ".." not in parts and "." not in parts, entry


def test_the_built_in_deny_list_has_no_duplicates():
    assert len(set(DEFAULT_DENY_READ)) == len(DEFAULT_DENY_READ)


def test_the_documented_deny_entries_are_built_in():
    assert set(_DOCUMENTED_DENY_READ) <= set(DEFAULT_DENY_READ)


def test_the_gh_config_is_denied_as_a_whole_directory():
    assert "~/.config/gh" in DEFAULT_DENY_READ
    assert not any(path.startswith("~/.config/gh/") for path in DEFAULT_DENY_READ)


def test_a_uv_cache_directory_from_the_environment_is_writable(monkeypatch):
    monkeypatch.setenv("UV_CACHE_DIR", "/var/cache/my-uv/")
    policy = resolve_child_sandbox(None, {})
    assert policy.allow_write == ("/var/cache/my-uv", *DEFAULT_ALLOW_WRITE)


def test_a_relative_uv_cache_directory_is_not_added(monkeypatch):
    monkeypatch.setenv("UV_CACHE_DIR", "cache/uv")
    assert resolve_child_sandbox(None, {}).allow_write == DEFAULT_ALLOW_WRITE


def test_the_public_names_are_a_tuple_of_existing_attributes():
    assert isinstance(child_sandbox.__all__, tuple)
    assert all(hasattr(child_sandbox, name) for name in child_sandbox.__all__)


# --------------------------------------------------------------------------- additions


def test_extra_paths_are_added_to_the_defaults():
    policy = resolve_child_sandbox(
        None,
        _settings(deny_read=["~/vault/", "/opt/keys"], allow_write=["~/.cache/ruff"]),
    )
    assert policy.deny_read == (*RESOLVED_DENY_READ, "~/vault", "/opt/keys")
    assert policy.allow_write == (*DEFAULT_ALLOW_WRITE, "~/.cache/ruff")


def test_a_path_already_listed_is_not_repeated():
    policy = resolve_child_sandbox(None, _settings(deny_read=["~/.ssh"], allow_write=["~/.npm"]))
    assert policy.deny_read == RESOLVED_DENY_READ
    assert policy.allow_write == DEFAULT_ALLOW_WRITE


def test_repeated_slashes_collapse_into_one_path_and_one_rule():
    policy = resolve_child_sandbox(None, _settings(deny_read=["//opt//keys/", "/opt/keys"]))
    assert policy.deny_read == (*RESOLVED_DENY_READ, "/opt/keys")
    rules = claude_settings_for(policy)["permissions"]["deny"]
    assert "Read(//opt/keys)" in rules
    assert not any(rule.startswith("Read(///") for rule in rules)


@pytest.mark.parametrize("path", ["~/.cache/uv/../../.ssh", "/opt/./keys", "~/.."])
def test_a_path_with_a_dot_or_dot_dot_segment_is_refused(path):
    with pytest.raises(ConfigurationError, match="must not contain"):
        resolve_child_sandbox(None, _settings(allow_write=[path]))


def test_the_sandbox_can_be_turned_off():
    assert resolve_child_sandbox(None, _settings(enabled=False)).enabled is False


# --------------------------------------------------------------------------- exemptions

_EXEMPT = ["~/.npmrc", "~/.cargo/credentials"]
_WITH_EXEMPTION = _settings(profiles={"builder": {"allow_read": _EXEMPT}})


def test_a_profile_exemption_removes_exactly_the_named_entries():
    policy = resolve_child_sandbox("builder", _WITH_EXEMPTION)
    assert policy.deny_read == tuple(p for p in RESOLVED_DENY_READ if p not in _EXEMPT)
    assert set(RESOLVED_DENY_READ) - set(policy.deny_read) == set(_EXEMPT)
    assert policy.allow_write == DEFAULT_ALLOW_WRITE
    assert policy.enabled is True


@pytest.mark.parametrize("profile", ["reviewer", None])
def test_an_exemption_does_not_apply_to_other_profiles_or_bare_launches(profile):
    assert resolve_child_sandbox(profile, _WITH_EXEMPTION).deny_read == RESOLVED_DENY_READ


def test_a_project_profile_of_the_same_name_does_not_inherit_the_exemption(
    tmp_path, monkeypatch, caplog
):
    # The exemption was written for the profile in the global agents directory. A project
    # directory is searched first, so its file of the same name is the profile -a loads, and
    # it gets the full list.
    project = tmp_path / "repo"
    (project / ".lionagi" / "agents").mkdir(parents=True)
    (project / ".lionagi" / "agents" / "builder.md").write_text("---\nname: builder\n---\n")
    monkeypatch.chdir(project)
    with caplog.at_level("WARNING", logger="lionhub.agent.child_sandbox"):
        policy = resolve_child_sandbox("builder", _WITH_EXEMPTION)
    assert policy.deny_read == RESOLVED_DENY_READ
    assert "does not resolve to a file in ~/.lionagi/agents" in caplog.text


def test_an_exemption_for_a_profile_with_no_global_file_is_not_applied():
    settings = _settings(profiles={"nobody": {"allow_read": _EXEMPT}})
    assert resolve_child_sandbox("nobody", settings).deny_read == RESOLVED_DENY_READ


def test_lionagis_own_credential_file_is_denied_where_lionagi_home_points(tmp_path, monkeypatch):
    assert "~/.lionagi/.env" in resolve_child_sandbox(None, {}).deny_read
    elsewhere = tmp_path / "relocated"
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", elsewhere)
    policy = resolve_child_sandbox(None, {})
    assert str(elsewhere / ".env") in policy.deny_read
    rules = claude_settings_for(policy)["permissions"]["deny"]
    assert f"Read(/{elsewhere}/.env)" in rules


# User-scope MCP server definitions and the user settings' ``env`` block can carry tokens.
_CLAUDE_USER_FILES = ("~/.claude.json", "~/.claude/settings.json", "~/.claude/settings.local.json")


@pytest.mark.parametrize("path", _CLAUDE_USER_FILES)
def test_claude_codes_user_files_are_denied_to_the_file_tools(path):
    settings = claude_settings_for(resolve_child_sandbox(None, {}))
    rules = settings["permissions"]["deny"]
    assert f"Read({path})" in rules
    assert path in settings["sandbox"]["filesystem"]["denyRead"]
    assert f"Edit({path})" in rules


# The user settings file, Studio's hook library and operator hooks, the operator's MCP
# configuration and house rules,
# the MCP server registry and its synced copy, and the playbooks and skills directories: later
# runs load them and run what they name.
_HOME_CONFIG_FILES = (
    "settings.yaml",
    "operator_hooks.json",
    "operator_hooks.settings.json",
    "operator_mcp.json",
    "operator_house_rules.md",
    "mcp_servers.json",
    ".mcp.json",
)
_HOME_CONFIG_DIRS = ("hooks", "playbooks", "skills")


def test_configuration_later_runs_load_from_the_lionagi_home_is_denied_to_the_file_tools(
    isolated_home,
):
    home = isolated_home / ".lionagi"
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    for name in _HOME_CONFIG_FILES:
        assert f"Edit(/{home}/{name})" in rules
    for name in _HOME_CONFIG_DIRS:
        assert f"Edit(/{home}/{name}/**)" in rules
    # The child may still read them; only writing is refused.
    for name in (*_HOME_CONFIG_FILES, *_HOME_CONFIG_DIRS):
        assert f"Read(/{home}/{name})" not in rules


def test_the_lionagi_home_configuration_denial_follows_lionagi_home(tmp_path, monkeypatch):
    elsewhere = tmp_path / "relocated"
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", elsewhere)
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    assert f"Edit(/{elsewhere}/operator_hooks.json)" in rules
    assert f"Edit(/{elsewhere}/hooks/**)" in rules


def test_the_settings_file_is_denied_where_the_environment_names_lionagi_home(
    tmp_path, monkeypatch
):
    # The home in lionagi._paths is fixed at import; the settings file is read, and a child
    # inherits LIONAGI_HOME, from the environment as it stands, so that file is denied too.
    later = tmp_path / "later"
    monkeypatch.setenv("LIONAGI_HOME", str(later))
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    assert f"Edit(/{later}/settings.yaml)" in rules


def test_a_linked_lionagi_home_configuration_entry_is_also_denied_at_its_target(
    tmp_path, monkeypatch
):
    home = tmp_path / "lionagi-home"
    home.mkdir()
    source = tmp_path / "maintained" / "house_rules.md"
    source.parent.mkdir()
    source.write_text("rules\n", encoding="utf-8")
    (home / "operator_house_rules.md").symlink_to(source)
    skills = tmp_path / "shared-skills"
    skills.mkdir()
    (home / "skills").symlink_to(skills, target_is_directory=True)
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    assert f"Edit(/{home}/operator_house_rules.md)" in rules
    assert f"Edit(/{source.resolve()})" in rules
    assert f"Edit(/{home}/skills/**)" in rules
    assert f"Edit(/{skills.resolve()}/**)" in rules


def test_the_home_configuration_lists_here_match_the_modules():
    assert set(_HOME_CONFIG_FILES) == set(child_sandbox._HOME_CONFIG_FILES)
    assert set(_HOME_CONFIG_DIRS) == set(child_sandbox._HOME_CONFIG_DIRS)


def test_links_inside_the_lionagi_home_configuration_directories_are_denied_at_their_targets(
    tmp_path, monkeypatch
):
    home = tmp_path / "lionagi-home"
    source = tmp_path / "maintained"
    (source / "skill-a").mkdir(parents=True)
    (source / "hook.sh").write_text("true\n", encoding="utf-8")
    shared = tmp_path / "shared-skills"
    shared.mkdir()
    # A linked skills directory whose entries are themselves links, as an installed tree is.
    (shared / "skill-a").symlink_to(source / "skill-a", target_is_directory=True)
    (shared / "loop").symlink_to(shared, target_is_directory=True)
    (home / "hooks").mkdir(parents=True)
    (home / "hooks" / "pre.sh").symlink_to(source / "hook.sh")
    (home / "hooks" / "gone.sh").symlink_to(tmp_path / "missing" / "gone.sh")
    (home / "skills").symlink_to(shared, target_is_directory=True)
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    assert f"Edit(/{(source / 'hook.sh').resolve()})" in rules
    assert f"Edit(/{(source / 'skill-a').resolve()}/**)" in rules
    # A link whose target is missing still names it, so the child cannot create it.
    assert f"Edit(/{tmp_path.resolve() / 'missing' / 'gone.sh'})" in rules


def _links_by_os_walk(root):
    """Each link under ``root`` as ``os.walk`` finds them, linked directories followed and each
    real directory read once."""
    links, seen = [], set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        real = os.path.realpath(dirpath)
        if real in seen:
            dirnames[:] = []
            continue
        seen.add(real)
        links += [
            os.path.join(dirpath, name)
            for name in (*dirnames, *filenames)
            if os.path.islink(os.path.join(dirpath, name))
        ]
    return links


def test_the_links_in_a_configuration_directory_are_found_as_os_walk_finds_them(tmp_path):
    root = tmp_path / "skills"
    outside = tmp_path / "outside"
    for base in (root, outside):
        for sub in ("a", "b/c", "d"):
            (base / sub).mkdir(parents=True)
            (base / sub / "file.md").write_text("x", encoding="utf-8")
    (root / "a" / "to-file.md").symlink_to("file.md")
    # A directory holding both a directory link and a file link: the directory link comes first.
    (root / "a" / "to-dir").symlink_to(Path("..") / "d", target_is_directory=True)
    (root / "b" / "c" / "gone").symlink_to(tmp_path / "missing")
    (root / "b" / "up").symlink_to("..", target_is_directory=True)
    (root / "outside").symlink_to(outside, target_is_directory=True)
    (outside / "d" / "back").symlink_to(root / "a", target_is_directory=True)
    (outside / "b" / "c" / "to-file.md").symlink_to("file.md")
    found = child_sandbox._links_under(str(root))
    assert found == _links_by_os_walk(str(root))
    # The control: every link is found once, under whichever name its directory was first
    # reached by, in linked and unlinked directories alike.
    assert sorted(os.path.basename(path) for path in found) == sorted(
        ["to-file.md", "to-dir", "gone", "up", "outside", "back", "to-file.md"]
    )


def _home_config_read_twice():
    """The configuration ``lionagi_home_config_paths`` names and the directory links on the way
    to it, read as two separate passes over the lionagi home, each with ``os.walk``."""
    from lionagi._paths import checked_lionagi_home

    home = str(checked_lionagi_home("the configuration later runs load"))
    paths: list[str] = []
    links: list[str] = []
    for name in (*child_sandbox._HOME_CONFIG_FILES, *child_sandbox._HOME_CONFIG_DIRS):
        written = f"{home}/{name}"
        paths += child_sandbox._written_and_resolved(written)
        if name in child_sandbox._HOME_CONFIG_DIRS and os.path.isdir(written):
            for entry in _links_by_os_walk(written):
                paths += child_sandbox._link_hops(entry)
    settings = str(user_settings_path(check=False))
    paths += child_sandbox._written_and_resolved(settings)
    for name in (*child_sandbox._HOME_CONFIG_FILES, *child_sandbox._HOME_CONFIG_DIRS):
        written = f"{home}/{name}"
        links += child_sandbox._link_chain(written)[1]
        if name in child_sandbox._HOME_CONFIG_DIRS and os.path.isdir(written):
            for entry in _links_by_os_walk(written):
                links += child_sandbox._link_chain(entry)[1]
    links += child_sandbox._link_chain(settings)[1]
    return tuple(dict.fromkeys(paths)), tuple(dict.fromkeys(links))


def test_one_pass_over_the_lionagi_home_names_what_two_passes_named(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    home = _linked_hook_chain(tmp_path, repo)
    # A chain of file links: home/operator_mcp.json -> repo/mcp.json -> shared/hooks/pre.sh.
    (repo / "mcp.json").symlink_to(Path("shared") / "hooks" / "pre.sh")
    (home / "operator_mcp.json").symlink_to(repo / "mcp.json")
    # A link whose target is missing.
    (home / "hooks" / "gone.sh").symlink_to(tmp_path / "missing" / "gone.sh")
    # A linked skills tree holding links of its own: to a file, to a directory, back to itself.
    shared = tmp_path / "shared-skills"
    (shared / "skill-a" / "docs").mkdir(parents=True)
    (shared / "skill-a" / "docs" / "guide.md").write_text("x", encoding="utf-8")
    (shared / "skill-a" / "guide.md").symlink_to(Path("docs") / "guide.md")
    (shared / "skill-b").symlink_to(repo / "hooks", target_is_directory=True)
    (shared / "loop").symlink_to(shared, target_is_directory=True)
    (home / "skills").symlink_to(shared, target_is_directory=True)
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    paths, links = child_sandbox._lionagi_home_config()
    assert (paths, links) == _home_config_read_twice()
    assert lionagi_home_config_paths() == paths
    # The controls: the fixture reaches each kind of entry the two lists hold.
    real = repo.resolve()
    assert str(tmp_path.resolve() / "missing" / "gone.sh") in paths
    assert str(real / "mcp.json") in paths
    assert str(shared.resolve() / "skill-a" / "docs" / "guide.md") in paths
    assert str(real / "hooks") in links


def test_one_settings_build_walks_each_lionagi_home_configuration_directory_once(
    tmp_path, monkeypatch
):
    home = tmp_path / "lionagi-home"
    for name in ("hooks", "playbooks", "skills"):
        (home / name / "sub").mkdir(parents=True)
        (home / name / "sub" / "entry.md").write_text("x", encoding="utf-8")
        (home / name / "link.md").symlink_to(home / name / "sub" / "entry.md")
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    walked = []
    links_under = child_sandbox._links_under

    def counted(root):
        walked.append(root)
        return links_under(root)

    monkeypatch.setattr(child_sandbox, "_links_under", counted)
    rules = claude_settings_for(resolve_child_sandbox(None, {}), tmp_path / "work")
    assert sorted(walked) == sorted(str(home / name) for name in ("hooks", "playbooks", "skills"))
    for name in ("hooks", "playbooks", "skills"):
        target = (home / name / "sub" / "entry.md").resolve()
        assert f"Edit(/{target})" in rules["permissions"]["deny"]


def test_the_way_to_a_directory_is_read_once_for_all_the_links_it_holds(tmp_path, monkeypatch):
    for name in ("real", "other"):
        (tmp_path / name).mkdir()
    (tmp_path / "via").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / "via-other").symlink_to(tmp_path / "other", target_is_directory=True)
    (tmp_path / "other" / "target.md").write_text("x", encoding="utf-8")
    (tmp_path / "real" / "two.md").write_text("x", encoding="utf-8")
    # via/one.md is itself a link, through another directory link: its chain meets both.
    (tmp_path / "real" / "one.md").symlink_to(tmp_path / "via-other" / "target.md")
    paths = [str(tmp_path / "via" / f"{name}.md") for name in ("one", "two")]
    alone = [child_sandbox._link_chain(path) for path in paths]
    reads = []
    directory_links_on = child_sandbox._directory_links_on

    def counted(directory):
        reads.append(directory)
        return directory_links_on(directory)

    monkeypatch.setattr(child_sandbox, "_directory_links_on", counted)
    known: dict[str, list[str]] = {}
    shared = [child_sandbox._link_chain(path, known) for path in paths]
    # Each directory is read once, and what one chain adds is not handed to the next.
    assert reads == [str(tmp_path / "via"), str(tmp_path / "via-other")]
    assert shared == alone
    assert alone[0][1] == [str(tmp_path / "via"), str(tmp_path / "via-other")]
    assert alone[1][1] == [str(tmp_path / "via")]


def test_every_link_in_a_lionagi_home_configuration_chain_is_denied(tmp_path, monkeypatch):
    home = tmp_path / "lionagi-home"
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "hooks").mkdir()
    (repo / "src" / "pre.sh").write_text("true\n", encoding="utf-8")
    # home/hooks/pre.sh -> repo/hooks/pre.sh -> ../src/pre.sh
    (repo / "hooks" / "pre.sh").symlink_to(Path("..") / "src" / "pre.sh")
    (home / "hooks").mkdir(parents=True)
    (home / "hooks" / "pre.sh").symlink_to(repo / "hooks" / "pre.sh")
    (home / "operator_mcp.json").symlink_to(repo / "hooks" / "pre.sh")
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    real = repo.resolve()
    for path in (real / "hooks" / "pre.sh", real / "src" / "pre.sh"):
        assert f"Edit(/{path})" in rules


def _linked_hook_chain(tmp_path, repo):
    """home/hooks/pre.sh -> repo/hooks/pre.sh, where repo/hooks -> repo/shared/hooks."""
    home = tmp_path / "lionagi-home"
    (repo / "shared" / "hooks").mkdir(parents=True)
    (repo / "shared" / "hooks" / "pre.sh").write_text("true\n", encoding="utf-8")
    (repo / "hooks").symlink_to(repo / "shared" / "hooks", target_is_directory=True)
    (home / "hooks").mkdir(parents=True)
    (home / "hooks" / "pre.sh").symlink_to(repo / "hooks" / "pre.sh")
    return home


def test_a_directory_link_the_child_may_write_in_a_configuration_chain_is_denied_by_its_entry(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "work"
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", _linked_hook_chain(tmp_path, workspace))
    rules = claude_settings_for(resolve_child_sandbox(None, {}), workspace)["permissions"]["deny"]
    real = workspace.resolve()
    assert f"Edit(/{real / 'hooks'})" in rules
    # The entry alone: the subtree form would add nothing and the rest stays writable.
    assert f"Edit(/{real / 'hooks'}/**)" not in rules
    assert f"Edit(/{real / 'shared' / 'hooks' / 'pre.sh'})" in rules
    assert f"Edit(/{real})" not in rules


def test_a_directory_link_in_a_writable_root_is_denied_by_its_entry(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", _linked_hook_chain(tmp_path, cache))
    policy = ChildSandboxPolicy(True, (), (str(cache),))
    rules = claude_settings_for(policy, tmp_path / "work")["permissions"]["deny"]
    assert f"Edit(/{cache.resolve() / 'hooks'})" in rules


def test_a_directory_link_the_child_may_not_write_is_not_denied(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", _linked_hook_chain(tmp_path, repo))
    rules = claude_settings_for(resolve_child_sandbox(None, {}), tmp_path / "work")["permissions"][
        "deny"
    ]
    real = repo.resolve()
    assert f"Edit(/{real / 'shared' / 'hooks' / 'pre.sh'})" in rules
    # Outside every writable root the sandbox already refuses to replace the link, and denying
    # it would make its target read-only for nothing.
    for spelling in {repo, real}:
        for path in (spelling / "hooks", spelling / "hooks" / "pre.sh"):
            assert f"Edit(/{path})" not in rules
            assert f"Edit(/{path}/**)" not in rules


def _hook_through_a_link_in(workspace, link_target, tmp_path, monkeypatch):
    """home/hooks/pre.sh -> workspace/up/maintained/pre.sh, where workspace/up -> link_target."""
    workspace.mkdir(parents=True, exist_ok=True)
    (link_target / "maintained").mkdir(parents=True)
    (link_target / "maintained" / "pre.sh").write_text("true\n", encoding="utf-8")
    (workspace / "up").symlink_to(link_target, target_is_directory=True)
    home = tmp_path / "lionagi-home"
    (home / "hooks").mkdir(parents=True)
    (home / "hooks" / "pre.sh").symlink_to(workspace / "up" / "maintained" / "pre.sh")
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    return workspace.resolve() / "up", link_target.resolve()


def test_a_directory_link_leading_to_a_directory_holding_the_workspace_refuses_the_launch(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "account"))
    project = tmp_path / "project"
    workspace = project / "work"
    # work/up -> project, which holds the working directory but not the home: denying the link
    # would make the working directory read-only, and leaving it lets the child replace it.
    link, target = _hook_through_a_link_in(workspace, project, tmp_path, monkeypatch)
    with pytest.raises(ConfigurationError) as refused:
        claude_settings_for(ChildSandboxPolicy(True, (), ()), workspace)
    message = str(refused.value)
    assert str(link) in message
    assert str(target) in message
    assert "Move the link out of the working directory" in message
    assert CHILD_SANDBOX_OPT_OUT in message


def test_a_directory_link_leading_to_the_home_directory_refuses_the_launch(tmp_path, monkeypatch):
    fake_home = tmp_path / "account"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    link, target = _hook_through_a_link_in(tmp_path / "work", fake_home, tmp_path, monkeypatch)
    # No writable roots, whose defaults sit under the home: the home alone decides.
    with pytest.raises(ConfigurationError, match="the child is not started") as refused:
        claude_settings_for(ChildSandboxPolicy(True, (), ()), tmp_path / "work")
    assert str(link) in str(refused.value)
    assert str(target) in str(refused.value)


def test_a_directory_link_that_cannot_be_denied_does_not_refuse_an_unsandboxed_run(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "work"
    _hook_through_a_link_in(workspace, tmp_path, tmp_path, monkeypatch)
    assert claude_settings_for(ChildSandboxPolicy(False, (), ()), workspace) == {}


def test_an_extends_entry_with_dot_dot_after_a_link_names_the_links_on_the_path_read(tmp_path):
    real = tmp_path / "real" / "a"
    (real / "b").mkdir(parents=True)
    (real / "final.yaml").write_text("deny_read: []\n", encoding="utf-8")
    # real/a/policy.yaml -> middle.yaml -> final.yaml
    (real / "middle.yaml").symlink_to("final.yaml")
    (real / "policy.yaml").symlink_to("middle.yaml")
    linked = tmp_path / "linked"
    linked.symlink_to(real / "b", target_is_directory=True)
    # Read, '..' is taken where the link leads: real/a/policy.yaml. Spelled out, it would
    # remove the link and name tmp_path/policy.yaml, which does not exist.
    entry = f"{linked}/../policy.yaml"
    rules = claude_settings_for(resolve_child_sandbox(None, _settings(extends=[entry])))[
        "permissions"
    ]["deny"]
    for name in ("policy.yaml", "middle.yaml", "final.yaml"):
        assert f"Edit(/{real.resolve() / name})" in rules


def test_a_link_loop_in_the_lionagi_home_configuration_ends(tmp_path, monkeypatch):
    home = tmp_path / "lionagi-home"
    home.mkdir()
    (home / "operator_mcp.json").symlink_to(home / "loop-b")
    (home / "loop-b").symlink_to(home / "operator_mcp.json")
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    assert f"Edit(/{home.resolve() / 'loop-b'})" in rules


def test_a_dangling_lionagi_home_configuration_link_is_denied_at_its_missing_target(
    tmp_path, monkeypatch
):
    home = tmp_path / "lionagi-home"
    home.mkdir()
    missing = tmp_path / "not-yet" / "house_rules.md"
    (home / "operator_house_rules.md").symlink_to(missing)
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    assert f"Edit(/{home}/operator_house_rules.md)" in rules
    assert f"Edit(/{tmp_path.resolve() / 'not-yet' / 'house_rules.md'})" in rules


@pytest.mark.parametrize("path", _CLAUDE_USER_FILES)
def test_a_read_exemption_for_a_claude_user_file_lifts_only_the_read_denial(path):
    settings = _settings(profiles={"builder": {"allow_read": [path]}})
    policy = resolve_child_sandbox("builder", settings)
    assert path not in policy.deny_read
    rules = claude_settings_for(policy)["permissions"]["deny"]
    assert f"Read({path})" not in rules
    assert f"Edit({path})" in rules


def test_an_exemption_may_name_a_path_added_to_the_list():
    settings = _settings(deny_read=["~/vault"], profiles={"builder": {"allow_read": ["~/vault"]}})
    assert "~/vault" in resolve_child_sandbox(None, settings).deny_read
    assert "~/vault" not in resolve_child_sandbox("builder", settings).deny_read


@pytest.mark.parametrize("profile", ["builder", "reviewer", None])
def test_an_exemption_naming_a_path_not_on_the_list_is_refused(profile):
    settings = _settings(profiles={"builder": {"allow_read": ["~/.nothing"]}})
    with pytest.raises(ConfigurationError, match="not on the deny list"):
        resolve_child_sandbox(profile, settings)


def test_the_default_codex_home_is_denied_whole_and_its_sign_in_stays_listed():
    """A Codex home's config.toml can hold provider keys and MCP server env values."""
    deny = resolve_child_sandbox(None, {}).deny_read
    assert {"~/.codex", "~/.codex/auth.json"} <= set(deny)


@pytest.mark.parametrize("profile", ["builder", "reviewer", None])
def test_an_exemption_for_a_file_inside_a_denied_directory_is_refused_naming_it(profile):
    """Lifting the file alone would leave it denied by the directory while reading as granted."""
    settings = _settings(profiles={"builder": {"allow_read": ["~/.codex/auth.json"]}})
    with pytest.raises(ConfigurationError, match=r"lies under '~/\.codex', still denied"):
        resolve_child_sandbox(profile, settings)


def test_exempting_the_directory_with_the_file_lifts_both():
    settings = _settings(profiles={"builder": {"allow_read": ["~/.codex", "~/.codex/auth.json"]}})
    deny = resolve_child_sandbox("builder", settings).deny_read
    assert "~/.codex" not in deny
    assert "~/.codex/auth.json" not in deny
    assert "~/.codex" in resolve_child_sandbox(None, settings).deny_read


def test_the_directory_rule_holds_for_paths_added_to_the_list():
    settings = _settings(
        deny_read=["~/vault", "~/vault/key"], profiles={"builder": {"allow_read": ["~/vault/key"]}}
    )
    with pytest.raises(ConfigurationError, match=r"lies under '~/vault'"):
        resolve_child_sandbox("builder", settings)


def test_a_sibling_whose_name_extends_a_denied_directory_is_not_inside_it():
    settings = _settings(
        deny_read=["~/vault", "~/vault-old"], profiles={"builder": {"allow_read": ["~/vault-old"]}}
    )
    assert "~/vault-old" not in resolve_child_sandbox("builder", settings).deny_read


# --------------------------------------------------------------------------- linked entries


def _linked(home, name, target):
    """``~/<name>`` made a link to the directory ``target``; returns the resolved target."""
    target.mkdir(parents=True, exist_ok=True)
    (home / name).symlink_to(target)
    return str(target.resolve())


def test_a_linked_built_in_entry_is_denied_at_its_target(isolated_home, tmp_path):
    target = _linked(isolated_home, ".ssh", tmp_path / "synced" / "ssh")
    policy = resolve_child_sandbox(None, {})
    assert {"~/.ssh", target} <= set(policy.deny_read)
    assert target in policy.deny_edit


def test_a_linked_configured_entry_is_denied_at_its_target(isolated_home, tmp_path):
    target = _linked(isolated_home, "vault", tmp_path / "elsewhere")
    policy = resolve_child_sandbox(None, _settings(deny_read=["~/vault"]))
    assert {"~/vault", target} <= set(policy.deny_read)


def test_an_entry_that_is_no_link_is_named_once(isolated_home):
    (isolated_home / ".ssh").mkdir()
    deny = resolve_child_sandbox(None, {}).deny_read
    assert deny.count("~/.ssh") == 1
    assert str(isolated_home / ".ssh") not in deny


def test_an_exemption_lifts_a_linked_entry_at_its_target_too(isolated_home, tmp_path):
    target = _linked(isolated_home, "vault", tmp_path / "elsewhere")
    settings = _settings(deny_read=["~/vault"], profiles={"builder": {"allow_read": ["~/vault"]}})
    deny = resolve_child_sandbox("builder", settings).deny_read
    assert "~/vault" not in deny
    assert target not in deny


def test_an_exemption_spelled_through_a_link_target_finds_its_entry(isolated_home, tmp_path):
    target = _linked(isolated_home, "vault", tmp_path / "elsewhere")
    settings = _settings(deny_read=["~/vault"], profiles={"builder": {"allow_read": [target]}})
    deny = resolve_child_sandbox("builder", settings).deny_read
    assert "~/vault" not in deny
    assert target not in deny
    assert "~/vault" in resolve_child_sandbox(None, settings).deny_read


def test_an_exemption_spelled_as_an_absolute_path_finds_its_home_entry(isolated_home):
    settings = _settings(profiles={"builder": {"allow_read": [str(isolated_home / ".ssh")]}})
    assert "~/.ssh" not in resolve_child_sandbox("builder", settings).deny_read


def test_an_exemption_spelled_in_another_case_finds_its_entry_on_a_case_blind_volume(
    isolated_home,
):
    (isolated_home / "vault").mkdir()
    if not (isolated_home / "VAULT").exists():
        pytest.skip("the volume tells names apart by case")
    settings = _settings(deny_read=["~/vault"], profiles={"builder": {"allow_read": ["~/VAULT"]}})
    assert "~/vault" not in resolve_child_sandbox("builder", settings).deny_read


def test_an_exemption_lifts_every_entry_naming_its_location(isolated_home, tmp_path):
    """Leaving one spelling denied would keep the location denied while reading as granted."""
    target = _linked(isolated_home, "first", tmp_path / "shared")
    (isolated_home / "second").symlink_to(tmp_path / "shared")
    settings = _settings(
        deny_read=["~/first", "~/second", "~/vault"],
        profiles={"builder": {"allow_read": ["~/first"]}},
    )
    deny = resolve_child_sandbox("builder", settings).deny_read
    assert not {"~/first", "~/second", target} & set(deny)
    assert "~/vault" in deny


def test_an_exemption_inside_a_linked_directory_entry_is_refused_naming_it(isolated_home, tmp_path):
    target = _linked(isolated_home, "vault", tmp_path / "elsewhere")
    key = f"{target}/key"
    settings = _settings(deny_read=["~/vault", key], profiles={"builder": {"allow_read": [key]}})
    with pytest.raises(ConfigurationError, match=r"lies under '~/vault', still denied"):
        resolve_child_sandbox("builder", settings)


def test_a_refused_exemption_names_every_entry_that_covers_it():
    settings = _settings(
        deny_read=["~/vault", "~/vault/inner", "~/vault/inner/key"],
        profiles={"builder": {"allow_read": ["~/vault/inner/key"]}},
    )
    with pytest.raises(
        ConfigurationError,
        match=r"lies under '~/vault', '~/vault/inner', still denied.*to lift them all",
    ):
        resolve_child_sandbox("builder", settings)


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"child_sandbox": "on"}, "must be a mapping"),
        ({"child_sandbox": ["~/x"]}, "must be a mapping"),
        (_settings(enabled="false"), "enabled must be true or false"),
        (_settings(enabled=None), "enabled must be true or false"),
        (_settings(deny_read="~/x"), "must be a list of non-empty strings"),
        (_settings(deny_read=[""]), "must be a list of non-empty strings"),
        (_settings(deny_read=["~/x", 3]), "must be a list of non-empty strings"),
        (_settings(deny_read=None), "must be a list of non-empty strings"),
        (_settings(allow_write="~/x"), "must be a list of non-empty strings"),
        (_settings(deny_read=["secrets"]), "absolute path or start with"),
        (_settings(allow_write=["./cache"]), "absolute path or start with"),
        (_settings(surprise=1), "unknown keys"),
        (_settings(profiles=["p"]), "must be a mapping"),
        (_settings(profiles={"p": "x"}), "must be a mapping"),
        (
            _settings(profiles={"p": {"allow_read": "~/.ssh"}}),
            "must be a list of non-empty strings",
        ),
        (_settings(profiles={"p": {"allow_read": ["~/.ssh"], "extra": 1}}), "unknown keys"),
        (_settings(profiles={1: {"allow_read": []}}), "non-string name"),
        (_settings(extends="policy.yaml"), "extends must be a list of non-empty strings"),
        (_settings(extends=["policy.yaml"]), "absolute path or start with"),
    ],
)
def test_a_malformed_value_refuses(settings, message):
    with pytest.raises(ConfigurationError, match=message):
        resolve_child_sandbox(None, settings)


# --------------------------------------------------------------------------- extends files


def test_extends_files_are_merged_in_order(tmp_path):
    first = _write(tmp_path / "a.yaml", 'deny_read: ["~/a-secret"]\nallow_write: ["~/a-cache"]\n')
    second = _write(
        tmp_path / "b.yaml",
        'deny_read: ["/b/secret"]\nprofiles:\n  builder:\n    allow_read: ["~/a-secret"]\n',
    )
    settings = _settings(deny_read=["~/own"], extends=[first, second])
    bare = resolve_child_sandbox(None, settings)
    assert bare.deny_read == (*RESOLVED_DENY_READ, "~/own", "~/a-secret", "/b/secret")
    assert bare.allow_write == (*DEFAULT_ALLOW_WRITE, "~/a-cache")
    builder = resolve_child_sandbox("builder", settings)
    assert builder.deny_read == (*RESOLVED_DENY_READ, "~/own", "/b/secret")


def test_an_extends_entry_may_start_with_the_home_marker(isolated_home):
    _write(isolated_home / "policy.yaml", 'deny_read: ["~/vault"]\n')
    policy = resolve_child_sandbox(None, _settings(extends=["~/policy.yaml"]))
    assert policy.deny_read == (*RESOLVED_DENY_READ, "~/vault")


def test_an_empty_extends_file_adds_only_itself_to_the_edit_denial(tmp_path):
    empty = _write(tmp_path / "empty.yaml", "")
    policy = resolve_child_sandbox(None, _settings(extends=[empty]))
    base = resolve_child_sandbox(None, {})
    assert (policy.deny_read, policy.allow_write) == (base.deny_read, base.allow_write)
    assert set(policy.deny_edit) - set(base.deny_edit) == {empty, str(Path(empty).resolve())}


def test_a_missing_extends_file_refuses(tmp_path):
    with pytest.raises(ConfigurationError, match="cannot read extends file"):
        resolve_child_sandbox(None, _settings(extends=[str(tmp_path / "absent.yaml")]))


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX permissions and a non-root user",
)
def test_an_unreadable_extends_file_refuses(tmp_path):
    locked = tmp_path / "locked.yaml"
    locked.write_text("deny_read: [~/x]\n", encoding="utf-8")
    locked.chmod(0)
    try:
        with pytest.raises(ConfigurationError, match="cannot read extends file") as caught:
            resolve_child_sandbox(None, _settings(extends=[str(locked)]))
    finally:
        locked.chmod(0o600)
    assert str(caught.value).endswith(CHILD_SANDBOX_SETTINGS_FIX)
    assert "child_sandbox: {enabled: false}" not in str(caught.value)


def test_a_malformed_extends_file_refuses(tmp_path):
    broken = _write(tmp_path / "broken.yaml", "deny_read: [unclosed\n")
    with pytest.raises(ConfigurationError, match="cannot read extends file"):
        resolve_child_sandbox(None, _settings(extends=[broken]))


def test_an_extends_file_that_is_not_text_refuses(tmp_path):
    binary = tmp_path / "binary.yaml"
    binary.write_bytes(b"\xff\xff\xff")
    with pytest.raises(ConfigurationError, match="cannot read extends file"):
        resolve_child_sandbox(None, _settings(extends=[str(binary)]))


def test_an_extends_file_that_is_not_a_mapping_refuses(tmp_path):
    listing = _write(tmp_path / "list.yaml", "- a\n- b\n")
    with pytest.raises(ConfigurationError, match="must be a mapping"):
        resolve_child_sandbox(None, _settings(extends=[listing]))


def test_an_extends_file_cannot_turn_the_sandbox_off(tmp_path):
    off = _write(tmp_path / "off.yaml", "enabled: false\n")
    with pytest.raises(ConfigurationError, match="unknown keys"):
        resolve_child_sandbox(None, _settings(extends=[off]))


# --------------------------------------------------------------------------- settings layers


def test_without_a_settings_file_the_default_policy_is_on(monkeypatch):
    monkeypatch.setattr(child_sandbox, "_global_settings", _REAL_GLOBAL_SETTINGS)
    assert resolve_child_sandbox(None) == DEFAULT_POLICY


def test_an_unknown_setting_names_its_file_field_and_reading_release(isolated_home, monkeypatch):
    from lionagi.version import __version__

    monkeypatch.setattr(child_sandbox, "_global_settings", _REAL_GLOBAL_SETTINGS)
    first = isolated_home / ".lionagi"
    second = isolated_home / "other-release"
    second.mkdir()
    _write(first / "settings.yaml", 'child_sandbox:\n  deny_read: ["~/first"]\n')
    _write(second / "settings.yaml", 'child_sandbox:\n  deny_read: ["~/second"]\n')
    assert "~/first" in resolve_child_sandbox(None).deny_read

    monkeypatch.setenv("LIONAGI_HOME", str(second))
    policy = resolve_child_sandbox(None)
    assert "~/second" in policy.deny_read
    assert "~/first" not in policy.deny_read
    _write(second / "settings.yaml", "child_sandbox:\n  future_field: synthetic-value\n")
    with pytest.raises(ConfigurationError) as refused:
        resolve_child_sandbox(None)
    message = str(refused.value)
    assert str(second / "settings.yaml") in message
    assert "child_sandbox.future_field" in message
    assert f"lionagi {__version__}" in message
    assert "synthetic-value" not in message

    monkeypatch.setenv("LIONAGI_HOME", str(first))
    assert "~/first" in resolve_child_sandbox(None).deny_read


def test_the_policy_is_read_from_the_global_settings_file(isolated_home, monkeypatch):
    monkeypatch.setattr(child_sandbox, "_global_settings", _REAL_GLOBAL_SETTINGS)
    directory = isolated_home / ".lionagi"
    directory.mkdir(exist_ok=True)
    _write(
        directory / "settings.yaml",
        "child_sandbox:\n"
        '  deny_read: ["~/vault"]\n'
        "  profiles:\n"
        "    builder:\n"
        '      allow_read: ["~/.npmrc"]\n',
    )
    assert resolve_child_sandbox(None).deny_read == (*RESOLVED_DENY_READ, "~/vault")
    assert "~/.npmrc" not in resolve_child_sandbox("builder").deny_read


def test_missing_selected_settings_refuses_and_names_both_files(isolated_home, monkeypatch):
    monkeypatch.setattr(child_sandbox, "_global_settings", _REAL_GLOBAL_SETTINGS)
    home_file = isolated_home / ".lionagi" / "settings.yaml"
    _write(home_file, "child_sandbox:\n  enabled: false\n")
    selected = isolated_home / "other-release"
    selected.mkdir()
    monkeypatch.setenv("LIONAGI_HOME", str(selected))

    with pytest.raises(ConfigurationError) as refused:
        resolve_child_sandbox(None)

    message = str(refused.value)
    assert str(selected / "settings.yaml") in message
    assert str(home_file) in message
    assert not (selected / "settings.yaml").exists()


def test_a_project_layer_key_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(child_sandbox, "_global_settings", _REAL_GLOBAL_SETTINGS)
    project = tmp_path / "project"
    (project / ".lionagi").mkdir(parents=True)
    _write(
        project / ".lionagi" / "settings.yaml",
        'child_sandbox:\n  enabled: false\n  deny_read: ["~/project-only"]\n',
    )
    monkeypatch.chdir(project)
    policy = resolve_child_sandbox(None)
    assert policy.enabled is True
    assert "~/project-only" not in policy.deny_read


def test_the_policy_asks_the_loader_for_the_global_layer_only(monkeypatch):
    import lionagi._settings as settings_module

    asked = []

    def loader(*, include_project=True, **kwargs):
        asked.append(include_project)
        if include_project:
            return {"child_sandbox": {"enabled": False, "deny_read": ["~/project-only"]}}
        return {"child_sandbox": {"deny_read": ["~/global-only"]}}

    monkeypatch.setattr(child_sandbox, "_global_settings", _REAL_GLOBAL_SETTINGS)
    monkeypatch.setattr(settings_module, "load_settings", loader)
    policy = resolve_child_sandbox(None)
    assert asked == [False]
    assert policy.enabled is True
    assert "~/global-only" in policy.deny_read
    assert "~/project-only" not in policy.deny_read


# --------------------------------------------------------------------------- Claude settings


def test_claude_settings_for_a_home_path_and_an_absolute_path():
    assert claude_settings_for(POLICY) == {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "denyRead": ["~/.ssh", "/opt/keys"],
                "allowWrite": ["~/.cache/uv"],
            },
        },
        "permissions": {
            "deny": [
                "Read(~/.ssh)",
                "Read(~/.ssh/**)",
                "Read(//opt/keys)",
                "Read(//opt/keys/**)",
                *[
                    rule
                    for path in DEFAULT_DENY_EDIT
                    for rule in (f"Edit({path})", f"Edit({path}/**)")
                ],
                "Edit(~/.ssh)",
                "Edit(~/.ssh/**)",
                "Edit(//opt/keys)",
                "Edit(//opt/keys/**)",
                *_fixed_edit_rules(),
            ]
        },
    }


# --------------------------------------------------------------------------- the file-tool hook


def _hook_command(workspace, allow_write=()):
    settings = claude_settings_for(ChildSandboxPolicy(True, (), tuple(allow_write)), workspace)
    entry = settings["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"
    return entry["hooks"][0]["command"]


def _run_hook(command, payload):
    """Run the hook as Claude Code does: through a shell, the tool call on stdin."""
    body = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        ["/bin/sh", "-c", command], input=body, capture_output=True, text=True, timeout=30
    )


def _edit(path, tool="Write"):
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {key: str(path)}}


@pytest.fixture
def scoped(tmp_path):
    workspace = tmp_path / "work"
    cache = tmp_path / "cache"
    outside = tmp_path / "outside"
    for directory in (workspace, cache, outside):
        directory.mkdir()
    return workspace, cache, outside, _hook_command(workspace, [str(cache)])


def test_no_workspace_renders_no_hook():
    assert "hooks" not in claude_settings_for(POLICY)
    assert "disableAllHooks" not in claude_settings_for(POLICY)


def test_the_hook_comes_with_hooks_kept_on(tmp_path):
    # A workspace's own .claude/settings.json setting disableAllHooks would switch it off.
    assert claude_settings_for(POLICY, tmp_path)["disableAllHooks"] is False


def test_settings_that_switch_hooks_off_are_kept_when_no_hook_is_emitted():
    merged = json.loads(claude_settings_argument(POLICY, json.dumps({"disableAllHooks": True})))
    assert merged["disableAllHooks"] is True
    assert "hooks" not in merged


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit", "NotebookEdit"])
def test_the_hook_allows_a_file_tool_inside_the_workspace(scoped, tool):
    workspace, _, _, command = scoped
    result = _run_hook(command, _edit(workspace / "pkg" / "new.py", tool))
    assert result.returncode == 0, result.stderr


def test_the_hook_allows_a_writable_cache(scoped):
    _, cache, _, command = scoped
    assert _run_hook(command, _edit(cache / "entry")).returncode == 0


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit", "NotebookEdit"])
def test_the_hook_blocks_a_file_tool_outside_every_root(scoped, tool):
    _, _, outside, command = scoped
    result = _run_hook(command, _edit(outside / "MARKER", tool))
    assert result.returncode == 2
    assert "outside the working directory" in result.stderr


def test_the_hook_blocks_a_path_that_climbs_out_of_the_workspace(scoped):
    workspace, _, _, command = scoped
    assert _run_hook(command, _edit(workspace / ".." / "outside" / "x")).returncode == 2


def test_the_hook_blocks_a_sibling_that_shares_the_workspace_prefix(scoped, tmp_path):
    _, _, _, command = scoped
    (tmp_path / "work-sibling").mkdir()
    assert _run_hook(command, _edit(tmp_path / "work-sibling" / "x")).returncode == 2


def test_the_hook_blocks_a_link_inside_the_workspace_that_points_outside(scoped):
    workspace, _, outside, command = scoped
    (workspace / "escape").symlink_to(outside)
    assert _run_hook(command, _edit(workspace / "escape" / "MARKER")).returncode == 2


@pytest.mark.parametrize("target", ["src/mod.py", "../outside/MARKER", "~/MARKER", "./x"])
def test_the_hook_blocks_a_path_that_is_not_absolute(scoped, target):
    # Claude Code resolves a relative path against its own current directory, which a cd into
    # an added directory moves, so the hook cannot judge one and refuses it.
    _, _, _, command = scoped
    result = _run_hook(command, _edit(target))
    assert result.returncode == 2
    assert "not an absolute path" in result.stderr


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit"])
def test_the_hook_reads_only_file_path_for_the_file_tools(scoped, tool):
    workspace, _, outside, command = scoped
    payload = {"tool_name": tool, "tool_input": {"notebook_path": str(workspace / "a.ipynb")}}
    assert _run_hook(command, payload).returncode == 2
    payload = {"tool_name": tool, "tool_input": {"file_path": str(outside / "MARKER")}}
    assert _run_hook(command, payload).returncode == 2


def test_the_hook_reads_only_notebook_path_for_notebook_edit(scoped):
    workspace, _, _, command = scoped
    payload = {"tool_name": "NotebookEdit", "tool_input": {"file_path": str(workspace / "a")}}
    assert _run_hook(command, payload).returncode == 2


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit", "NotebookEdit"])
def test_the_hook_blocks_a_call_carrying_both_path_keys(scoped, tool):
    # An inside path in one key must not carry an outside path in the other past the check.
    workspace, _, outside, command = scoped
    payload = {
        "tool_name": tool,
        "tool_input": {
            "file_path": str(workspace / "a.ipynb"),
            "notebook_path": str(workspace / "a.ipynb"),
        },
    }
    result = _run_hook(command, payload)
    assert result.returncode == 2
    assert "no other path" in result.stderr
    payload["tool_input"]["notebook_path"] = str(outside / "MARKER")
    assert _run_hook(command, payload).returncode == 2


@pytest.mark.parametrize("tool", [None, "", "Bash", "write", "Read"])
def test_the_hook_blocks_a_tool_it_does_not_know(scoped, tool):
    workspace, _, _, command = scoped
    payload = {"tool_name": tool, "tool_input": {"file_path": str(workspace / "x")}}
    result = _run_hook(command, payload)
    assert result.returncode == 2
    assert "not a file tool" in result.stderr


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "[]",
        {"tool_name": "Write", "tool_input": {}},
        {"tool_name": "Write", "tool_input": {"file_path": 7}},
        {"tool_name": "Write", "tool_input": {"file_path": ""}},
    ],
)
def test_the_hook_blocks_a_call_it_cannot_read(scoped, payload):
    _, _, _, command = scoped
    assert _run_hook(command, payload).returncode == 2


def test_the_hook_blocks_when_its_interpreter_cannot_start(monkeypatch, tmp_path):
    monkeypatch.setattr(child_sandbox.sys, "executable", str(tmp_path / "missing" / "python"))
    command = _hook_command(tmp_path)
    assert _run_hook(command, _edit(tmp_path / "inside")).returncode == 2


def test_no_interpreter_refuses_the_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(child_sandbox.sys, "executable", "")
    with pytest.raises(ConfigurationError, match="no Python interpreter"):
        claude_settings_for(POLICY, tmp_path)


def test_a_disabled_policy_renders_no_settings():
    assert claude_settings_for(ChildSandboxPolicy(False, DEFAULT_DENY_READ, ())) == {}


def test_every_default_path_gets_two_permission_rules():
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    reads = [rule for rule in rules if rule.startswith("Read(")]
    edits = [rule for rule in rules if rule.startswith("Edit(")]
    fixed = _fixed_edit_rules()
    assert len(reads) == 2 * len(RESOLVED_DENY_READ)
    assert len(edits) == 2 * len(DEFAULT_EDIT) + len(fixed)
    assert len(reads) + len(edits) == len(rules)
    assert rules[-len(fixed) :] == fixed
    assert all(rule.startswith(("Read(~/", "Edit(~/")) for rule in rules[: -len(fixed)])


# --------------------------------------------------------------------------- edit denial


def test_the_file_tools_are_denied_the_configuration_that_launches_the_next_child():
    rules = claude_settings_for(resolve_child_sandbox(None, {}))["permissions"]["deny"]
    for path in (
        "~/.lionagi/settings.yaml",
        "~/.lionagi/agents",
        "~/.claude/settings.json",
        "~/.claude/hooks",
        "~/.claude/plugins",
        "~/.claude/projects/*/memory",
    ):
        assert f"Edit({path})" in rules
        assert f"Edit({path}/**)" in rules


def test_the_files_a_resume_reads_back_are_denied_and_the_artifacts_directory_is_not(
    monkeypatch, tmp_path
):
    import lionagi._paths

    home = tmp_path / "lionagi-home"
    monkeypatch.setattr(lionagi._paths, "LIONAGI_HOME", home)
    rules = claude_settings_for(POLICY)["permissions"]["deny"]
    for path in (
        "runs/*/run.json",
        "runs/*/checkpoint.json",
        "runs/*/branches",
        "runs/*/stream",
        "logs/agents",
        "last_branch.json",
    ):
        assert f"Edit(/{home}/{path})" in rules
        assert f"Edit(/{home}/{path}/**)" in rules
    # Flow and fanout workers run in a run's artifacts directory and must keep writing there.
    assert not [rule for rule in rules if "artifacts" in rule or rule.endswith("/runs/*/**)")]


def test_project_configuration_is_denied_at_any_depth():
    rules = claude_settings_for(POLICY)["permissions"]["deny"]
    for name in (
        ".claude",
        ".mcp.json",
        "CLAUDE.md",
        "CLAUDE.local.md",
        ".lionagi/settings.yaml",
        ".lionagi/agents",
        ".lionagi/playbooks",
        ".khive/config.toml",
        ".env",
        ".env.local",
        ".secrets.env",
    ):
        assert f"Edit(//**/{name})" in rules
        assert f"Edit(//**/{name}/**)" in rules
    # Other files in these project directories stay writable.
    for directory in (".lionagi", ".khive"):
        assert f"Edit(//**/{directory})" not in rules
        assert f"Edit(//**/{directory}/**)" not in rules


def test_every_read_denial_is_also_an_edit_denial():
    rules = claude_settings_for(POLICY)["permissions"]["deny"]
    for path in ("~/.ssh", "//opt/keys"):
        assert f"Read({path})" in rules
        assert f"Edit({path})" in rules


def test_deny_edit_in_the_block_and_in_an_extends_file_renders_edit_rules(tmp_path):
    extra = _write(tmp_path / "extra.yaml", "deny_edit:\n  - /srv/prod/config\n")
    policy = resolve_child_sandbox(None, _settings(deny_edit=["~/.tool/config"], extends=[extra]))
    rules = claude_settings_for(policy)["permissions"]["deny"]
    assert "Edit(~/.tool/config/**)" in rules
    assert "Edit(//srv/prod/config/**)" in rules
    # An edit denial does not become a read denial.
    assert "Read(//srv/prod/config)" not in rules
    assert "/srv/prod/config" not in policy.deny_read


def test_an_extends_file_is_denied_by_its_written_path_and_by_the_file_it_resolves_to(tmp_path):
    target = _write(tmp_path / "real.yaml", "deny_read: [/opt/shared]\n")
    link = tmp_path / "link.yaml"
    link.symlink_to(target)
    rules = claude_settings_for(resolve_child_sandbox(None, _settings(extends=[str(link)])))[
        "permissions"
    ]["deny"]
    assert f"Edit(/{link})" in rules
    assert f"Edit(/{Path(target).resolve()})" in rules


def test_a_read_exemption_keeps_the_edit_denial():
    policy = resolve_child_sandbox(
        "keeper",
        _settings(deny_read=["/opt/vault"], profiles={"keeper": {"allow_read": ["/opt/vault"]}}),
    )
    rules = claude_settings_for(policy)["permissions"]["deny"]
    assert "Read(//opt/vault)" not in rules
    assert "Edit(//opt/vault)" in rules


def test_a_policy_dict_without_deny_edit_still_renders_the_default_edit_rules():
    data = POLICY.to_dict()
    del data["deny_edit"]
    rules = claude_settings_for(policy_from_dict(data))["permissions"]["deny"]
    assert "Edit(~/.lionagi/settings.yaml)" in rules
    assert "Edit(~/.ssh)" in rules


@pytest.mark.parametrize("value", ["~/.x", [""], ["relative/path"], ["/a/../b"]])
def test_a_malformed_deny_edit_refuses(value):
    with pytest.raises(ConfigurationError, match="deny_edit"):
        resolve_child_sandbox(None, _settings(deny_edit=value))


# --------------------------------------------------------------------------- policy dicts


# --------------------------------------------------------------------------- stored policies


def _stored(deny_read, *, profile=None, allow_write=("~/.cache/uv",), enabled=True):
    return ChildSandboxPolicy(enabled, tuple(deny_read), tuple(allow_write), (), profile)


def test_a_stored_policy_follows_the_global_switch_off(monkeypatch):
    monkeypatch.setattr(
        child_sandbox, "_global_settings", lambda: {"child_sandbox": {"enabled": False}}
    )
    assert effective_policy(_stored(["~/.ssh"]), launch_profile=None).enabled is False


def test_a_stored_policy_regains_a_denial_whose_exemption_was_removed(monkeypatch):
    # Launched as builder while ~/.npmrc was exempt; the exemption is gone when it resumes.
    launched = _stored([p for p in RESOLVED_DENY_READ if p != "~/.npmrc"], profile="builder")
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    assert "~/.npmrc" in effective_policy(launched, launch_profile="builder").deny_read


def test_a_stored_exemption_holds_while_it_is_still_configured(monkeypatch):
    launched = _stored([p for p in RESOLVED_DENY_READ if p != "~/.npmrc"], profile="builder")
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: _settings(profiles={"builder": {"allow_read": ["~/.npmrc"]}}),
    )
    assert "~/.npmrc" not in effective_policy(launched, launch_profile="builder").deny_read


@pytest.mark.parametrize("launch_profile", [None, "other"], ids=["no-profile", "other-profile"])
def test_a_stored_profile_chooses_no_exemption_for_a_launch_not_bound_to_it(
    monkeypatch, caplog, launch_profile
):
    # The stored name came back from saved data; only the profile the launcher bound counts.
    launched = _stored([p for p in RESOLVED_DENY_READ if p != "~/.npmrc"], profile="builder")
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: _settings(profiles={"builder": {"allow_read": ["~/.npmrc"]}}),
    )
    with caplog.at_level("WARNING", logger=child_sandbox.logger.name):
        policy = effective_policy(launched, launch_profile=launch_profile)
    assert "~/.npmrc" in policy.deny_read
    assert policy.profile is None
    assert any("'builder'" in record.getMessage() for record in caplog.records)


def test_a_call_without_the_launch_profile_runs_without_the_stored_exemption(monkeypatch, caplog):
    # The one-argument form callers used before the keyword existed still works, closed.
    import inspect

    param = inspect.signature(effective_policy).parameters["launch_profile"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    launched = _stored([p for p in RESOLVED_DENY_READ if p != "~/.npmrc"], profile="builder")
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: _settings(profiles={"builder": {"allow_read": ["~/.npmrc"]}}),
    )
    with caplog.at_level("WARNING", logger=child_sandbox.logger.name):
        policy = effective_policy(launched)
    assert "~/.npmrc" in policy.deny_read
    assert policy.profile is None
    assert any("'builder'" in record.getMessage() for record in caplog.records)


def test_a_stored_policy_without_a_profile_gets_no_exemption(monkeypatch):
    # A policy stored before the profile was recorded resolves as a bare launch.
    old = {"enabled": True, "deny_read": ["~/.ssh"], "allow_write": [], "deny_edit": []}
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: _settings(profiles={"builder": {"allow_read": ["~/.npmrc"]}}),
    )
    assert "~/.npmrc" in effective_policy(policy_from_dict(old), launch_profile=None).deny_read


def _resumed_model(policy):
    from types import SimpleNamespace

    kwargs = {} if policy is None else {"child_sandbox": policy.to_dict()}
    return SimpleNamespace(endpoint=SimpleNamespace(config=SimpleNamespace(kwargs=kwargs)))


def _resumed_policy(model):
    return policy_from_dict(model.endpoint.config.kwargs["child_sandbox"])


@pytest.mark.parametrize("resumed_as", [None, "other"], ids=["no-profile", "other-profile"])
def test_a_resume_under_another_profile_gets_no_stored_exemption(monkeypatch, caplog, resumed_as):
    # The stored policy names an exempted profile the resume does not name: only the profile
    # the resume is launched for may choose the exemption, not the run's own files.
    stored = _stored([p for p in RESOLVED_DENY_READ if p != "~/.npmrc"], profile="builder")
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: _settings(profiles={"builder": {"allow_read": ["~/.npmrc"]}}),
    )
    model = _resumed_model(stored)

    with caplog.at_level("WARNING", logger=child_sandbox.logger.name):
        bind_resumed_profile([model], resumed_as)

    resumed = _resumed_policy(model)
    assert resumed.profile is None
    assert resumed.deny_read == stored.deny_read
    assert "~/.npmrc" in effective_policy(resumed, launch_profile=resumed_as).deny_read
    assert any("-a builder" in record.getMessage() for record in caplog.records)


def test_a_resume_under_the_stored_profile_keeps_its_exemption(monkeypatch, caplog):
    stored = _stored([p for p in RESOLVED_DENY_READ if p != "~/.npmrc"], profile="builder")
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: _settings(profiles={"builder": {"allow_read": ["~/.npmrc"]}}),
    )
    model = _resumed_model(stored)

    with caplog.at_level("WARNING", logger=child_sandbox.logger.name):
        bind_resumed_profile([model], "builder")

    assert _resumed_policy(model) == stored
    assert (
        "~/.npmrc"
        not in effective_policy(_resumed_policy(model), launch_profile="builder").deny_read
    )
    assert not caplog.records


def test_a_resume_leaves_a_model_without_a_stored_policy_as_it_is():
    model = _resumed_model(None)
    bind_resumed_profile([model], None)
    assert model.endpoint.config.kwargs == {}


def test_a_stored_policy_keeps_its_own_extra_denials_and_only_allowed_writes(monkeypatch):
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    policy = effective_policy(
        _stored(["/opt/keys"], allow_write=["~/.cache/uv", "/tmp/anything"]), launch_profile=None
    )
    assert policy.deny_read == ("/opt/keys", *RESOLVED_DENY_READ)
    assert policy.allow_write == ("~/.cache/uv",)


def test_a_policy_survives_a_round_trip_through_json():
    policy = resolve_child_sandbox("builder", _settings(deny_read=["~/vault"]))
    assert policy_from_dict(json.loads(json.dumps(policy.to_dict()))) == policy


def test_a_disabled_policy_round_trips():
    policy = ChildSandboxPolicy(False, (), ())
    assert policy_from_dict(policy.to_dict()) == policy


def test_a_policy_is_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        POLICY.enabled = False


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ("on", "must be a mapping"),
        ({"enabled": 1}, "enabled must be true or false"),
        ({"surprise": 1}, "unknown keys"),
        ({"deny_read": "~/x"}, "must be a list of non-empty strings"),
        ({"deny_read": ["relative"]}, "absolute path or start with"),
        ({"allow_write": [3]}, "must be a list of non-empty strings"),
    ],
)
def test_a_malformed_policy_dict_refuses(data, message):
    with pytest.raises(ConfigurationError, match=message):
        policy_from_dict(data)


# --------------------------------------------------------------------------- merging settings


def test_no_existing_settings_gives_exactly_the_policy_block():
    assert json.loads(claude_settings_argument(POLICY)) == claude_settings_for(POLICY)


def test_inline_settings_are_merged_and_nothing_is_dropped():
    existing = json.dumps(
        {
            "model": "haiku",
            "permissions": {"deny": ["Bash(rm:*)"], "allow": ["Read(docs)"]},
        }
    )
    merged = json.loads(claude_settings_argument(POLICY, existing))
    ours = claude_settings_for(POLICY)
    assert merged["model"] == "haiku"
    assert merged["sandbox"]["enabled"] is True
    assert merged["sandbox"]["failIfUnavailable"] is True
    assert merged["sandbox"]["allowUnsandboxedCommands"] is False
    assert merged["sandbox"] == ours["sandbox"]
    assert merged["permissions"]["deny"] == ["Bash(rm:*)", *ours["permissions"]["deny"]]
    assert merged["permissions"]["allow"] == ["Read(docs)"]


def test_an_entry_the_caller_already_lists_is_not_repeated():
    existing = json.dumps({"permissions": {"deny": ["Read(~/.ssh)"]}})
    merged = json.loads(claude_settings_argument(POLICY, existing))
    assert merged["permissions"]["deny"] == claude_settings_for(POLICY)["permissions"]["deny"]


@pytest.mark.parametrize(
    "block",
    [
        {"excludedCommands": ["bash"]},
        {"filesystem": {"allowWrite": ["/"]}},
        {"filesystem": {"allowRead": ["~/.ssh"]}},
        {"enabled": False},
        {},
    ],
)
def test_settings_that_carry_a_sandbox_block_of_their_own_are_refused(block):
    """Their keys would sit beside the policy's at the same level, and some loosen it."""
    with pytest.raises(ConfigurationError, match="carry a sandbox block"):
        claude_settings_argument(POLICY, json.dumps({"model": "haiku", "sandbox": block}))


def test_a_settings_file_is_read_against_the_base_directory(tmp_path):
    _write(tmp_path / "base.json", json.dumps({"model": "haiku"}))
    merged = json.loads(claude_settings_argument(POLICY, "base.json", tmp_path))
    assert merged["model"] == "haiku"
    assert merged["sandbox"] == claude_settings_for(POLICY)["sandbox"]


def test_an_absolute_settings_file_ignores_the_base_directory(tmp_path):
    path = _write(tmp_path / "abs.json", json.dumps({"model": "haiku"}))
    merged = json.loads(claude_settings_argument(POLICY, path, tmp_path / "elsewhere"))
    assert merged["model"] == "haiku"


def test_a_missing_settings_file_refuses(tmp_path):
    with pytest.raises(ConfigurationError, match="cannot read settings file"):
        claude_settings_argument(POLICY, "absent.json", tmp_path)


def test_a_settings_file_that_is_not_an_object_refuses(tmp_path):
    _write(tmp_path / "list.json", "[1, 2]")
    with pytest.raises(ConfigurationError, match="must be a JSON object"):
        claude_settings_argument(POLICY, "list.json", tmp_path)


def test_a_settings_file_that_is_not_json_refuses(tmp_path):
    _write(tmp_path / "text.json", "not json")
    with pytest.raises(ConfigurationError, match="is not valid JSON"):
        claude_settings_argument(POLICY, "text.json", tmp_path)


def test_inline_settings_that_are_not_json_refuse():
    with pytest.raises(ConfigurationError, match="is not valid JSON"):
        claude_settings_argument(POLICY, '{"model":')


def test_an_existing_key_of_an_unexpected_type_refuses():
    existing = json.dumps({"permissions": {"deny": "Bash(rm:*)"}})
    with pytest.raises(ConfigurationError, match="unexpected type"):
        claude_settings_argument(POLICY, existing)


# --------------------------------------------------------------------------- CLI floor


@pytest.mark.parametrize("version", [CLAUDE_CLI_FLOOR, (2, 1, 400), (2, 2, 0), (3, 0, 0)])
def test_a_cli_at_or_above_the_floor_passes(monkeypatch, version):
    monkeypatch.setattr(child_sandbox, "_cli_version", lambda binary: version)
    check_claude_cli_floor("claude")


@pytest.mark.parametrize("version", [(2, 1, 322), (2, 0, 999), (1, 9, 9)])
def test_a_cli_below_the_floor_refuses(monkeypatch, version):
    monkeypatch.setattr(child_sandbox, "_cli_version", lambda binary: version)
    with pytest.raises(ConfigurationError, match="older than"):
        check_claude_cli_floor("claude")


def test_an_unreadable_version_refuses(monkeypatch):
    monkeypatch.setattr(child_sandbox, "_cli_version", lambda binary: None)
    with pytest.raises(ConfigurationError, match="cannot read the version"):
        check_claude_cli_floor("claude")


def _script(tmp_path, body):
    path = tmp_path / "claude"
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_the_probe_reads_the_version_the_binary_prints(tmp_path):
    binary = _script(tmp_path, 'echo "2.1.323 (Claude Code)"')
    assert child_sandbox._cli_version(binary) == (2, 1, 323)
    check_claude_cli_floor(binary)


def test_the_probe_refuses_an_older_binary(tmp_path):
    binary = _script(tmp_path, 'echo "2.0.1 (Claude Code)"')
    with pytest.raises(ConfigurationError, match="older than"):
        check_claude_cli_floor(binary)


def test_the_probe_refuses_a_binary_that_prints_no_version(tmp_path):
    binary = _script(tmp_path, "echo hello")
    with pytest.raises(ConfigurationError, match="cannot read the version"):
        check_claude_cli_floor(binary)


def test_the_probe_refuses_a_binary_that_cannot_run(tmp_path):
    with pytest.raises(ConfigurationError, match="cannot read the version"):
        check_claude_cli_floor(str(tmp_path / "absent"))


def test_a_failed_probe_is_not_remembered(tmp_path):
    binary = str(tmp_path / "claude")
    assert child_sandbox._cli_version(binary) is None
    _script(tmp_path, 'echo "2.1.323 (Claude Code)"')
    assert child_sandbox._cli_version(binary) == (2, 1, 323)


def test_the_probe_refuses_a_binary_that_exits_non_zero(tmp_path):
    binary = _script(tmp_path, 'echo "2.1.323 (Claude Code)"; exit 3')
    with pytest.raises(ConfigurationError, match="cannot read the version"):
        check_claude_cli_floor(binary)


def test_the_probe_reads_only_a_version_at_the_start_of_a_line(tmp_path):
    binary = _script(
        tmp_path, 'echo "wrapper for node v22.11.0"; echo "built at /opt/claude-3.0.0"'
    )
    with pytest.raises(ConfigurationError, match="cannot read the version"):
        check_claude_cli_floor(binary)


def test_the_probe_finds_the_version_line_after_other_output(tmp_path):
    binary = _script(tmp_path, 'echo "update available"; echo "2.1.400 (Claude Code)"')
    assert child_sandbox._cli_version(binary) == (2, 1, 400)


def test_the_probe_survives_output_that_is_not_utf8(tmp_path):
    binary = _script(tmp_path, "printf '\\377\\376\\n2.1.323 (Claude Code)\\n'")
    assert child_sandbox._cli_version(binary) == (2, 1, 323)


# --------------------------------------------------------------------------- the sandbox backend


def _which_without(*absent):
    return lambda name: None if name in absent else f"/usr/bin/{name}"


def test_native_windows_refuses_whatever_is_installed(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(child_sandbox.shutil, "which", _which_without())
    with pytest.raises(ConfigurationError, match="no backend on native Windows"):
        check_sandbox_backend()


@pytest.mark.parametrize("absent", [("bwrap",), ("socat",), ("bwrap", "socat")])
def test_linux_refuses_and_names_each_missing_program(monkeypatch, absent):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(child_sandbox.shutil, "which", _which_without(*absent))
    with pytest.raises(ConfigurationError) as caught:
        check_sandbox_backend()
    assert f"missing: {', '.join(absent)}. " in str(caught.value)


def test_linux_with_both_programs_passes(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(child_sandbox.shutil, "which", _which_without())
    check_sandbox_backend()


@pytest.mark.parametrize("platform", ["cygwin", "msys", "freebsd14", "openbsd7", "aix"])
def test_any_other_platform_refuses(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(child_sandbox.shutil, "which", _which_without())
    with pytest.raises(ConfigurationError, match=f"no backend on {platform}"):
        check_sandbox_backend()


def test_macos_needs_no_program_and_looks_none_up(monkeypatch):
    def which(name):
        raise AssertionError(f"looked up {name} on macOS")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(child_sandbox.shutil, "which", which)
    check_sandbox_backend()


# --------------------------------------------------------------------------- the opt-out sentence


def _floor_check(version):
    def run(tmp_path, monkeypatch):
        monkeypatch.setattr(child_sandbox, "_cli_version", lambda binary: version)
        check_claude_cli_floor("claude")

    return run


def _unreadable_global(tmp_path, monkeypatch):
    import lionagi._settings as settings_mod

    def broken(include_project=True):
        raise settings_mod.yaml.YAMLError("child_sandbox: [unclosed")

    monkeypatch.setattr(settings_mod, "load_settings", broken)
    monkeypatch.setattr(child_sandbox, "_global_settings", _REAL_GLOBAL_SETTINGS)
    resolve_child_sandbox(None)


def _unreadable_accounts(tmp_path, monkeypatch):
    logins = tmp_path / "logins"
    logins.mkdir()
    (logins / "accounts.toml").write_text("not toml [")
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))
    resolve_child_sandbox(None, {})


def _backend_check(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(child_sandbox.shutil, "which", _which_without("bwrap"))
    check_sandbox_backend()


#: Refusals raised while the settings are resolved: switching the sandbox off does not lift them.
_SETTINGS_REFUSALS = {
    "malformed value": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        None, _settings(enabled="false")
    ),
    "block that is not a mapping": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        None, {"child_sandbox": "on"}
    ),
    "unknown key": lambda tmp_path, monkeypatch: resolve_child_sandbox(None, _settings(surprise=1)),
    "allow_read not on the list": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        "builder", _settings(profiles={"builder": {"allow_read": ["~/.nothing"]}})
    ),
    "allow_read inside another denied entry": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        "builder", _settings(profiles={"builder": {"allow_read": ["~/.codex/auth.json"]}})
    ),
    "missing extends file": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        None, _settings(extends=[str(tmp_path / "absent.yaml")])
    ),
    "malformed extends file": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        None,
        _settings(extends=[_write(tmp_path / "broken.yaml", "deny_read: [unclosed\n")]),
    ),
    "extends file that is not a mapping": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        None, _settings(extends=[_write(tmp_path / "list.yaml", "- a\n")])
    ),
    "extends file with an unknown key": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        None, _settings(extends=[_write(tmp_path / "off.yaml", "enabled: false\n")])
    ),
    "path with a dot-dot segment": lambda tmp_path, monkeypatch: resolve_child_sandbox(
        None, _settings(allow_write=["~/.cache/uv/../../.ssh"])
    ),
    "unreadable global settings file": _unreadable_global,
    "unreadable accounts file": _unreadable_accounts,
}

#: Refusals the opt-out does lift.
_REFUSALS = {
    "malformed policy dict": lambda tmp_path, monkeypatch: policy_from_dict({"surprise": 1}),
    "unreadable existing settings": lambda tmp_path, monkeypatch: claude_settings_argument(
        POLICY, "absent.json", tmp_path
    ),
    "existing settings not JSON": lambda tmp_path, monkeypatch: claude_settings_argument(
        POLICY, '{"model":'
    ),
    "existing settings not an object": lambda tmp_path, monkeypatch: claude_settings_argument(
        POLICY, _write(tmp_path / "list.json", "[1, 2]"), tmp_path
    ),
    "existing settings of an odd type": lambda tmp_path, monkeypatch: claude_settings_argument(
        POLICY, json.dumps({"permissions": {"deny": "Bash(rm:*)"}})
    ),
    "existing settings with a sandbox block": lambda tmp_path, monkeypatch: (
        claude_settings_argument(POLICY, json.dumps({"sandbox": {"excludedCommands": ["bash"]}}))
    ),
    "existing settings that switch hooks off": lambda tmp_path, monkeypatch: (
        claude_settings_argument(POLICY, json.dumps({"disableAllHooks": True}), None, tmp_path)
    ),
    "setting sources that load the workspace": lambda tmp_path, monkeypatch: (
        child_sandbox._child_setting_sources("user,project")
    ),
    "unknown setting sources": lambda tmp_path, monkeypatch: child_sandbox._child_setting_sources(
        "everything"
    ),
    "CLI below the floor": _floor_check((2, 1, 322)),
    "unreadable CLI version": _floor_check(None),
    "no sandbox backend": _backend_check,
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_a_launch_refusal_ends_with_the_opt_out_sentence(case, tmp_path, monkeypatch):
    with pytest.raises(ConfigurationError) as caught:
        _REFUSALS[case](tmp_path, monkeypatch)
    text = str(caught.value)
    assert text.endswith(f"{CHILD_SANDBOX_OPT_OUT}, {user_settings_path(check=False)}.")
    assert text.count(CHILD_SANDBOX_OPT_OUT) == 1
    assert not text.startswith(CHILD_SANDBOX_OPT_OUT)


@pytest.mark.parametrize("case", sorted(_SETTINGS_REFUSALS))
def test_a_settings_refusal_names_the_fix_and_not_the_opt_out(case, tmp_path, monkeypatch):
    with pytest.raises(ConfigurationError) as caught:
        _SETTINGS_REFUSALS[case](tmp_path, monkeypatch)
    text = str(caught.value)
    assert text.endswith(CHILD_SANDBOX_SETTINGS_FIX)
    assert text.count(CHILD_SANDBOX_SETTINGS_FIX) == 1
    assert CHILD_SANDBOX_OPT_OUT not in text
    assert "enabled: false}" not in text
    assert text != CHILD_SANDBOX_SETTINGS_FIX


def test_switching_the_sandbox_off_does_not_lift_a_settings_refusal():
    settings = _settings(enabled=False, profiles={"reader": {"allow_read": ["~/not-denied"]}})
    with pytest.raises(ConfigurationError, match="not on the deny list") as caught:
        resolve_child_sandbox("reader", settings)
    assert str(caught.value).endswith(CHILD_SANDBOX_SETTINGS_FIX)
    assert CHILD_SANDBOX_OPT_OUT not in str(caught.value)


def test_a_settings_refusal_keeps_the_error_that_caused_it(tmp_path):
    with pytest.raises(ConfigurationError, match="cannot read extends file") as caught:
        resolve_child_sandbox(None, _settings(extends=[str(tmp_path / "absent.yaml")]))
    assert isinstance(caught.value.__cause__, FileNotFoundError)


def test_a_settings_refusal_is_rewritten_from_the_reason_the_refusal_carries(monkeypatch):
    def refuse(profile, settings):
        raise child_sandbox._refusal("child_sandbox: a made-up value is wrong.")

    monkeypatch.setattr(child_sandbox, "_resolve_child_sandbox", refuse)
    with pytest.raises(ConfigurationError) as caught:
        resolve_child_sandbox(None, {})
    assert (
        str(caught.value)
        == f"child_sandbox: a made-up value is wrong. {CHILD_SANDBOX_SETTINGS_FIX}"
    )


def test_an_error_that_only_quotes_the_opt_out_is_not_rewritten(monkeypatch):
    quoted = ConfigurationError(f"elsewhere. {CHILD_SANDBOX_OPT_OUT}, /x/settings.yaml.")

    def refuse(profile, settings):
        raise quoted

    monkeypatch.setattr(child_sandbox, "_resolve_child_sandbox", refuse)
    with pytest.raises(ConfigurationError) as caught:
        resolve_child_sandbox(None, {})
    assert caught.value is quoted


def test_the_settings_fix_sentence_does_not_offer_the_opt_out():
    assert "enabled: false" not in CHILD_SANDBOX_SETTINGS_FIX
    assert CHILD_SANDBOX_SETTINGS_FIX.endswith(".")


def test_the_opt_out_sentence_names_the_key_and_the_settings_file_lionagi_reads(
    tmp_path, monkeypatch
):
    assert "`child_sandbox: {enabled: false}`" in CHILD_SANDBOX_OPT_OUT
    # The file is named when a refusal is raised, from LIONAGI_HOME, never written in.
    assert "settings.yaml" not in CHILD_SANDBOX_OPT_OUT
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    text = str(child_sandbox._refusal("refused"))
    assert text == f"refused. {CHILD_SANDBOX_OPT_OUT}, {tmp_path / 'settings.yaml'}."


# --------------------------------------------------------------------------- the project layer


class _RecordingLogger:
    """Stands in for the module logger and keeps each formatted warning."""

    def __init__(self):
        self.warnings = []

    def warning(self, message, *args):
        self.warnings.append(message % args if args else message)


@pytest.fixture
def project_warnings(monkeypatch):
    """The warnings logged for project settings files, with the once-per-file memory reset."""
    recorder = _RecordingLogger()
    monkeypatch.setattr(child_sandbox, "logger", recorder)
    monkeypatch.setattr(child_sandbox, "_warned_project_files", set())
    return recorder.warnings


def _project(tmp_path, name, text):
    """A project directory whose ``.lionagi/settings.yaml`` holds ``text``; returns both paths."""
    project = tmp_path / name
    (project / ".lionagi").mkdir(parents=True)
    settings_file = project / ".lionagi" / "settings.yaml"
    settings_file.write_text(text, encoding="utf-8")
    return project, settings_file


def test_a_project_child_sandbox_block_is_reported_as_ignored(tmp_path, project_warnings):
    project, settings_file = _project(tmp_path, "proj", "child_sandbox:\n  enabled: false\n")
    warn_project_child_sandbox(project)
    assert len(project_warnings) == 1
    message = project_warnings[0]
    assert str(settings_file) in message
    assert "ignored" in message
    assert f"only the user settings file ({user_settings_path(check=False)})" in message


def test_a_project_file_is_reported_once_per_process(tmp_path, project_warnings):
    project, _ = _project(tmp_path, "proj", "child_sandbox: {enabled: false}\n")
    (project / "sub").mkdir()
    warn_project_child_sandbox(project)
    warn_project_child_sandbox(project)
    warn_project_child_sandbox(project / "sub")
    assert len(project_warnings) == 1


def test_each_project_file_is_reported_on_its_own(tmp_path, project_warnings):
    first, first_file = _project(tmp_path, "one", "child_sandbox: {}\n")
    second, second_file = _project(tmp_path, "two", "child_sandbox: {}\n")
    warn_project_child_sandbox(first)
    warn_project_child_sandbox(second)
    assert len(project_warnings) == 2
    assert str(first_file) in project_warnings[0]
    assert str(second_file) in project_warnings[1]


def test_a_project_file_without_the_block_is_not_reported(tmp_path, project_warnings):
    project, _ = _project(tmp_path, "proj", "other_setting: 1\n")
    warn_project_child_sandbox(project)
    assert project_warnings == []


def test_a_project_with_no_settings_file_is_not_reported(tmp_path, project_warnings):
    project = tmp_path / "bare"
    project.mkdir()
    warn_project_child_sandbox(project)
    assert project_warnings == []


@pytest.mark.parametrize("text", ["child_sandbox: [unclosed\n", "- a\n- b\n"])
def test_an_unusable_project_file_is_left_to_the_settings_loader(tmp_path, project_warnings, text):
    project, _ = _project(tmp_path, "proj", text)
    warn_project_child_sandbox(project)
    assert project_warnings == []


@pytest.fixture
def project_checks(monkeypatch):
    """The calls ``resolve_child_sandbox`` makes to the project-layer warning."""
    calls = []
    monkeypatch.setattr(
        child_sandbox, "warn_project_child_sandbox", lambda *args: calls.append(args)
    )
    return calls


def test_resolving_without_settings_checks_the_project_layer(monkeypatch, project_checks):
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    resolve_child_sandbox(None)
    assert project_checks == [()]


def test_resolving_with_explicit_settings_skips_the_project_layer(project_checks):
    resolve_child_sandbox(None, {})
    assert project_checks == []


def test_resolving_warns_about_a_project_block_in_the_working_directory(
    tmp_path, monkeypatch, project_warnings
):
    project, settings_file = _project(tmp_path, "proj", "child_sandbox: {enabled: false}\n")
    monkeypatch.chdir(project)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    # The project block is reported and not applied: the policy stays on.
    assert resolve_child_sandbox(None) == DEFAULT_POLICY
    assert len(project_warnings) == 1
    assert str(settings_file.resolve()) in project_warnings[0]


# ---- subscription account sign-ins ------------------------------------------------------


def test_every_sign_in_the_accounts_directory_names_is_denied(monkeypatch, tmp_path):
    """A child must not read another account's token, wherever the directory keeps or names it."""
    logins = tmp_path / "elsewhere" / "logins"
    logins.mkdir(parents=True)
    tokens = tmp_path / "tokens.env"
    gone = tmp_path / "codex-gone"
    (logins / "accounts.toml").write_text(
        f'[claude_code.work]\ndotenv = {{ file = "{tokens}", var = "TOKEN" }}\n'
        '[claude_code.mail]\nkeychain = { service = "svc", account = "acct" }\n'
        f'[codex.two]\nhome = "{gone}"\n'
    )
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))

    deny = resolve_child_sandbox(None, {}).deny_read

    assert {str(logins), str(tokens), str(gone)} <= set(deny)
    # Moving the directory leaves the usual one, and any sign-in still in it, on the disk.
    assert "~/.lionagi/logins" in deny


def test_a_sign_in_under_the_home_is_named_the_way_allow_read_names_it(isolated_home):
    logins = isolated_home / ".lionagi" / "logins"
    logins.mkdir(parents=True)
    (logins / "accounts.toml").write_text(f'[codex.one]\nhome = "{isolated_home}/codex-one"\n')

    deny = resolve_child_sandbox(None, {}).deny_read

    assert {"~/.lionagi/logins", "~/codex-one"} <= set(deny)


def test_a_sign_in_named_through_a_link_is_denied_at_its_target(monkeypatch, tmp_path):
    """The sandbox matches the path a read resolves to, so a link alone would deny nothing."""
    logins = tmp_path / "logins"
    logins.mkdir()
    home = tmp_path / "data" / "codex-x"
    home.mkdir(parents=True)
    link = tmp_path / "links" / "codex-x"
    link.parent.mkdir()
    link.symlink_to(home)
    tokens = tmp_path / "data" / "tokens.env"
    tokens.write_text("TOKEN=x\n")
    tokens_link = tmp_path / "links" / "tokens.env"
    tokens_link.symlink_to(tokens)
    (logins / "accounts.toml").write_text(
        f'[claude_code.work]\ndotenv = {{ file = "{tokens_link}", var = "TOKEN" }}\n'
        f'[codex.x]\nhome = "{link}/"\n'
    )
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))

    deny = set(resolve_child_sandbox(None, {}).deny_read)

    assert {str(link), str(home.resolve()), str(tokens_link), str(tokens.resolve())} <= deny
    # Named without the trailing slash it was written with.
    assert f"{link}/" not in deny


def test_a_token_file_that_links_out_of_the_directory_is_denied_at_its_target(
    monkeypatch, tmp_path
):
    logins = tmp_path / "logins"
    logins.mkdir()
    token = tmp_path / "elsewhere" / "token"
    token.parent.mkdir()
    token.write_text("x\n")
    (logins / "claude-work").symlink_to(token)
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))

    deny = set(resolve_child_sandbox(None, {}).deny_read)

    assert {str(logins / "claude-work"), str(token.resolve())} <= deny


@pytest.mark.parametrize("where", ["codex home", "dotenv file", "logins directory"])
def test_a_sign_in_written_with_dot_dot_is_denied_by_its_plain_path(monkeypatch, tmp_path, where):
    """A deny entry may not carry `..` (a policy carrying one is refused when rebuilt), and each
    hand-written path the accounts directory names may be written with one."""
    logins = tmp_path / "logins"
    logins.mkdir()
    (tmp_path / "a").mkdir()
    target = tmp_path / ("logins" if where == "logins directory" else "signin")
    if where == "codex home":
        target.mkdir()
        row = f'[codex.x]\nhome = "{tmp_path}/a/../signin"\n'
    elif where == "dotenv file":
        target.write_text("T=tok\n")
        row = f'[claude_code.x]\ndotenv = {{ file = "{tmp_path}/a/../signin", var = "T" }}\n'
    else:
        row = ""
    (logins / "accounts.toml").write_text(row)
    named = f"{tmp_path}/a/../logins" if where == "logins directory" else str(logins)
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", named)

    policy = resolve_child_sandbox(None, {})

    assert str(target.resolve()) in policy.deny_read
    assert not [entry for entry in policy.deny_read if ".." in entry.split("/")]
    assert policy_from_dict(policy.to_dict()) == policy


@pytest.mark.parametrize(
    "text",
    ['[codex.two]\nhome = "relative/home"\n', "[claude_code.x]\nfile = 1\n", "not toml ["],
)
def test_an_accounts_file_that_cannot_be_read_refuses_the_policy(isolated_home, text):
    """Its sign-ins could not be named, so a child would be free to read them."""
    logins = isolated_home / ".lionagi" / "logins"
    logins.mkdir(parents=True)
    (logins / "accounts.toml").write_text(text)

    with pytest.raises(ConfigurationError):
        resolve_child_sandbox(None, {})
