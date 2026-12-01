# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Shared hooks are registered once when all supported test roots load together."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytest.importorskip("resource")


def test_rss_hook_records_once_when_both_roots_register_it(tmp_path):
    _assert_shared_hook_registration(tmp_path / "default", rss=False)
    _assert_shared_hook_registration(tmp_path / "rss", rss=True)


def _assert_shared_hook_registration(tmp_path, *, rss):
    tmp_path.mkdir()
    probe = tmp_path / "test_registration.py"
    probe.write_text(
        f"""
import pytest

def test_shared_hook_probe(request, pytestconfig):
    with pytest.raises(pytest.FixtureLookupError):
        request.getfixturevalue("plugin_home")
    for name in ("pytest_addoption", "pytest_collection_modifyitems", "pytest_pycollect_makeitem",
                 "pytest_runtest_makereport", "pytest_runtest_protocol"):
        hooks = getattr(pytestconfig.hook, name).get_hookimpls()
        shared = [h for h in hooks if h.function.__module__.startswith("tests._shared")]
        expected = 0 if name == "pytest_runtest_protocol" and not {rss!r} else 1
        assert len(shared) == expected, (name, shared)
""",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_RSS_LOG", None)
    if rss:
        env["PYTEST_RSS_LOG"] = str(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-q",
            "--skip-missing-deps",
            __file__,
            "lionhub/tests/lionhub_tests/serve/cli/test_machine_envelope.py",
            "apps/studio/backend/tests/lionagi_studio_tests/server/test_served_version_tracks_the_package.py",
            str(probe),
            "-k",
            "test_shared_hook_probe",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    logs = list(tmp_path.glob("rss-*.jsonl"))
    if rss:
        [log] = logs
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        assert [(row["phase"], row["test"].split("::")[-1]) for row in rows] == [
            ("start", "test_shared_hook_probe"),
            ("end", "test_shared_hook_probe"),
        ]
        assert "peak_kb" in rows[0] and "delta_kb" in rows[1]
    else:
        assert logs == []
