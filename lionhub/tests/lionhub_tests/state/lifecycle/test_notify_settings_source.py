# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Which file a terminal callback comes from, and how far the project-settings search reaches.

ADR-0095, the amendment that names the file behind a terminal callback and bounds the
project search. A `# Verify` comment names the verify items of the tests below it.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import os
import subprocess

import pytest
import yaml

from lionagi._errors import ConfigurationError
from lionagi._settings import (
    _merge_settings_layers,
    _settings_layers,
    find_project_settings_file,
    load_project_settings_layer,
    load_settings,
)
from lionagi.libs.nested import deep_merge
from lionhub.serve.cli.doctor import add_doctor_subparser, run_doctor
from lionhub.serve.mcp import _notify_hook
from lionhub.state.lifecycle.notify_settings import (
    explain_notify_settings,
    resolve_notify_config,
)

MARKER = "/usr/local/bin/marker-notify"
FARTHER = "/usr/local/bin/farther-notify"


def _notifier(program: str) -> dict:
    return {"notify": {"on_terminal": {"adapter": {"kind": "exec", "argv": [program, "{run_id}"]}}}}


def _write(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _settings_file(directory):
    return directory / ".lionagi" / "settings.yaml"


def _repo(directory):
    """Mark *directory* as a repository root, where the default project search stops."""
    (directory / ".git").mkdir(parents=True, exist_ok=True)


def _home_in(directory, monkeypatch):
    """Point HOME and LIONAGI_HOME into *directory*; return the global settings file."""
    home = directory / "home"
    (home / ".lionagi").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    return home / ".lionagi" / "settings.yaml"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A resolved scratch directory holding HOME and LIONAGI_HOME, with nothing configured."""
    base = tmp_path.resolve()
    _home_in(base, monkeypatch)
    for name in (
        "LIONAGI_PROJECT_SEARCH_ROOT",
        "LIONAGI_MCP_NOTIFY_COMMAND",
        "LIONAGI_DIR_TRUST_GATE",
    ):
        monkeypatch.delenv(name, raising=False)
    return base


def _argv(resolution):
    return None if resolution.handler is None else resolution.handler.argv


def _fires(directory, program: str) -> bool:
    """Whether the CLI handler or the MCP server's terminal hook would run *program*."""
    cli = _argv(resolve_notify_config(project_dir=str(directory)))
    mcp, _reason = _notify_hook._resolve_command(None, cwd=str(directory))
    return any(argv is not None and argv[0] == program for argv in (cli, mcp))


def _doctor(directory) -> int:
    parser = argparse.ArgumentParser()
    add_doctor_subparser(parser.add_subparsers(required=True))
    args = parser.parse_args(["doctor", "--notify-settings", "--project-dir", str(directory)])
    return run_doctor(args)


# Verify 1 and 2


def test_a_search_root_keeps_a_parent_folders_callback_from_a_scratch_run(box, monkeypatch):
    parent = box / "parent"
    _write(_settings_file(parent), _notifier(MARKER))
    scratch = parent / "plain"
    work = scratch / "work"
    work.mkdir(parents=True)
    _home_in(scratch, monkeypatch)
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(scratch))

    assert not _fires(work, MARKER)
    report = explain_notify_settings(work)
    assert report.error is None
    assert report.project_file is None
    assert report.search_root == str(scratch)
    assert report.inside_search_root is True
    assert report.on_terminal is None
    assert not any("unbounded" in note for note in report.notes)


def test_without_a_search_root_the_repositorys_callback_reaches_the_run(box, monkeypatch, capsys):
    parent = box / "parent"
    _write(_settings_file(parent), _notifier(MARKER))
    _repo(parent)
    scratch = parent / "plain"
    work = scratch / "work"
    work.mkdir(parents=True)
    _home_in(scratch, monkeypatch)

    assert _fires(work, MARKER)
    report = explain_notify_settings(work)
    assert report.project_file == str(_settings_file(parent))
    assert report.sources
    assert {source.file for source in report.sources} == {str(_settings_file(parent))}
    assert any(f"stops at {parent}:" in note for note in report.notes)
    assert not any("unbounded" in note for note in report.notes)
    assert _doctor(work) == 0
    assert f"stops at {parent}:" in capsys.readouterr().out


# Verify 12


