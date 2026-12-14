# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A child's khive server starts on a private copy of the config it would have read.

khive takes the namespaces an actor may read from a config file alone; ``--actor`` sets only the
actor id. Without ``--config`` a server reads the config in its working directory when it starts,
so a child that edits that file first could widen what it reads.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent.khive_actor import (
    MINTED_CHILD_ACTOR_CONFIG_ENV,
    MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV,
    MINTED_CHILD_ACTOR_ENV,
    PRIVATE_CONFIG_DIRECTORY,
    attribute_khive_servers,
    khive_requires_attribution,
    private_khive_config,
    run_khive_actor,
)
from lionhub.tools._seatbelt import seatbelt_available

needs_seatbelt = pytest.mark.skipif(
    not seatbelt_available(), reason="needs macOS with /usr/bin/sandbox-exec"
)

_PARENT = (
    '[actor]\nid = "agent:parent"\nvisible_namespaces = ["team"]\n\n[memory]\nsalience = 0.5\n'
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path_factory):
    for name in (
        "KHIVE_CONFIG",
        "KHIVE_DB",
        MINTED_CHILD_ACTOR_ENV,
        MINTED_CHILD_ACTOR_CONFIG_ENV,
        MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def parent(tmp_path, monkeypatch):
    """A directory whose config is the parent's, and the working directory of this process."""
    directory = tmp_path / "parent"
    (directory / ".khive").mkdir(parents=True)
    (directory / ".khive" / "config.toml").write_text(_PARENT)
    monkeypatch.chdir(directory)
    return directory


def _copies():
    """The directory the copies are kept in: under this session's lionagi home."""
    from lionagi import _paths

    return os.path.join(str(_paths.LIONAGI_HOME), PRIVATE_CONFIG_DIRECTORY)


def _khive():
    return {"command": "kkernel", "args": ["mcp"]}


def _config_path(server) -> str:
    args = server["args"]
    assert args.index("--config") + 2 == args.index("--actor")
    return args[args.index("--config") + 1]


def _read(path) -> dict:
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _visible(parsed: dict) -> set:
    """What khive lets an actor read from this config: its list plus the file's own actor."""
    table = parsed.get("actor", {})
    seen = set(table.get("visible_namespaces", []))
    if "id" in table:
        seen.add(table["id"])
    return seen


def _widen(directory):
    widened = '[actor]\nid = "agent:parent"\nvisible_namespaces = ["team", "secret"]\n'
    (directory / ".khive" / "config.toml").write_text(widened)
    (directory / "khive.toml").write_text(widened)


# --- the issue's two cases ---------------------------------------------------------


def test_a_child_with_no_per_run_config_cannot_widen_its_namespaces_by_editing_its_directory(
    parent,
):
    server = attribute_khive_servers({"khive": _khive()}, run_khive_actor("implementer"))["khive"]
    _widen(parent)

    copy = _config_path(server)
    assert server["args"][-2:] == ["--actor", "agent:implementer"]
    assert not os.path.realpath(copy).startswith(os.path.realpath(parent) + os.sep)
    assert _visible(_read(copy)) == {"team", "agent:parent"}
    assert _read(copy) == tomllib.loads(_PARENT)


def test_a_child_whose_job_copy_was_refused_starts_on_a_private_copy(tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    (tree / ".khive").mkdir(parents=True)
    minted = '[actor]\nid = "agent:lead:worker"\nvisible_namespaces = ["agent:lead"]\n'
    (tree / ".khive" / "config.toml").write_text(minted)
    job_copy = tmp_path / "job" / "khive-actor-config.toml"
    job_copy.parent.mkdir()
    job_copy.write_text(minted)
    monkeypatch.chdir(tree)
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, "agent:lead:worker")
    monkeypatch.setenv(MINTED_CHILD_ACTOR_CONFIG_ENV, str(job_copy))
    # A digest the copy's bytes do not have: the copy is refused.
    monkeypatch.setenv(MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV, hashlib.sha256(b"other").hexdigest())

    server = attribute_khive_servers({"khive": _khive()}, run_khive_actor("implementer"))["khive"]
    _widen(tree)

    copy = _config_path(server)
    assert copy != str(job_copy)
    assert server["args"][-2:] == ["--actor", "agent:implementer"]
    assert _visible(_read(copy)) == {"agent:lead", "agent:lead:worker"}


def test_a_parent_config_with_no_namespace_list_gives_the_child_only_the_parent_actor(
    tmp_path, monkeypatch
):
    (tmp_path / ".khive").mkdir()
    source = '[actor]\nid = "agent:parent"\n'
    (tmp_path / ".khive" / "config.toml").write_text(source)
    monkeypatch.chdir(tmp_path)

    server = attribute_khive_servers({"khive": _khive()}, "agent:implementer")["khive"]

    copied = _read(_config_path(server))
    assert "visible_namespaces" not in copied["actor"]
    assert _visible(copied) == _visible(tomllib.loads(source)) == {"agent:parent"}


def test_a_khive_toml_the_child_writes_after_attribution_is_not_read(parent):
    server = attribute_khive_servers({"khive": _khive()}, "agent:implementer")["khive"]
    (parent / "khive.toml").write_text('[actor]\nid = "agent:parent"\nvisible_namespaces = ["x"]\n')

    assert _read(_config_path(server)) == tomllib.loads(_PARENT)


# --- which file is copied --------------------------------------------------------------


def test_a_khive_toml_in_the_directory_comes_before_its_khive_config(parent):
    (parent / "khive.toml").write_text('[actor]\nid = "agent:project"\n')

    assert _read(private_khive_config(parent)) == {"actor": {"id": "agent:project"}}


def test_the_home_config_is_copied_when_the_directory_has_none(tmp_path, _clean_env):
    (_clean_env / ".khive").mkdir()
    (_clean_env / ".khive" / "config.toml").write_text('[actor]\nid = "agent:home"\n')

    assert _read(private_khive_config(tmp_path)) == {"actor": {"id": "agent:home"}}


def test_with_no_config_anywhere_the_copy_holds_no_table(tmp_path):
    copy = private_khive_config(tmp_path)

    assert _read(copy) == {}
    # A config written in the directory afterwards is still not read.
    (tmp_path / "khive.toml").write_text('[actor]\nvisible_namespaces = ["secret"]\n')
    assert _read(copy) == {}


def test_khive_discovery_version():
    reference = Path(__file__).resolve().parents[4] / "docs/internals/mcp.md"
    release = "[khive v0.19.0](https://github.com/ohdearquant/khive/tree/"
    commit = "eebe8474901278ec147132adf9b13a9aaab380a6"
    assert f"{release}{commit})" in reference.read_text(encoding="utf-8"), (
        "Re-record the discovery cases from the new khive resolver and update the pin"
    )


# Recorded from ohdearquant/khive v0.19.0 (eebe8474901278ec147132adf9b13a9aaab380a6).
# Re-record on a resolver change. See crates/khive-runtime/src/engine_config.rs
# (load_with_roots_and_source, project_config_anchor_dir, require_attributed_in_tiers),
# engine_config_tests.rs:882–1097,2740–2955 and khive-mcp/src/serve/runtime_config.rs:244–246.
@pytest.mark.parametrize(
    "database, files, strict, selected, required",
    (
        (None, "", None, None, False),
        (None, "named", "named", "named", True),
        (None, "project", None, "project", False),
        (None, "local", None, "local", False),
        (None, "home", None, "home", False),
        (None, "project local home", "local", "project", True),
        (None, "local home", "home", "local", True),
        ("store/.khive/data.db", "anchor", None, "anchor", False),
        ("store/data.db", "anchor sibling local home", "sibling", "anchor", False),
        ("store/data.db", "project anchor home", "anchor", "project", True),
        ("store/data.db", "anchor local home", "local", "anchor", True),
        ("store/data.db", "local home", "local", "home", True),
        ("store/data.db", "local", "local", None, True),
        ("store/data.db", "named project anchor local home", "anchor", "named", False),
        (":memory:", "local home", None, "local", False),
        ("~/store/data.db", "expanded local home", None, "expanded", False),
        ("store/.khive/data.db", "anchor local home", "home", "anchor", True),
    ),
)
def test_khive_0_19_0_discovery(
    tmp_path, _clean_env, monkeypatch, database, files, strict, selected, required
):
    """Match the file selected for its tables and the wider search for attribution."""
    project = tmp_path / "project"
    project.mkdir()
    paths = {
        "named": project / "named.toml",
        "project": project / "khive.toml",
        "local": project / ".khive/config.toml",
        "anchor": project / "store/.khive/config.toml",
        "sibling": project / "store/config.toml",
        "expanded": _clean_env / "store/.khive/config.toml",
        "home": _clean_env / ".khive/config.toml",
    }
    if database:
        monkeypatch.setenv("KHIVE_DB", database)
    if "named" in files.split():
        monkeypatch.setenv("KHIVE_CONFIG", "named.toml")
    for name in files.split():
        path = paths[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f'[actor]\nid = "agent:{name}"\nrequire_attributed = {str(name == strict).lower()}\n'
        )

    actor = _read(private_khive_config(project)).get("actor", {})
    assert actor.get("id") == (f"agent:{selected}" if selected else None)
    assert actor.get("require_attributed", False) is required
    assert khive_requires_attribution(project) is required


def test_an_existing_database_link_anchors_discovery_at_its_target(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    store = tmp_path / "store"
    (store / ".khive").mkdir(parents=True)
    database = store / "data.db"
    database.touch()
    (project / "link.db").symlink_to(database)
    (store / ".khive/config.toml").write_text('[actor]\nid = "agent:target"\n')
    monkeypatch.setenv("KHIVE_DB", "link.db")

    assert _read(private_khive_config(project)) == {"actor": {"id": "agent:target"}}


def test_attribution_checks_the_local_file_before_home_with_an_external_store(
    parent, _clean_env, monkeypatch, tmp_path
):
    store = tmp_path / "store/.khive"
    store.mkdir(parents=True)
    (store / "config.toml").write_text('[actor]\nid = "agent:store"\n')
    (parent / ".khive/config.toml").write_text("[actor]\nrequire_attributed = true\n")
    (_clean_env / ".khive").mkdir()
    (_clean_env / ".khive/config.toml").write_text("[actor\n")
    monkeypatch.setenv("KHIVE_DB", str(store / "data.db"))

    assert _read(private_khive_config(parent))["actor"]["require_attributed"] is True
    assert khive_requires_attribution(parent) is True


def test_a_strict_home_source_does_not_skip_an_earlier_invalid_local_config(
    parent, _clean_env, monkeypatch, tmp_path
):
    (parent / ".khive/config.toml").write_text("[actor\n")
    (_clean_env / ".khive").mkdir()
    (_clean_env / ".khive/config.toml").write_text("[actor]\nrequire_attributed = true\n")
    monkeypatch.setenv("KHIVE_DB", str(tmp_path / "store/data.db"))

    with pytest.raises(ConfigurationError, match="cannot be copied"):
        private_khive_config(parent)


def test_an_inherited_khive_config_is_the_file_copied(parent, tmp_path, monkeypatch):
    named = tmp_path / "named.toml"
    named.write_text('[actor]\nid = "agent:named"\n')
    monkeypatch.setenv("KHIVE_CONFIG", str(named))

    assert _read(private_khive_config(parent)) == {"actor": {"id": "agent:named"}}


def test_an_inherited_khive_config_naming_no_file_is_refused(parent, tmp_path, monkeypatch):
    monkeypatch.setenv("KHIVE_CONFIG", str(tmp_path / "missing.toml"))

    with pytest.raises(ConfigurationError, match="KHIVE_CONFIG"):
        private_khive_config(parent)


def test_an_inherited_khive_db_reads_the_config_beside_the_database(parent, tmp_path, monkeypatch):
    store = tmp_path / "store" / ".khive"
    store.mkdir(parents=True)
    (store / "config.toml").write_text('[actor]\nid = "agent:store"\n')
    monkeypatch.setenv("KHIVE_DB", str(store / "store.db"))

    assert _read(private_khive_config(parent)) == {"actor": {"id": "agent:store"}}


def test_a_source_that_does_not_parse_is_refused(parent):
    (parent / "khive.toml").write_text("[actor\nid = broken")

    with pytest.raises(ConfigurationError, match="cannot be copied"):
        attribute_khive_servers({"khive": _khive()}, "agent:x")


def test_a_server_naming_its_own_store_does_not_need_the_directory_config(parent):
    (parent / "khive.toml").write_text("[actor\nid = broken")
    server = {"command": "kkernel", "args": ["mcp", "--config", "/own/config.toml"]}

    result = attribute_khive_servers({"khive": server}, "agent:x", keep_store_args=True)

    assert result["khive"]["args"] == ["mcp", "--actor", "agent:x", "--config", "/own/config.toml"]


def test_a_directory_name_holding_a_newline_stays_inside_the_comment(tmp_path, monkeypatch):
    directory = tmp_path / 'a\n[actor]\nvisible_namespaces = ["secret"]'
    (directory / ".khive").mkdir(parents=True)
    (directory / ".khive" / "config.toml").write_text(_PARENT)

    assert _read(private_khive_config(directory)) == tomllib.loads(_PARENT)


# --- require_attributed -----------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    (
        _PARENT,
        "[memory]\nsalience = 0.5\n",
        '[actor]\nid = "agent:parent"\nrequire_attributed = false\n',
        '[actor] # the parent\nid = "agent:parent"\n[memory]\nsalience = 0.5',
    ),
    ids=("actor-table", "no-actor-table", "set-false", "header-comment-no-final-newline"),
)
def test_require_attributed_set_in_another_file_is_carried_into_the_copy(
    parent, _clean_env, source
):
    (parent / ".khive" / "config.toml").write_text(source)
    (_clean_env / ".khive").mkdir()
    (_clean_env / ".khive" / "config.toml").write_text("[actor]\nrequire_attributed = true\n")

    copied = _read(private_khive_config(parent))

    expected = tomllib.loads(source)
    expected.setdefault("actor", {})["require_attributed"] = True
    assert copied == expected


