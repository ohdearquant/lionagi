# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The shared Python test setup: who calls it, and how the suite step is bounded."""

from pathlib import Path

import yaml

GITHUB = Path(__file__).resolve().parents[2] / ".github"
SETUP = ".github/actions/setup-python-tests"


def _workflow(name):
    return yaml.safe_load((GITHUB / "workflows" / name).read_text(encoding="utf-8"))


def test_required_tests_use_the_shared_setup_and_keep_timed_suite_steps():
    required = _workflow("ci.yml")["jobs"]["test"]
    steps = required["steps"]
    setup = next(step for step in steps if step.get("uses") == f"./{SETUP}")
    suite = next(step for step in steps if step.get("run") == "scripts/ci.sh test-python")
    coverage = next(step for step in steps if step.get("run") == "scripts/ci.sh test-python-cov")
    assert setup["with"] == {"python-version": "${{ matrix.python-version }}"}
    assert steps.index(setup) < steps.index(suite)
    assert suite["env"]["MAXFAIL"] == 0
    assert suite["timeout-minutes"] < coverage["timeout-minutes"] < required["timeout-minutes"]
    # each version runs the suite once, with coverage or without
    assert suite["if"] == "matrix.python-version != '3.11' || github.event_name == 'pull_request'"
    assert (
        coverage["if"] == "matrix.python-version == '3.11' && github.event_name != 'pull_request'"
    )


def test_the_uv_cache_belongs_to_the_required_tests_and_not_to_the_shared_setup():
    action = yaml.safe_load((GITHUB / SETUP.removeprefix(".github/") / "action.yml").read_text())
    assert all(
        not step.get("uses", "").startswith("actions/cache") for step in action["runs"]["steps"]
    )

    steps = _workflow("ci.yml")["jobs"]["test"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    [cache] = [step for step in steps if step.get("uses", "").startswith("actions/cache")]
    setup = next(step for step in steps if step.get("uses") == f"./{SETUP}")
    assert steps.index(checkout) < steps.index(cache) < steps.index(setup)
    assert "if" not in cache
    assert cache["with"] == {
        "path": "~/.cache/uv",
        "key": "uv-${{ runner.os }}-py${{ matrix.python-version }}-${{ hashFiles('uv.lock') }}",
        "restore-keys": "uv-${{ runner.os }}-py${{ matrix.python-version }}-\n",
    }