@pytest.mark.parametrize("relative", [".", os.path.join("a", "b")])
def test_a_relative_run_directory_reaches_the_working_directorys_parents(
    box, monkeypatch, capsys, relative
):
    parent = box / "parent"
    _write(_settings_file(parent), _notifier(MARKER))
    _repo(parent)
    child = parent / "child"
    (child / "a" / "b").mkdir(parents=True)
    monkeypatch.chdir(child)

    report = explain_notify_settings(relative)
    assert report.error is None
    assert report.project_file == str(_settings_file(parent))
    assert report.on_terminal["adapter"]["argv"] == [MARKER, "{run_id}"]
    # A run given the same relative directory reads the same file.
    assert load_settings(project_dir=relative)["notify"]["on_terminal"] == report.on_terminal
    assert _doctor(relative) == 0
    assert f"project settings: {_settings_file(parent)}" in capsys.readouterr().out


# Verify 11


def test_in_the_isolated_mode_the_global_file_is_not_read_again_as_the_project_layer(
    box, monkeypatch
):
    scratch = box / "scratch"
    work = scratch / "work"
    work.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(scratch))
    monkeypatch.setenv("LIONAGI_HOME", str(scratch / ".lionagi"))
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(scratch))
    global_file = _settings_file(scratch)
    _write(global_file, _notifier(MARKER))

    assert find_project_settings_file(work) is None
    assert [path for path, _layer in _settings_layers(work, include_project=True)] == [global_file]
    assert load_settings(work)["notify"]["on_terminal"]["adapter"]["argv"] == [
        MARKER,
        "{run_id}",
    ]
    assert list(_argv(resolve_notify_config(project_dir=str(work)))) == [MARKER, "{run_id}"]
    mcp, _reason = _notify_hook._resolve_command(None, cwd=str(work))
    assert list(mcp) == [MARKER, "{run_id}"]
    report = explain_notify_settings(work)
    assert report.error is None
    assert report.project_file is None
    assert {source.file for source in report.sources} == {str(global_file)}


def test_the_global_file_reached_through_a_link_to_its_home_still_ends_the_search(box, monkeypatch):
    scratch = box / "scratch"
    work = scratch / "work"
    work.mkdir(parents=True)
    (box / "elsewhere").symlink_to(scratch, target_is_directory=True)
    monkeypatch.setenv("HOME", str(scratch))
    monkeypatch.setenv("LIONAGI_HOME", str(box / "elsewhere" / ".lionagi"))
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(scratch))
    _write(_settings_file(scratch), _notifier(MARKER))

    assert find_project_settings_file(work) is None
    assert load_settings(work)["notify"]["on_terminal"]["adapter"]["argv"] == [
        MARKER,
        "{run_id}",
    ]


def test_a_project_file_that_is_not_the_global_one_is_still_read_in_the_isolated_mode(
    box, monkeypatch
):
    scratch = box / "scratch"
    project = scratch / "project"
    work = project / "work"
    work.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(scratch))
    monkeypatch.setenv("LIONAGI_HOME", str(scratch / ".lionagi"))
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(scratch))
    _write(_settings_file(scratch), _notifier(FARTHER))
    _write(_settings_file(project), _notifier(MARKER))

    assert find_project_settings_file(work) == _settings_file(project)
    assert load_settings(work)["notify"]["on_terminal"]["adapter"]["argv"] == [
        FARTHER,
        "{run_id}",
        MARKER,
        "{run_id}",
    ]


# Verify 3 and 4


def test_a_settings_file_at_the_search_root_itself_is_read(box, monkeypatch):
    root = box / "root"
    _write(_settings_file(root), _notifier(MARKER))
    work = root / "a" / "b"
    work.mkdir(parents=True)
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(root))

    assert find_project_settings_file(work) == _settings_file(root)
    assert _fires(work, MARKER)


def test_a_run_directory_outside_the_root_has_no_project_layer(box, monkeypatch):
    root = box / "root"
    root.mkdir()
    elsewhere = box / "elsewhere"
    _write(_settings_file(elsewhere), _notifier(MARKER))
    work = elsewhere / "work"
    work.mkdir()
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(root))

    assert find_project_settings_file(work) is None
    assert "notify" not in load_settings(work)
    assert not _fires(work, MARKER)
    report = explain_notify_settings(work)
    assert report.inside_search_root is False
    assert report.project_file is None