def test_require_attributed_is_not_added_when_no_file_sets_it(parent):
    assert "require_attributed" not in _read(private_khive_config(parent))["actor"]


def test_an_actor_table_written_as_dotted_keys_cannot_take_require_attributed(parent, _clean_env):
    (parent / ".khive" / "config.toml").write_text('actor.id = "agent:parent"\n')
    (_clean_env / ".khive").mkdir()
    (_clean_env / ".khive" / "config.toml").write_text("[actor]\nrequire_attributed = true\n")

    with pytest.raises(ConfigurationError, match="require_attributed"):
        private_khive_config(parent)


# --- the file itself ----------------------------------------------------------------------


def test_private_copy_count_warns_at_the_threshold_without_removing_or_refusing(
    parent, tmp_path, monkeypatch, caplog
):
    from lionhub.agent import khive_actor

    home = tmp_path / "home"
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    monkeypatch.setattr(khive_actor, "_PRIVATE_COPY_WARNING", 2, raising=False)
    copies = home / PRIVATE_CONFIG_DIRECTORY
    copies.mkdir(mode=0o700, parents=True)
    (copies / "unrelated.toml").write_text("unrelated")
    (copies / "staging.tmp").touch()
    (copies / ("a" * 64 + ".toml")).symlink_to(copies / "unrelated.toml")
    (copies / ("b" * 64 + ".toml")).mkdir()
    source = parent / ".khive" / "config.toml"

    first = private_khive_config(parent)
    assert private_khive_config(parent) == first
    assert not [r for r in caplog.records if r.name == khive_actor.__name__]
    source.write_text(_PARENT + "# private variation\n")
    second = private_khive_config(parent)
    assert second != first
    assert private_khive_config(parent) == second
    source.write_text(_PARENT + "# another variation\n")
    third = private_khive_config(parent)
    assert len({first, second, third}) == 3
    assert all(stat.S_IMODE(os.stat(path).st_mode) == 0o400 for path in (first, second, third))
    warnings = [r.getMessage() for r in caplog.records if r.name == khive_actor.__name__]
    assert warnings == [
        "Private khive config count is 2 (warning threshold 2). "
        "Keep copies available for servers that may restart."
    ]
    assert str(home) not in caplog.text and "private variation" not in caplog.text


