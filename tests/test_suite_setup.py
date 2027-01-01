"""What tests/conftest.py does before the first test: homes of the suite's own, no developer's key, a log of memory."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lionagi import _paths
from lionagi.config import settings

HOMES = ("HOME", "LIONAGI_HOME", "CODEX_HOME")


def test_the_suite_and_its_children_have_homes_of_their_own():
    homes = [Path(os.environ[name]) for name in HOMES]
    assert len({*homes}) == 3
    assert {home.parent.name[:14] for home in homes} == {"lionagi-tests-"}
    assert _paths.LIONAGI_HOME == homes[1]
    child = [sys.executable, "-c", "from pathlib import Path; print(Path.home())"]
    assert subprocess.check_output(child, text=True).strip() == str(homes[0]) == str(Path.home())
    assert settings._dotenv_files == ()


def test_the_homes_of_the_caller_are_not_used_and_memory_is_written_down(tmp_path):
    pytest.importorskip("resource")
    callers = {name: tmp_path / name for name in HOMES}
    for home in callers.values():
        home.mkdir()
    name = test_the_suite_and_its_children_have_homes_of_their_own.__name__
    inner = subprocess.run(
        [sys.executable, "-m", "pytest", f"{__file__}::{name}", "-n0", "-p", "no:cacheprovider"],
        cwd=Path(__file__).parents[1],
        env={
            **os.environ,
            **{k: str(v) for k, v in callers.items()},
            "PYTEST_RSS_LOG": str(tmp_path / "rss"),
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert inner.returncode == 0, inner.stdout + inner.stderr
    assert [[*home.iterdir()] for home in callers.values()] == [[], [], []]
    [log] = (tmp_path / "rss").iterdir()
    start, end = map(json.loads, log.read_text().splitlines())
    assert start["test"] == end["test"] and start["test"].endswith(name)
    assert (start["phase"], end["phase"]) == ("start", "end")
    assert start["peak_kb"] > 0 <= end["delta_kb"]