# Verify 5


@pytest.mark.parametrize("kind", ["relative", "missing", "a-file"])
def test_a_root_that_cannot_be_applied_is_refused_by_every_reader(box, monkeypatch, kind, capsys):
    work = box / "work"
    work.mkdir()
    value = {
        "relative": "some/relative/dir",
        "missing": str(box / "missing"),
        "a-file": str(box / "a-file"),
    }[kind]
    (box / "a-file").write_text("", encoding="utf-8")
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", value)

    with pytest.raises(ConfigurationError, match="LIONAGI_PROJECT_SEARCH_ROOT"):
        load_settings(work)
    report = explain_notify_settings(work)
    assert report.error is not None
    assert "LIONAGI_PROJECT_SEARCH_ROOT" in report.error
    assert _doctor(work) == 1
    assert "LIONAGI_PROJECT_SEARCH_ROOT" in capsys.readouterr().out


# Verify 6


def test_a_dangling_link_at_the_nearest_file_ends_the_search_for_every_reader(box, capsys):
    parent = box / "parent"
    _write(_settings_file(parent), _notifier(FARTHER))
    _repo(parent)
    child = parent / "child"
    (child / ".lionagi").mkdir(parents=True)
    os.symlink(box / "nowhere.yaml", _settings_file(child))
    work = child / "work"
    work.mkdir()

    assert find_project_settings_file(work) == _settings_file(child)
    with pytest.raises(OSError):
        load_settings(work)
    with pytest.raises(OSError):
        load_project_settings_layer(work)
    assert not _fires(work, FARTHER)
    assert explain_notify_settings(work).error is not None
    assert _doctor(work) == 1
    capsys.readouterr()


# Verify 7


def test_each_element_of_a_list_built_from_two_files_names_its_file(box, monkeypatch):
    global_file = _home_in(box, monkeypatch)
    _write(
        global_file,
        {"notify": {"on_terminal": {"adapter": {"kind": "exec", "argv": [MARKER, "--global"]}}}},
    )
    project = box / "project"
    _write(
        _settings_file(project), {"notify": {"on_terminal": {"adapter": {"argv": ["--project"]}}}}
    )
    _repo(project)
    work = project / "work"
    work.mkdir()

    report = explain_notify_settings(work)

    g, p = str(global_file), str(_settings_file(project))
    assert {source.part: source.file for source in report.sources} == {
        "adapter.kind": g,
        "adapter.argv[0]": g,
        "adapter.argv[1]": g,
        "adapter.argv[2]": p,
    }
    assert _argv(report.resolution) == _argv(resolve_notify_config(project_dir=str(work)))
    assert _argv(report.resolution) == (MARKER, "--global", "--project")


def _parts(value) -> int:
    if isinstance(value, dict):
        return sum(_parts(item) for item in value.values())
    if isinstance(value, list):
        return len(value)
    return 1


_MERGE_RULES = {
    "nested-mappings": (
        {"adapter": {"kind": "exec", "argv": [MARKER]}, "filter": {"kinds": ["agent"]}},
        {"filter": {"ids": ["run-1"]}, "enabled": True},
    ),
    "a-list-in-both": (
        {"adapter": {"kind": "exec", "argv": [MARKER, "a"]}, "filter": {"kinds": ["agent"]}},
        {"adapter": {"argv": ["b"]}, "filter": {"kinds": ["flow"]}},
    ),
    "a-mapping-replaced-by-a-string": (
        {"adapter": {"kind": "exec", "argv": [MARKER]}},
        "/usr/local/bin/project-notify",
    ),
    "a-string-replaced-by-a-mapping": (
        "/usr/local/bin/global-notify",
        {"adapter": {"kind": "exec", "argv": [MARKER]}},
    ),
    "a-list-replaced-by-a-mapping": (
        {"adapter": {"kind": "exec", "argv": [MARKER]}, "filter": {"kinds": ["agent"]}},
        {"filter": {"kinds": {"not": "a list"}}},
    ),
}