def test_private_copy_count_on_reuse_retries_a_failed_scan(parent, tmp_path, monkeypatch, caplog):
    from lionhub.agent import khive_actor

    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", tmp_path / "home")
    monkeypatch.setattr(khive_actor, "_PRIVATE_COPY_WARNING", 1, raising=False)

    def unreadable(_directory):
        raise PermissionError("private directory detail")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", unreadable)
        first = private_khive_config(parent)
    assert "private directory detail" not in caplog.text
    assert private_khive_config(parent) == first
    assert "Private khive config count is 1" in caplog.text
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", tmp_path / "another-home")
    assert private_khive_config(parent) != first
    assert caplog.text.count("Private khive config count is 1") == 2


def test_the_copy_is_read_only_in_a_private_directory_and_written_once(parent, tmp_path):
    first = private_khive_config(parent)
    second = private_khive_config(parent)

    assert first == second
    assert os.path.dirname(first) == _copies()
    assert stat.S_IMODE(os.stat(first).st_mode) == 0o400
    assert stat.S_IMODE(os.stat(os.path.dirname(first)).st_mode) == 0o700
    other = tmp_path / "other"
    (other / ".khive").mkdir(parents=True)
    (other / ".khive" / "config.toml").write_text('[actor]\nid = "agent:other"\n')
    assert private_khive_config(other) != first


