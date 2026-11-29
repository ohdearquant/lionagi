"""The CI shards split the configured test roots with nothing left out."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.check_suite_coverage import main as coverage_main
from scripts.test_roots import configured_test_roots
from scripts.test_shards import (
    REMAINDER,
    ShardConfigError,
    main,
    shard_arguments,
    shard_names,
)

ROOT = Path(__file__).resolve().parents[2]


def _within(path: str, ancestor: str) -> bool:
    return path == ancestor or path.startswith(ancestor + "/")


def _selects(arguments: tuple[str, ...], path: str) -> bool:
    ignored = [a.removeprefix("--ignore=") for a in arguments if a.startswith("--ignore=")]
    targets = [a for a in arguments if not a.startswith("--ignore=")]
    return any(_within(path, t) for t in targets) and not any(_within(path, i) for i in ignored)


def test_every_test_file_runs_in_exactly_one_shard() -> None:
    arguments = {name: shard_arguments(ROOT, name) for name in shard_names()}
    files = sorted(
        {
            path.relative_to(ROOT).as_posix()
            for root in configured_test_roots(ROOT)
            for pattern in ("test_*.py", "*_test.py")
            for path in (ROOT / root).rglob(pattern)
        }
    )
    assert len(files) > 100, f"found {len(files)} test files under the configured roots"
    placements = {f: [n for n, a in arguments.items() if _selects(a, f)] for f in files}
    assert {f: names for f, names in placements.items() if len(names) != 1} == {}
    for name, shard in arguments.items():
        assert any(_selects(shard, f) for f in files), f"shard {name!r} selects no test file"


def test_the_ci_matrix_runs_every_shard() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert workflow["jobs"]["test"]["strategy"]["matrix"]["shard"] == list(shard_names())


def _project(tmp_path: Path) -> Path:
    roots = ["tests", "hub/tests", "app/tests"]
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths = " + json.dumps(roots) + "\n", encoding="utf-8"
    )
    for directory in [*roots, "hub/tests/a", "hub/tests/b", "other"]:
        (tmp_path / directory).mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_the_remainder_runs_every_root_without_the_named_directories(tmp_path: Path) -> None:
    project = _project(tmp_path)
    shards = {"tests": ("tests",), "hub": ("hub/tests/a",)}
    assert shard_arguments(project, "tests", shards) == ("tests",)
    assert shard_arguments(project, "hub", shards) == ("hub/tests/a",)
    assert shard_arguments(project, REMAINDER, shards) == (
        "hub/tests",
        "--ignore=hub/tests/a",
        "app/tests",
    )


@pytest.mark.parametrize(
    ("shards", "message"),
    [
        ({"x": ()}, "names no directory"),
        ({"x": ("missing",)}, "not a directory"),
        ({"x": ("other",)}, "in no configured test root"),
        ({"x": ("hub/tests",), "y": ("hub/tests/a",)}, "overlap"),
        ({"x": ("hub/tests/a",), "y": ("hub/tests/a",)}, "overlap"),
        ({"x": ("../tests",)}, "invalid path"),
        ({"x": ("tests/",)}, "invalid path"),
        ({REMAINDER: ("tests",)}, "remainder shard"),
        ({"x": ("tests", "hub/tests", "app/tests")}, "remainder is empty"),
    ],
)
def test_a_shard_table_that_cannot_split_the_roots_is_refused(
    tmp_path: Path, shards: dict[str, tuple[str, ...]], message: str
) -> None:
    with pytest.raises(ShardConfigError, match=message):
        shard_arguments(_project(tmp_path), REMAINDER, shards)


def test_an_unknown_shard_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ShardConfigError, match="unknown test shard 'nope'"):
        shard_arguments(_project(tmp_path), "nope", {"tests": ("tests",)})


def test_the_command_prints_one_argument_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([REMAINDER]) == 0
    assert tuple(capsys.readouterr().out.splitlines()) == shard_arguments(ROOT, REMAINDER)
    assert main(["--list"]) == 0
    assert tuple(capsys.readouterr().out.splitlines()) == shard_names()
    assert main([]) == 2
    assert main(["nope"]) == 1
    assert "unknown test shard" in capsys.readouterr().err


def test_the_coverage_check_reads_ignore_options_as_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The wrapper passes a shard's --ignore options after `--`; argparse would
    # refuse them as unknown options of the check itself without it.
    missing = tmp_path / "absent.xml"
    code = coverage_main(["--junit", str(missing), "-m", "x", "--", "--ignore=a", "b"])
    assert code == 1
    assert "cannot read the junit report" in capsys.readouterr().err


def _fake_uv(tmp_path: Path) -> Path:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uv = fake_bin / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, runpy, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['run', 'python'] and args[2].endswith('/test_shards.py'):\n"
        "    sys.path.insert(0, os.path.dirname(args[2]))\n"
        "    sys.argv = [args[2], *args[3:]]\n"
        "    runpy.run_path(args[2], run_name='__main__')\n"
        "else:\n"
        "    with open(os.environ['TRACE_FILE'], 'a') as log:\n"
        "        log.write(json.dumps(args) + '\\n')\n"
        "    for arg in args:\n"
        "        if arg.startswith('--junitxml='):\n"
        "            Path(arg.split('=', 1)[1]).write_text('<testsuites/>')\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    return fake_bin


def _wrapper(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        PATH=f"{_fake_uv(tmp_path)}{os.pathsep}{env['PATH']}",
        TRACE_FILE=str(tmp_path / "trace.jsonl"),
        PYTEST_JUNIT_XML=str(tmp_path / "report.xml"),
    )
    return subprocess.run(
        ["bash", str(ROOT / "scripts/ci.sh"), *args],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("lane", ["test-python", "test-python-cov"])
def test_the_wrapper_runs_one_shard_with_absolute_targets(tmp_path: Path, lane: str) -> None:
    completed = _wrapper(tmp_path, lane, "--shard", REMAINDER)
    assert completed.returncode == 0, completed.stderr
    pytest_call, check_call = (
        json.loads(line) for line in (tmp_path / "trace.jsonl").read_text().splitlines()
    )
    expected = [
        f"--ignore={ROOT / a.removeprefix('--ignore=')}"
        if a.startswith("--ignore=")
        else str(ROOT / a)
        for a in shard_arguments(ROOT, REMAINDER)
    ]
    assert any(a.startswith("--ignore=") for a in expected)
    assert pytest_call[:2] == ["run", "pytest"]
    assert pytest_call[-len(expected) :] == expected
    assert check_call[-len(expected) - 1 :] == ["--", *expected]


@pytest.mark.parametrize(
    "args", [("--shard",), ("--shard", ""), ("--shard", "tests", "tests/test_init.py")]
)
def test_the_wrapper_refuses_a_shard_beside_targets(tmp_path: Path, args: tuple[str, ...]) -> None:
    completed = _wrapper(tmp_path, "test-python", *args)
    assert completed.returncode == 2
    assert "--shard takes one shard name" in completed.stderr
    assert not (tmp_path / "trace.jsonl").exists()
