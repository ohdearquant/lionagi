# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which settings files are read."""

from __future__ import annotations

import pytest
import yaml

from lionagi import settings


@pytest.mark.parametrize("explicit_project", [False, True], ids=["cwd", "explicit"])
def test_core_reader_merges_only_the_nearest_project(tmp_path, monkeypatch, explicit_project):
    home = tmp_path / "home"
    project = tmp_path / "project"
    nested = project / "child"
    work = nested / "work"
    for directory in (home, project, nested):
        (directory / ".lionagi").mkdir(parents=True)
    work.mkdir()
    (project / ".git").mkdir()
    (home / ".lionagi" / "settings.yaml").write_text("items: [global]\nmode: global\n")
    (project / ".lionagi" / "settings.yaml").write_text("items: [farther]\nfarther: true\n")
    (nested / ".lionagi" / "settings.yaml").write_text("items: [nearest]\nmode: project\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.chdir(work)

    actual = settings.load_settings(work if explicit_project else None)

    assert actual == {"items": ["global", "nearest"], "mode": "project"}


def test_core_reader_global_only_never_reads_malformed_project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = tmp_path / "project"
    (home / ".lionagi").mkdir(parents=True)
    (project / ".lionagi").mkdir(parents=True)
    (home / ".lionagi" / "settings.yaml").write_text("user: true\n")
    (project / ".lionagi" / "settings.yaml").write_text("value: [\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))

    assert settings.load_settings(project, include_project=False) == {"user": True}


@pytest.mark.parametrize("malformed_layer", ["global", "project"])
def test_core_reader_keeps_yaml_errors_visible(tmp_path, monkeypatch, malformed_layer):
    home = tmp_path / "home"
    project = tmp_path / "project"
    (home / ".lionagi").mkdir(parents=True)
    (project / ".lionagi").mkdir(parents=True)
    layer = home if malformed_layer == "global" else project
    (layer / ".lionagi" / "settings.yaml").write_text("value: [\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))

    with pytest.raises(yaml.YAMLError):
        settings.load_settings(project)