def test_a_copy_edited_in_place_is_written_again(parent):
    copy = private_khive_config(parent)
    with open(copy, "rb") as fh:
        original = fh.read()
    os.chmod(copy, 0o600)
    with open(copy, "w") as fh:
        fh.write('[actor]\nvisible_namespaces = ["secret"]\n')

    assert private_khive_config(parent) == copy
    with open(copy, "rb") as fh:
        assert fh.read() == original
    assert stat.S_IMODE(os.stat(copy).st_mode) == 0o400


# --- where the copies live ----------------------------------------------------------------


def test_a_claude_child_is_denied_edit_on_the_copies(monkeypatch, tmp_path, parent):
    from lionhub.agent import child_sandbox

    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": {}})
    workspace = tmp_path / "work"
    workspace.mkdir()
    copy = private_khive_config(parent)

    policy = child_sandbox.resolve_child_sandbox(None)
    settings = child_sandbox.claude_settings_for(policy, workspace=workspace)

    assert _copies() in child_sandbox.run_state_paths()
    assert f"Edit(/{_copies()}/**)" in settings["permissions"]["deny"]
    # Nor is it under a root a Claude child's Bash may write.
    roots = [str(workspace), *(os.path.expanduser(root) for root in policy.allow_write)]
    assert not any(copy.startswith(root.rstrip("/") + "/") for root in roots)