@pytest.mark.parametrize("rule", list(_MERGE_RULES))
def test_the_read_shows_the_value_the_run_uses_under_each_merge_rule(box, monkeypatch, rule):
    global_value, project_value = _MERGE_RULES[rule]
    global_file = _home_in(box, monkeypatch)
    _write(global_file, {"notify": {"on_terminal": global_value}})
    project = box / "project"
    _write(_settings_file(project), {"notify": {"on_terminal": project_value}})
    _repo(project)
    work = project / "work"
    work.mkdir()

    report = explain_notify_settings(work)

    assert report.error is None
    assert report.on_terminal == load_settings(work)["notify"]["on_terminal"]
    assert len(report.sources) == _parts(report.on_terminal)
    assert {source.file for source in report.sources} <= {
        str(global_file),
        str(_settings_file(project)),
    }
    # The shared merge gives what the library's own merge gives for the same layers.
    layers = _settings_layers(work, include_project=True)
    expected: dict = {}
    for _path, layer in copy.deepcopy(layers):
        deep_merge(expected, layer, mutate=True)
    assert _merge_settings_layers(layers)[0] == expected


# Verify 8


def test_the_read_starts_no_process(box, monkeypatch):
    ran = box / "ran"
    command = {"adapter": {"kind": "exec", "argv": ["/usr/bin/touch", str(ran)]}}
    global_file = _home_in(box, monkeypatch)
    _write(global_file, {"notify": {"on_terminal": command}})
    project = box / "project"
    _write(_settings_file(project), {"notify": {"on_terminal": command}})
    _repo(project)
    work = project / "work"
    work.mkdir()

    def no_process(*args, **kwargs):
        pytest.fail("the read started a process")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    report = explain_notify_settings(work)

    assert report.error is None
    assert not ran.exists()


# Verify 9


def test_a_run_directory_judged_by_where_it_resolves_not_by_its_name(box, monkeypatch):
    root = box / "root"
    _write(_settings_file(root), _notifier(MARKER))
    _repo(root)
    outside = box / "outside" / "real" / "work"
    outside.mkdir(parents=True)
    (root / "sub").mkdir()
    named_inside = root / "sub" / "link"
    os.symlink(outside, named_inside)

    # Without a root the lexical walk reaches the repository's file through the name.
    assert find_project_settings_file(named_inside) == _settings_file(root)

    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(root))
    assert find_project_settings_file(named_inside) is None
    assert not _fires(named_inside, MARKER)
    assert explain_notify_settings(named_inside).inside_search_root is False

    # The control: a name outside the root that resolves inside it reads the root's file.
    inner = root / "inner" / "work"
    inner.mkdir(parents=True)
    (box / "elsewhere").mkdir()
    named_outside = box / "elsewhere" / "link"
    os.symlink(inner, named_outside)
    assert find_project_settings_file(named_outside) == _settings_file(root)
    assert _fires(named_outside, MARKER)


def test_a_dot_dot_after_a_link_is_taken_where_the_link_leads(box, monkeypatch):
    root = box / "root"
    _write(_settings_file(root), _notifier(MARKER))
    _repo(root)
    (root / "sub").mkdir()
    target = box / "outside" / "real"
    target.mkdir(parents=True)
    os.symlink(target, root / "sub" / "link")
    spelled = root / "sub" / "link" / ".."

    # Without a root the walk keeps the text: 'link/..' is 'sub', inside the root.
    assert find_project_settings_file(spelled) == _settings_file(root)

    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(root))
    # Under the root it is the parent of the link's target, which is outside.
    assert find_project_settings_file(spelled) is None
    assert not _fires(spelled, MARKER)
    assert explain_notify_settings(spelled).inside_search_root is False
    # The same directory named without the link, a physical start outside the root.
    physical = target.parent
    assert find_project_settings_file(physical) is None
    assert not _fires(physical, MARKER)
    assert explain_notify_settings(physical).inside_search_root is False

    # The control: a link that leads inside the root, followed by '..', reads the root's file.
    inner = root / "inner" / "real"
    inner.mkdir(parents=True)
    os.symlink(inner, root / "sub" / "inlink")
    spelled_inside = root / "sub" / "inlink" / ".."
    assert find_project_settings_file(spelled_inside) == _settings_file(root)
    assert _fires(spelled_inside, MARKER)


# Verify 10


