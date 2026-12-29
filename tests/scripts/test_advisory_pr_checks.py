"""The advisory pull-request checks can be switched off; the required check cannot."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

SWITCH = "vars.ADVISORY_PR_CHECKS != 'off' && !github.event.pull_request.draft"

# Workflow file -> (job, its condition). Issue links runs only on pull requests,
# so its condition has no event clause.
ADVISORY_JOBS = {
    "benchmarks.yml": ("run-benchmarks", f"github.event_name != 'pull_request' || ({SWITCH})"),
    "typecheck.yml": ("pyright", f"github.event_name != 'pull_request' || ({SWITCH})"),
    "issue-links.yml": ("closing-keywords", SWITCH),
}

# A conditional job may skip only when the path filter of this name reports its inputs unchanged.
CONDITIONAL_JOBS = {"minimal-import": "imports", "runtime": "runtime"}
REQUIRED_JOBS = ["lint", "core-install", "docs", "test", "changes"]


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _triggers(name: str) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    return _load(name)[True]


@pytest.mark.parametrize("name", sorted(ADVISORY_JOBS))
def test_an_advisory_job_skips_drafts_and_obeys_the_switch(name: str) -> None:
    job, condition = ADVISORY_JOBS[name]
    jobs = _load(name)["jobs"]
    assert set(jobs) == {job}
    assert jobs[job]["if"] == condition
    # The job skips drafts, so a draft marked ready would otherwise get no run until its next push.
    assert "ready_for_review" in _triggers(name)["pull_request"]["types"]


def test_only_the_advisory_workflows_read_a_repository_variable() -> None:
    readers = {p.name for p in WORKFLOWS.glob("*.y*ml") if re.search(r"\bvars\b", p.read_text())}
    assert readers == set(ADVISORY_JOBS)


def test_nothing_ci_runs_names_a_variable_of_the_api() -> None:
    # A script could read the switch through the REST API, and the test above would not see it.
    api = re.compile(
        r"actions/variables|\bgh\s+variable\b|(?:get|list)(?:Repo|Org|Environment)Variables?\b"
    )
    files = [p for d in (".github", "scripts") for p in (ROOT / d).rglob("*") if p.is_file()]
    assert WORKFLOWS / "ci.yml" in files
    assert [p.name for p in files if api.search(p.read_text(errors="replace"))] == []


def test_the_required_workflow_runs_on_every_pull_request() -> None:
    # A branch or path filter would start no run on the pull requests it leaves out, and the
    # required check would never report on them.
    assert _triggers("ci.yml")["pull_request"] == {
        "types": ["opened", "synchronize", "reopened", "ready_for_review"]
    }


def test_a_required_job_has_no_condition_of_its_own() -> None:
    jobs = _load("ci.yml")["jobs"]
    for name in REQUIRED_JOBS:
        assert not {"if", "continue-on-error"} & set(jobs[name]), name
    for name, flag in CONDITIONAL_JOBS.items():
        assert "continue-on-error" not in jobs[name], name
        assert jobs[name]["if"] == (
            "${{ !cancelled() && needs.changes.result == 'success'"
            f" && needs.changes.outputs.{flag} == 'true' }}}}"
        )


def test_a_step_of_a_gated_job_has_no_condition_but_these() -> None:
    # A step its condition leaves out, or whose failure is passed over, still lets its job succeed.
    jobs = _load("ci.yml")["jobs"]
    steps = [s for name in [*REQUIRED_JOBS, *CONDITIONAL_JOBS] for s in jobs[name]["steps"]]
    expected = {
        "Check changed data files": "${{ github.event_name == 'pull_request' }}",
        # one of these two runs in every leg of the matrix, on every event
        "Run tests with coverage": (
            "matrix.python-version == '3.11' && github.event_name != 'pull_request'"
        ),
        "Run tests": "matrix.python-version != '3.11' || github.event_name == 'pull_request'",
        # reports about the tests, never a check
        "Collect flake failure telemetry": "failure()",
        "Upload flake failure telemetry": "failure()",
        "Worker peak-RSS report": "always()",
        "Retain pytest timing evidence": "always()",
        "Upload coverage reports to Codecov": (
            "matrix.python-version == '3.11' && github.event_name != 'pull_request'"
        ),
    }
    # as pairs, so that a second step of the same name does not stand in for the first
    found = [(str(s.get("name")), str(s["if"])) for s in steps if "if" in s]
    assert sorted(found) == sorted(expected.items())
    assert [s.get("name") for s in steps if "continue-on-error" in s] == [
        "Retain pytest timing evidence"
    ]


def test_a_conditional_job_runs_when_its_own_paths_change() -> None:
    changes = _load("ci.yml")["jobs"]["changes"]
    step = next(step for step in changes["steps"] if step.get("id") == "filter")
    filters = yaml.safe_load(step["with"]["filters"])
    shared = {"pyproject.toml", "uv.lock", ".github/workflows/ci.yml"}
    assert set(filters["imports"]) >= {"lionagi/**", *shared}
    assert set(filters["runtime"]) >= {"lionagi/runtime/**", "tests/runtime/**", *shared}
    assert changes["outputs"] == {
        flag: f"${{{{ steps.filter.outputs.{flag} }}}}" for flag in CONDITIONAL_JOBS.values()
    }


@pytest.mark.parametrize(
    ("event", "base", "asked", "expected"),
    [
        ("pull_request", "main", "", ["3.11", "3.12", "3.13", "3.14"]),
        ("pull_request", "release/x", "", ["3.11", "3.14"]),
        ("push", "", "", ["3.11", "3.12", "3.13", "3.14"]),
        ("workflow_dispatch", "", "full", ["3.11", "3.12", "3.13", "3.14"]),
        ("workflow_dispatch", "", "endpoints", ["3.11", "3.14"]),
    ],
)
def test_the_python_versions_of_a_run(event, base, asked, expected) -> None:
    text = _load("ci.yml")["jobs"]["test"]["strategy"]["matrix"]["python-version"]
    # `a && b || c` takes the branches of Python's `a and b or c`: each value chosen is a full string.
    for theirs, ours in {
        "github.event_name": "event",
        "github.base_ref": "base",
        "inputs.python-matrix": "asked",
        "&&": " and ",
        "||": " or ",
    }.items():
        text = text.replace(theirs, ours)
    names = {"event": event, "base": base, "asked": asked, "fromJSON": json.loads}
    expression = text.removeprefix("${{").removesuffix("}}").strip()
    assert eval(expression, {"__builtins__": {}}, names) == expected  # noqa: S307 - our own workflow


def _gate_exit(monkeypatch: pytest.MonkeyPatch, results: dict, changed: dict | None) -> int:
    """The exit code of the script `ci-gate` runs, given the jobs that did not succeed."""
    (step,) = _load("ci.yml")["jobs"]["ci-gate"]["steps"]
    script = re.fullmatch(r"python - <<'PY'\n(.*?)\n\s*PY\s*", step["run"], re.DOTALL)
    assert script, "the gate runs one Python script and nothing beside it"
    needs = {name: {"result": "success"} for name in [*REQUIRED_JOBS, *CONDITIONAL_JOBS]}
    for name, result in results.items():
        needs[name]["result"] = result
    if changed is not None:
        flags = dict.fromkeys(CONDITIONAL_JOBS.values(), "false") | changed
        needs["changes"]["outputs"] = flags
    monkeypatch.setenv("NEEDS_CONTEXT", json.dumps(needs))
    try:
        exec(script[1], {"__name__": "__main__"})  # noqa: S102 - our own workflow
    except SystemExit as ended:
        return int(ended.code or 0)
    return 0


@pytest.mark.parametrize("result", ["failure", "skipped", "cancelled"])
@pytest.mark.parametrize("job", REQUIRED_JOBS)
def test_a_required_job_that_did_not_succeed_fails_the_gate(monkeypatch, job, result) -> None:
    assert _gate_exit(monkeypatch, {job: result}, {}) == 1


@pytest.mark.parametrize(
    ("result", "changed", "expected"),
    [
        ("success", "true", 0),
        ("skipped", "false", 0),
        ("skipped", "true", 1),
        ("cancelled", "false", 1),
        ("cancelled", "true", 1),
        ("failure", "false", 1),
        ("failure", "true", 1),
    ],
)
@pytest.mark.parametrize("job", sorted(CONDITIONAL_JOBS))
def test_a_conditional_job_may_skip_only_when_unchanged(
    monkeypatch, job, result, changed, expected
) -> None:
    flag = {CONDITIONAL_JOBS[job]: changed}
    assert _gate_exit(monkeypatch, {job: result}, flag) == expected


def test_the_gate_fails_when_the_filters_reported_nothing(monkeypatch) -> None:
    assert _gate_exit(monkeypatch, {}, None) == 1