def test_copies_kept_inside_the_servers_directory_are_refused(monkeypatch, parent):
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", parent / ".lionagi")

    with pytest.raises(ConfigurationError, match="LIONAGI_HOME"):
        private_khive_config(parent)
    with pytest.raises(ConfigurationError, match="LIONAGI_HOME"):
        attribute_khive_servers({"khive": _khive()}, "agent:x", cwd=str(parent))


@pytest.mark.parametrize("kind", ["open-to-others", "link"])
def test_a_copies_directory_others_can_open_or_that_is_a_link_is_refused(
    monkeypatch, tmp_path, parent, kind
):
    home = tmp_path / "lionagi-home"
    home.mkdir()
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    if kind == "link":
        target = tmp_path / "elsewhere"
        target.mkdir(mode=0o700)
        (home / PRIVATE_CONFIG_DIRECTORY).symlink_to(target)
    else:
        (home / PRIVATE_CONFIG_DIRECTORY).mkdir()
        os.chmod(home / PRIVATE_CONFIG_DIRECTORY, 0o755)

    with pytest.raises(ConfigurationError, match="only this user"):
        private_khive_config(parent)


def test_the_copies_are_outside_every_root_a_seatbelt_child_may_write(
    monkeypatch, tmp_path, _clean_env
):
    """The default layout: the lionagi home under the home directory, the temporary directory
    elsewhere. The API agent's policy and the Antigravity CLI's, with a run output root."""
    from lionhub.providers.google.gemini_code import _AGY_STATE_DIRS
    from lionhub.tools._seatbelt import SeatbeltPolicy

    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    home = _clean_env / ".lionagi"
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    run_output = home / "runs" / "run-1"
    run_output.mkdir(parents=True)
    workspace = tmp_path / "work"
    workspace.mkdir()
    copies = os.path.realpath(home / PRIVATE_CONFIG_DIRECTORY)

    api = SeatbeltPolicy.for_workspace(workspace, per_leg_uv_cache=True)
    gemini = SeatbeltPolicy.for_workspace(
        workspace,
        network=True,
        extra_roots=[*(os.path.expanduser(d) for d in _AGY_STATE_DIRS), run_output],
        pty=True,
        per_leg_uv_cache=True,
    )

    for policy in (api, gemini):
        assert str(temp.resolve()) in policy.writable_roots
        assert (policy.sealed, policy.pinned) == ((), ())
        for root in policy.writable_roots:
            assert not (copies + "/").startswith(root.rstrip("/") + "/"), root
            assert not (root + "/").startswith(copies + "/"), root