@pytest.mark.parametrize("linked", ["the-file", "its-directory"])
def test_a_settings_file_inside_the_root_that_leads_out_of_it_is_a_read_failure(
    box, monkeypatch, linked
):
    root = box / "root"
    _write(_settings_file(root), _notifier(FARTHER))
    project = root / "project"
    outside = box / "outside"
    _write(outside / "settings.yaml", _notifier(MARKER))
    if linked == "the-file":
        (project / ".lionagi").mkdir(parents=True)
        os.symlink(outside / "settings.yaml", _settings_file(project))
    else:
        project.mkdir(parents=True)
        os.symlink(outside, project / ".lionagi")
    work = project / "work"
    work.mkdir()
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(root))

    assert find_project_settings_file(work) == _settings_file(project)
    with pytest.raises(ConfigurationError) as caught:
        load_settings(work)
    assert str(_settings_file(project)) in str(caught.value)
    assert str(outside / "settings.yaml") in str(caught.value)
    with pytest.raises(ConfigurationError):
        load_project_settings_layer(work)
    assert not _fires(work, MARKER)
    assert not _fires(work, FARTHER)


def test_a_link_that_stays_inside_the_root_is_read(box, monkeypatch):
    """The control for the item above: only a link that leads out of the root is refused."""
    root = box / "root"
    shared = root / "shared" / "settings.yaml"
    _write(shared, _notifier(MARKER))
    project = root / "project"
    (project / ".lionagi").mkdir(parents=True)
    os.symlink(shared, _settings_file(project))
    work = project / "work"
    work.mkdir()
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(root))

    assert _fires(work, MARKER)
    report = explain_notify_settings(work)
    assert report.project_file == str(_settings_file(project))
    assert report.project_file_resolved == str(shared)


def test_a_link_above_the_project_directory_is_not_reported_as_the_files_own(box):
    """The read names where the file resolves only when the file or its .lionagi is a link."""
    real = box / "real"
    _write(_settings_file(real / "project"), _notifier(MARKER))
    _repo(real / "project")
    work = real / "project" / "work"
    work.mkdir()
    (box / "linked").symlink_to(real, target_is_directory=True)

    report = explain_notify_settings(box / "linked" / "project" / "work")
    assert report.project_file is not None
    assert report.on_terminal["adapter"]["argv"] == [MARKER, "{run_id}"]
    assert report.project_file_resolved is None


def test_a_linked_settings_directory_is_reported_where_it_resolves(box):
    """The control for the item above: a .lionagi that is itself a link is named."""
    shared = box / "shared"
    _write(shared / "settings.yaml", _notifier(MARKER))
    project = box / "project"
    project.mkdir()
    _repo(project)
    os.symlink(shared, project / ".lionagi")
    work = project / "work"
    work.mkdir()

    report = explain_notify_settings(work)
    assert report.project_file == str(_settings_file(project))
    assert report.project_file_resolved == str(shared / "settings.yaml")


# The settings read is a local operator tool. Over MCP, `doctor` takes no arguments,
# so a caller cannot point the read at a directory of its choosing.


@pytest.fixture
def machine_calls(monkeypatch):
    """Record each machine command the MCP server would run, without running it."""
    from lionhub.serve.mcp import dispatch

    calls = []

    def record(verb, _schema, args):
        calls.append((verb.name, dict(args)))
        return {"recorded": True}

    monkeypatch.setattr(dispatch, "_run_machine", record)
    return calls


def _mcp_op(op: str, args: dict) -> dict:
    from lionhub.serve.mcp import dispatch

    return asyncio.run(dispatch.request(ops=[{"op": op, "args": args}]))["ops"][0]


def test_the_mcp_doctor_verb_serves_no_parameters():
    from lionhub.serve.mcp import dispatch
    from lionhub.serve.mcp.verbs import VERBS

    schema = dispatch.verb_schema(VERBS["doctor"])
    assert schema["properties"] == {}
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize("name, value", [("notify_settings", True), ("project_dir", "/")])
def test_the_settings_read_is_refused_over_mcp(machine_calls, name, value):
    op = _mcp_op("doctor", {name: value})
    assert op["ok"] is False
    assert op["error"]["kind"] == "invalid_input"
    assert op["error"]["detail"]["problems"] == [f"unknown parameter {name!r} for 'doctor'"]
    assert machine_calls == []


def test_a_verb_that_admits_a_parameter_passes_it_through(machine_calls):
    """The control for the item above: the same path accepts what a verb admits."""
    op = _mcp_op("runs", {"limit": 1})
    assert op["ok"] is True
    assert machine_calls == [("runs", {"limit": 1})]
