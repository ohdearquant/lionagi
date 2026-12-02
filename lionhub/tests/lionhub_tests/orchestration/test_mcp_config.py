# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""MCP configuration discovery, refusal, and snapshot interpretation."""

from __future__ import annotations

import json

import pytest

from lionagi import _paths
from lionhub.orchestration.mcp_config import (
    SNAPSHOT_SEARCHED_FROM_KEY,
    SNAPSHOT_SOURCE_KEY,
    McpConfigError,
    discover_mcp_config,
    resolve_spawn_mcp_servers,
)
from tests._mcp_config_test_support import SERVERS, _write_config


def test_discovery_walks_up_from_the_launch_directory(tmp_path):
    _write_config(tmp_path)
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    assert discover_mcp_config(deep) == tmp_path / ".mcp.json"


def test_account_home_bare_config_is_not_discovered(tmp_path, monkeypatch):
    account_home = tmp_path / "acct"
    launch_dir = account_home / "work" / "repo"
    launch_dir.mkdir(parents=True)
    safe_home = tmp_path / "safe"
    safe_home.mkdir()
    _write_config(account_home, {"bare": {"command": "bare"}})
    monkeypatch.setattr(_paths, "_account_home", lambda: account_home)
    monkeypatch.setenv("HOME", str(safe_home))
    monkeypatch.setenv("LIONAGI_HOME", str(safe_home / ".lionagi"))

    resolution = resolve_spawn_mcp_servers(launch_dir=launch_dir)

    assert resolution.servers is None
    assert resolution.reason == "no_mcp_config_found"
    assert resolution.source is None


def test_servers_are_read_from_the_launch_dir_not_the_target_cwd(tmp_path):
    """The defect this exists for: a leg pointed at a checkout keeps the
    submitting directory's servers instead of finding none of its own."""
    caller = tmp_path / "caller"
    checkout = tmp_path / "checkout"
    caller.mkdir()
    checkout.mkdir()
    _write_config(caller)

    assert discover_mcp_config(checkout) is None
    resolution = resolve_spawn_mcp_servers(launch_dir=caller)
    assert resolution.servers == SERVERS
    assert resolution.source == caller / ".mcp.json"


def test_no_config_reports_a_reason_rather_than_an_empty_result(tmp_path):
    """Nothing-configured must stay distinguishable from configured-and-unusable;
    collapsing them is what made the original loss silent."""
    resolution = resolve_spawn_mcp_servers(launch_dir=tmp_path)
    assert resolution.servers is None
    assert resolution.reason == "no_mcp_config_found"
    assert not resolution.ok


def test_disabled_is_a_choice_and_carries_no_reason(tmp_path):
    _write_config(tmp_path)
    resolution = resolve_spawn_mcp_servers(launch_dir=tmp_path, disabled=True)
    assert resolution.servers is None
    assert resolution.reason is None


def test_unusable_discovered_config_reports_why(tmp_path):
    (tmp_path / ".mcp.json").write_text("{not json")
    resolution = resolve_spawn_mcp_servers(launch_dir=tmp_path)
    assert resolution.servers is None
    assert resolution.reason.startswith("mcp_config_unusable:")


def test_explicit_config_that_cannot_be_used_is_an_error(tmp_path):
    """A caller who named a file is not asking for a silent fallback."""
    with pytest.raises(McpConfigError, match="--mcp-config"):
        resolve_spawn_mcp_servers(str(tmp_path / "absent.json"), launch_dir=tmp_path)


def test_explicit_config_wins_over_discovery(tmp_path):
    _write_config(tmp_path, {"discovered": {"command": "x"}})
    named = tmp_path / "named.json"
    named.write_text(json.dumps({"mcpServers": SERVERS}))
    resolution = resolve_spawn_mcp_servers(str(named), launch_dir=tmp_path)
    assert resolution.servers == SERVERS


def test_snapshot_keeps_the_discovered_source_and_is_not_explicit(tmp_path):
    source = _write_config(tmp_path)
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"mcpServers": SERVERS, SNAPSHOT_SOURCE_KEY: str(source)}))

    resolution = resolve_spawn_mcp_servers(submit_snapshot=snapshot, launch_dir=tmp_path)

    assert resolution.servers == SERVERS
    assert resolution.source == source
    assert resolution.explicit is False


def test_a_snapshot_without_its_search_directory_reports_the_launch_directory(tmp_path):
    """A snapshot written before the search directory was recorded still resolves."""
    source = _write_config(tmp_path)
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"mcpServers": SERVERS, SNAPSHOT_SOURCE_KEY: str(source)}))

    resolution = resolve_spawn_mcp_servers(submit_snapshot=snapshot, launch_dir=tmp_path / ".")

    assert resolution.searched_from == tmp_path.resolve()