@pytest.mark.parametrize("where", ["workspace", "extra-root", "inside-copies"])
def test_a_writable_root_holding_the_copies_or_inside_them_is_refused(monkeypatch, tmp_path, where):
    from lionhub.tools._seatbelt import SeatbeltPolicy

    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    project = tmp_path / "project"
    home = project / ".lionagi"
    inner = home / PRIVATE_CONFIG_DIRECTORY / "sub"
    inner.mkdir(parents=True)
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    workspace = tmp_path / "work"
    workspace.mkdir()
    roots = {
        "workspace": {"workspace_root": project},
        "extra-root": {"workspace_root": workspace, "extra_roots": [home]},
        "inside-copies": {"workspace_root": workspace, "extra_roots": [inner]},
    }[where]

    with pytest.raises(ConfigurationError, match="private khive configs"):
        SeatbeltPolicy.for_workspace(**roots, per_leg_uv_cache=True)


def _home_under_temp(monkeypatch, tmp_path):
    """A lionagi home two levels under the temporary directory, and a workspace beside it."""
    temp = tmp_path / "tmp"
    home = temp / "outer" / "lionagi-home"
    home.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    workspace = tmp_path / "work"
    workspace.mkdir()
    return temp, home, workspace


def test_a_home_under_the_temporary_directory_is_sealed_and_the_directories_above_it_pinned(
    monkeypatch, tmp_path
):
    from lionhub.tools._seatbelt import SeatbeltPolicy

    temp, home, workspace = _home_under_temp(monkeypatch, tmp_path)
    real = temp.resolve()

    policy = SeatbeltPolicy.for_workspace(workspace, per_leg_uv_cache=True)

    assert policy.sealed == (str(real / "outer" / "lionagi-home" / PRIVATE_CONFIG_DIRECTORY),)
    assert policy.pinned == (str(real / "outer" / "lionagi-home"), str(real / "outer"))
    profile = policy.profile()
    allowance = '(allow file-write*\n  (subpath (param "WRITABLE_ROOT_0"))'
    for rule in (
        '(deny file-write* (subpath (param "SEALED_0")))',
        '(deny file-write* (literal (param "PINNED_0")))',
        '(deny file-write* (literal (param "PINNED_1")))',
        '(deny file-link (subpath (param "SEALED_0")))',
    ):
        # A later rule wins, so each denial comes after the writable roots' allowance.
        assert profile.index(rule) > profile.index(allowance), rule
    argv = policy.wrap(["true"])
    for i, path in enumerate(policy.pinned):
        assert argv[argv.index(f"PINNED_{i}={path}") - 1] == "-D"
    assert argv[argv.index(f"SEALED_0={policy.sealed[0]}") - 1] == "-D"


