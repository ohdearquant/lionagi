# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Per-test configuration directories and defaults for CLI provider tests."""

import pytest


@pytest.fixture
def sandbox_on(monkeypatch):
    import lionhub.agent.child_sandbox as child_sandbox

    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})


@pytest.fixture
def refuse_codex_compatibility_lookup(monkeypatch):
    from lionhub.providers import model_spec

    def unexpected_lookup(*args, **kwargs):
        pytest.fail("A selected Codex adapter called the adapter-less default")

    monkeypatch.setattr(model_spec, "codex_unset_effort_default", unexpected_lookup)


@pytest.fixture
def record_dir(tmp_path, monkeypatch):
    """Probe records written under the test's own directory, never the real one."""
    import lionagi._paths as paths

    home = tmp_path / "lionagi-home"
    monkeypatch.setattr(paths, "LIONAGI_HOME", home)
    return home / "codex-sandbox-probes"


@pytest.fixture
def lionagi_home(tmp_path, monkeypatch):
    import lionagi._paths as paths

    home = tmp_path / "lionagi-home"
    (home / "codex-sandbox-probes").mkdir(parents=True)
    monkeypatch.setattr(paths, "LIONAGI_HOME", home)
    return home


@pytest.fixture
def hyphenated_codex_home(tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


@pytest.fixture
def underscored_codex_home(tmp_path, monkeypatch):
    home = tmp_path / "codex_home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home