@pytest.mark.parametrize("key", [SNAPSHOT_SOURCE_KEY, SNAPSHOT_SEARCHED_FROM_KEY])
@pytest.mark.parametrize(
    "value", [None, 5, ["x"], "", "rel/.mcp.json"], ids=["null", "int", "list", "empty", "relative"]
)
def test_a_snapshot_path_that_is_not_absolute_makes_the_file_unusable(tmp_path, key, value):
    document = {
        "mcpServers": SERVERS,
        SNAPSHOT_SOURCE_KEY: str(tmp_path / ".mcp.json"),
        SNAPSHOT_SEARCHED_FROM_KEY: str(tmp_path),
    }
    document[key] = value
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(document))

    with pytest.raises(McpConfigError, match=f"{key}.*must be an absolute path"):
        resolve_spawn_mcp_servers(submit_snapshot=snapshot, launch_dir=tmp_path)


def test_config_without_servers_key_is_unusable_not_empty(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"other": {}}))
    resolution = resolve_spawn_mcp_servers(launch_dir=tmp_path)
    assert resolution.reason.startswith("mcp_config_unusable:")


def test_explicit_file_stays_explicit_even_with_snapshot_marker(tmp_path):
    path = tmp_path / "named.json"
    path.write_text(
        json.dumps({"mcpServers": SERVERS, SNAPSHOT_SOURCE_KEY: str(tmp_path / "source")})
    )
    resolution = resolve_spawn_mcp_servers(path, launch_dir=tmp_path)
    assert resolution.explicit is True
    assert resolution.source == path


def test_submit_snapshot_is_suppressed_when_disabled_without_read(tmp_path):
    resolution = resolve_spawn_mcp_servers(
        launch_dir=tmp_path, submit_snapshot=tmp_path / "missing", disabled=True
    )
    assert resolution.servers is None


def test_named_and_submit_snapshot_cannot_both_be_given(tmp_path):
    with pytest.raises(McpConfigError, match="cannot be combined"):
        resolve_spawn_mcp_servers("named", submit_snapshot="other", launch_dir=tmp_path)


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_mcp_config_read_refuses_non_standard_json_constants(tmp_path, token):
    """The three tokens cannot enter the resolved server map at all.

    ``json.loads`` accepts them by default — they are a Python extension, not
    JSON — so a config carrying one would otherwise resolve to a Python float and
    be re-emitted into the snapshot the child is handed. The refusal names the
    file an operator wrote, and happens before anything is spawned.
    """
    (tmp_path / ".mcp.json").write_text(
        f'{{"mcpServers": {{"x": {{"command": "y", "timeout": {token}}}}}}}'
    )

    resolution = resolve_spawn_mcp_servers(launch_dir=tmp_path)
    assert resolution.servers is None
    assert resolution.reason.startswith("mcp_config_unusable:")
    assert token in resolution.reason

    with pytest.raises(McpConfigError, match="not valid JSON"):
        resolve_spawn_mcp_servers(tmp_path / ".mcp.json", launch_dir=tmp_path)

    # Control: the same config with a finite timeout resolves and keeps its value.
    (tmp_path / ".mcp.json").write_text(
        '{"mcpServers": {"x": {"command": "y", "timeout": 1.5, "retries": null}}}'
    )
    ok = resolve_spawn_mcp_servers(launch_dir=tmp_path)
    assert ok.servers == {"x": {"command": "y", "timeout": 1.5, "retries": None}}


@pytest.mark.parametrize(
    ("origin", "path_kind", "disabled", "has_other", "valid"),
    [
        ("explicit", "absolute", False, False, True),
        ("submit_snapshot", "absolute", False, False, True),
        ("explicit", "relative", False, False, False),
        ("submit_snapshot", "blank", False, False, False),
        ("explicit", "absent", False, False, False),
        ("submit_snapshot", "integer", False, False, False),
        ("explicit", "absolute", False, True, False),
        ("submit_snapshot", "absolute", False, True, False),
        ("explicit", "absolute", True, False, False),
        ("explicit", "absolute", None, False, False),
        ("submit_snapshot", "absolute", 0, False, False),
        ("submit_snapshot", "absolute", "false", False, False),
        (None, "absolute", False, False, False),
        ("unknown", "absolute", False, False, False),
    ],
)
def test_recorded_file_choice(origin, path_kind, disabled, has_other, valid, tmp_path):
    from lionhub.orchestration.mcp_config import _valid_recorded_mcp_origin

    paths = {
        "absolute": str(tmp_path / "choice.json"),
        "relative": "choice.json",
        "blank": "  ",
        "absent": None,
        "integer": 3,
    }
    second = str(tmp_path / "other.json") if has_other else None
    assert (
        _valid_recorded_mcp_origin(origin, paths[path_kind], disabled, other_path=second) is valid
    )
