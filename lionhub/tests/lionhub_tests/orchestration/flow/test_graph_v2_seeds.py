# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A version 2 graph's flow node seeds: listed once at submit and bounded (H6, H10 group 10)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lionhub.orchestration.flow import workspace_files
from lionhub.orchestration.flow.graph import (
    FlowGraphError,
    check_graph,
    check_graph_seeds,
    load_graph,
)
from lionhub.orchestration.flow.workspace_files import list_seed, seed_listing_record

from .test_graph_v2_commands import _Host
from .test_graph_v2_commands import host as host  # noqa: F401 -- fixture


def _agent(node_id: str, needs: list[str] | None = None) -> dict:
    return {"id": node_id, "agent": "worker", "prompt": f"do {node_id}", "needs": needs or []}


def _write(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document))
    return path


def _seed(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    (seed / "sub").mkdir(parents=True)
    (seed / "a.txt").write_bytes(b"0123456789")
    (seed / "sub" / "b.txt").write_bytes(b"0123456")
    return seed


def _graph(tmp_path: Path, seed, items: int = 1) -> Path:
    child = _write(tmp_path / "child.json", {"version": 2, "output": "w", "nodes": [_agent("w")]})
    flow = {"id": "F", "needs": [], "flow": str(child), "seed": seed}
    if items > 1:
        flow["items"] = [{"id": f"i{n}", "needs": []} for n in range(items)]
    return _write(tmp_path / "graph.json", {"version": 2, "nodes": [_agent("a"), flow]})


def _check(host: _Host, path: Path):
    source = load_graph(str(path))
    check_graph(source, cwd=host.project)
    return check_graph_seeds(source)


def _refusal(host: _Host, path: Path) -> FlowGraphError:
    with pytest.raises(FlowGraphError) as caught:
        _check(host, path)
    return caught.value


def _limit(host: _Host, value) -> None:
    host.settings.write_text(json.dumps({"max_seed_total_bytes": value}))


def test_a_seed_is_listed_once_and_its_digest_rides_the_flow_nodes_plan_entry(tmp_path, host):
    seed = _seed(tmp_path)
    walks: list[str] = []
    real = workspace_files.list_seed

    def counted(path):
        walks.append(path)
        return real(path)

    host.settings.write_text("{}")
    path = _graph(tmp_path, str(seed), items=3)
    source = load_graph(str(path))
    check_graph(source, cwd=host.project)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(workspace_files, "list_seed", counted)
        checked = check_graph_seeds(source)

    assert walks == [str(seed)]
    assert checked.seeds == {"F": list_seed(str(seed))}
    entries = dict(zip(checked.plan()[1], checked.node_entries(), strict=True))
    # The plan entry names the listing by its path and digest; the run keeps the listing.
    assert entries["F"]["controller"]["seed"] == seed_listing_record(list_seed(str(seed)))
    assert "files" not in json.dumps(entries["F"])
    # A file without the seed's node has no listing, and the plan entry of a node of an item
    # carries none.
    assert "seed" not in json.dumps(entries["F/i0/w"])


def test_a_graph_without_a_seed_is_returned_unchanged(tmp_path, host):
    path = _write(tmp_path / "graph.json", {"version": 2, "nodes": [_agent("a")]})
    source = load_graph(str(path))
    check_graph(source, cwd=host.project)
    # The settings are never read for a graph without a seed.
    _limit(host, "not a number")

    assert check_graph_seeds(source) is source


@pytest.mark.parametrize("seed", ["relative/seed", 7, ""])
def test_a_seed_that_is_not_an_absolute_path_is_refused_when_the_graph_loads(tmp_path, seed):
    with pytest.raises(FlowGraphError) as caught:
        load_graph(str(_graph(tmp_path, seed)))

    assert caught.value.rule == "seed"


def test_a_seed_holding_a_link_is_refused_naming_the_flow_node(tmp_path, host):
    seed = _seed(tmp_path)
    (seed / "sub" / "link").symlink_to(seed / "a.txt")
    host.settings.write_text("{}")

    refusal = _refusal(host, _graph(tmp_path, str(seed)))

    assert refusal.rule == "seed-entry"
    assert "node 'F'" in str(refusal) and "'sub/link'" in str(refusal)


def test_a_missing_seed_is_refused(tmp_path, host):
    host.settings.write_text("{}")

    assert _refusal(host, _graph(tmp_path, str(tmp_path / "absent"))).rule == "seed"


def test_a_seed_times_its_item_workspaces_past_the_setting_is_refused_showing_the_product(
    tmp_path, host
):
    seed = _seed(tmp_path)
    _limit(host, 40)

    refusal = _refusal(host, _graph(tmp_path, str(seed), items=3))

    assert refusal.rule == "seed-total"
    assert "17 * 3 = 51 bytes, more than max_seed_total_bytes 40" in str(refusal)
    assert _check(host, _graph(tmp_path, str(seed), items=2)).seeds["F"]["bytes"] == 17
    # A product equal to the setting is not past it.
    _limit(host, 34)
    assert _check(host, _graph(tmp_path, str(seed), items=2)).seeds["F"]["bytes"] == 17


def test_the_default_limit_holds_when_the_setting_is_absent(tmp_path, host, monkeypatch):
    seed = _seed(tmp_path)
    host.settings.write_text("{}")
    monkeypatch.setattr("lionhub.orchestration.flow.graph.DEFAULT_MAX_SEED_TOTAL_BYTES", 33)

    assert _refusal(host, _graph(tmp_path, str(seed), items=2)).rule == "seed-total"


@pytest.mark.parametrize("value", [0, -1, "8GiB", 1.5, True])
def test_a_limit_that_is_not_a_positive_integer_is_refused(tmp_path, host, value):
    _limit(host, value)

    refusal = _refusal(host, _graph(tmp_path, str(_seed(tmp_path))))

    assert refusal.rule == "seed-settings"
    assert str(host.settings) in str(refusal)


def test_a_settings_file_that_is_not_a_mapping_is_refused(tmp_path, host):
    host.settings.write_text("[1]")

    refusal = _refusal(host, _graph(tmp_path, str(_seed(tmp_path))))

    assert (refusal.rule, "does not hold a mapping" in str(refusal)) == ("seed-settings", True)