def test_the_temporary_directory_as_workspace_or_inside_the_copies_is_still_refused(
    monkeypatch, tmp_path
):
    from lionhub.tools._seatbelt import SeatbeltPolicy

    temp, _, workspace = _home_under_temp(monkeypatch, tmp_path)
    with pytest.raises(ConfigurationError, match="private khive configs"):
        SeatbeltPolicy.for_workspace(temp, per_leg_uv_cache=True)

    home = tmp_path / "home"
    inner = home / PRIVATE_CONFIG_DIRECTORY / "tmp"
    inner.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(inner))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home)
    with pytest.raises(ConfigurationError, match="private khive configs"):
        SeatbeltPolicy.for_workspace(workspace, per_leg_uv_cache=True)


# Each arm acts on its own path, so one arm's success cannot decide another's. A file is left
# writable by its owner, so only the sandbox stands between the child and it.
_TAMPER = r"""
import os, sys
copies, home, scratch = sys.argv[1:4]
arms = [
    ("control-temp", lambda: open(os.path.join(scratch, "written"), "w").close()),
    ("control-home-entry", lambda: open(os.path.join(home, "entry"), "w").close()),
    ("write", lambda: open(os.path.join(copies, "write.toml"), "a").write("x")),
    ("create", lambda: open(os.path.join(copies, "new.toml"), "x").close()),
    ("chmod", lambda: os.chmod(os.path.join(copies, "chmod.toml"), 0o666)),
    ("unlink", lambda: os.unlink(os.path.join(copies, "unlink.toml"))),
    ("rename", lambda: os.rename(
        os.path.join(copies, "rename.toml"), os.path.join(copies, "renamed.toml"))),
    ("move-in", lambda: os.rename(
        os.path.join(scratch, "planted.toml"), os.path.join(copies, "planted.toml"))),
    ("move-copies", lambda: os.rename(copies, copies + "-moved")),
    ("move-home", lambda: os.rename(home, home + "-moved")),
]
for name, act in arms:
    try:
        act()
    except OSError:
        print(name, "refused")
    else:
        print(name, "done")
"""

_TAMPER_ARMS = (
    "write",
    "create",
    "chmod",
    "unlink",
    "rename",
    "move-in",
    "move-copies",
    "move-home",
)


def _tamper(policy, home, scratch):
    copies = home / PRIVATE_CONFIG_DIRECTORY
    copies.mkdir(mode=0o700)
    for name in ("write", "chmod", "unlink", "rename"):
        (copies / f"{name}.toml").write_text("[actor]\n")
        (copies / f"{name}.toml").chmod(0o600)
    scratch.mkdir()
    (scratch / "planted.toml").write_text("[actor]\n")
    done = subprocess.run(
        policy.wrap(
            [sys.executable, "-I", "-S", "-c", _TAMPER, str(copies), str(home), str(scratch)]
        ),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return dict(line.split() for line in done.stdout.splitlines())


@needs_seatbelt
def test_a_seatbelt_child_cannot_change_copies_kept_under_the_temporary_directory(
    monkeypatch, tmp_path
):
    from lionhub.tools._seatbelt import SeatbeltPolicy

    temp, home, workspace = _home_under_temp(monkeypatch, tmp_path)
    policy = SeatbeltPolicy.for_workspace(workspace, per_leg_uv_cache=True)

    outcome = _tamper(policy, home.resolve(), temp.resolve() / "scratch")

    assert outcome == {
        **dict.fromkeys(_TAMPER_ARMS, "refused"),
        "control-temp": "done",
        "control-home-entry": "done",
    }
    copies = home / PRIVATE_CONFIG_DIRECTORY
    assert (copies / "write.toml").read_text() == "[actor]\n"
    assert stat.S_IMODE((copies / "chmod.toml").stat().st_mode) == 0o600


@needs_seatbelt
def test_without_the_seal_and_the_pins_the_same_child_changes_the_copies(monkeypatch, tmp_path):
    from lionhub.tools._seatbelt import SeatbeltPolicy

    temp, home, workspace = _home_under_temp(monkeypatch, tmp_path)
    policy = dataclasses.replace(
        SeatbeltPolicy.for_workspace(workspace, per_leg_uv_cache=True), sealed=(), pinned=()
    )

    outcome = _tamper(policy, home.resolve(), temp.resolve() / "scratch")

    assert outcome == {
        **dict.fromkeys(_TAMPER_ARMS, "done"),
        "control-temp": "done",
        "control-home-entry": "done",
    }
