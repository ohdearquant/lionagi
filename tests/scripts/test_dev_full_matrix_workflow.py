"""The nightly development matrix stays separate from required CI."""

from __future__ import annotations

import asyncio
import copy
import os
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

GITHUB = Path(__file__).resolve().parents[2] / ".github"
SETUP = ".github/actions/setup-python-tests"
# The PostgreSQL fixture module, and where a checkout from before the state tests moved keeps it.
PG_FIXTURE = Path("lionhub/tests/lionhub_tests/state/conftest.py")
PRE_MOVE_PG_FIXTURE = Path("tests/state/conftest.py")
PLAN_SHA = "${{ needs.plan.outputs.sha }}"
WORKFLOW_SHA = "${{ github.workflow_sha }}"
MATRIX_VERSION = "${{ matrix.python-version }}"
POSTGRES_FIXTURE_GUARD = "steps.postgres-fixture.outputs.supported == 'true'"
# The required workflow runs the suite one shard per job (scripts/test_shards.py).
REQUIRED_SUITE = 'scripts/ci.sh test-python --shard "$TEST_SHARD"'


def _workflow(name):
    return yaml.safe_load((GITHUB / "workflows" / name).read_text())


def _triggers(workflow):
    return workflow.get("on", workflow.get(True))


def _checkouts(job):
    return [
        step["with"]
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]


def test_nightly_has_only_schedule_and_dispatch_and_stays_out_of_required_ci():
    nightly = _workflow("dev-full-matrix.yml")
    required = _workflow("ci.yml")
    assert _triggers(nightly) == {"schedule": [{"cron": "23 7 * * *"}], "workflow_dispatch": None}
    assert set(_triggers(required)) == {"push", "pull_request", "workflow_dispatch"}
    assert "ci-gate" not in nightly["jobs"]
    assert not any(
        "dev-full-matrix.yml" in job.get("uses", "") for job in required["jobs"].values()
    )
    assert "test" in required["jobs"]["ci-gate"]["needs"]


def test_nightly_runs_each_supported_python_at_the_resolved_dev_sha():
    jobs = _workflow("dev-full-matrix.yml")["jobs"]
    plan = jobs["plan"]
    test = jobs["test"]
    assert _checkouts(plan) == [{"ref": WORKFLOW_SHA, "persist-credentials": False}]
    assert plan["outputs"]["sha"] == "${{ steps.plan.outputs.sha }}"
    assert plan["outputs"]["run"] == "${{ steps.plan.outputs.run }}"
    assert test["needs"] == "plan"
    assert test["if"] == "needs.plan.outputs.run == 'true'"
    assert test["strategy"] == {
        "fail-fast": False,
        "matrix": {"python-version": ["3.11", "3.12", "3.13", "3.14"]},
    }
    assert test["env"]["UV_PYTHON"] == MATRIX_VERSION
    assert _checkouts(test) == [
        {"ref": PLAN_SHA, "persist-credentials": False},
        {
            "ref": WORKFLOW_SHA,
            "path": ".github/.workflow-source",
            "sparse-checkout": SETUP,
            "persist-credentials": False,
        },
    ]


def test_only_a_successful_schedule_can_certify_or_carry_forward_a_dev_sha():
    jobs = _workflow("dev-full-matrix.yml")["jobs"]
    certificate = jobs["certify"]
    assert certificate["name"] == f"Full dev matrix passed {PLAN_SHA}"
    assert certificate["needs"] == ["plan", "test"]
    # A changed head needs successful tests. A skip renews only the exact SHA
    # the planner already verified against a successful scheduled run.
    assert " ".join(certificate["if"].split()) == (
        "${{ !cancelled() && github.event_name == 'schedule' && needs.plan.result == 'success' && "
        "((needs.plan.outputs.run == 'true' && needs.test.result == 'success') || "
        "(needs.plan.outputs.run == 'false' && needs.test.result == 'skipped')) }}"
    )
    assert certificate["steps"][0]["env"] == {
        "DEV_SHA": PLAN_SHA,
        "DID_RUN": "${{ needs.plan.outputs.run }}",
    }


def test_the_only_issue_writer_runs_after_scheduled_failure_on_the_workflow_source():
    workflow = _workflow("dev-full-matrix.yml")
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {}
    assert jobs["plan"]["permissions"] == {"actions": "read", "contents": "read"}
    assert jobs["test"]["permissions"] == {"contents": "read"}
    assert jobs["certify"].get("permissions", {}) == {}
    report = jobs["report"]
    assert report["permissions"] == {"actions": "read", "contents": "read", "issues": "write"}
    assert report["needs"] == ["plan", "test", "certify"]
    assert " ".join(report["if"].split()) == (
        "${{ !cancelled() && github.event_name == 'schedule' && "
        "(needs.plan.result == 'failure' || needs.test.result == 'failure' || "
        "needs.certify.result == 'failure') }}"
    )
    assert _checkouts(report) == [{"ref": WORKFLOW_SHA, "persist-credentials": False}]
    step = next(step for step in report["steps"] if "run" in step)
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}", "TESTED_SHA": PLAN_SHA}


def test_nightly_and_required_tests_share_setup_and_keep_timed_suite_steps():
    nightly = _workflow("dev-full-matrix.yml")["jobs"]["test"]
    required = _workflow("ci.yml")["jobs"]["test"]
    for job, uses, command in [
        (nightly, f"./.github/.workflow-source/{SETUP}", "scripts/ci.sh test-python"),
        (required, f"./{SETUP}", REQUIRED_SUITE),
    ]:
        setup = next(step for step in job["steps"] if step.get("uses") == uses)
        suite = next(step for step in job["steps"] if step.get("run") == command)
        assert setup["with"] == {"python-version": MATRIX_VERSION}
        assert job["runs-on"] == "ubuntu-24.04"
        assert job["steps"].index(setup) < job["steps"].index(suite)
        assert suite["timeout-minutes"] == 45
        assert suite["timeout-minutes"] < job["timeout-minutes"]
        assert suite["env"]["MAXFAIL"] == 0
    assert required["env"]["TEST_SHARD"] == "${{ matrix.shard }}"
    required_plain = next(step for step in required["steps"] if step.get("run") == REQUIRED_SUITE)
    assert (
        required_plain["if"]
        == "matrix.python-version != '3.11' || github.event_name == 'pull_request'"
    )
    coverage = next(
        step
        for step in required["steps"]
        if step.get("run") == 'scripts/ci.sh test-python-cov --shard "$TEST_SHARD"'
    )
    assert (
        coverage["if"] == "matrix.python-version == '3.11' && github.event_name != 'pull_request'"
    )
    assert coverage["timeout-minutes"] == 60
    assert coverage["timeout-minutes"] < required["timeout-minutes"]


def test_only_required_python_tests_use_the_uv_actions_cache():
    action = yaml.safe_load((GITHUB / SETUP.removeprefix(".github/") / "action.yml").read_text())
    nightly = _workflow("dev-full-matrix.yml")
    nightly_steps = [step for job in nightly["jobs"].values() for step in job.get("steps", [])]
    assert all(
        not step.get("uses", "").startswith("actions/cache")
        for step in [*action["runs"]["steps"], *nightly_steps]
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


def _postgres_setup_problems(workflows, action):
    callers = [
        (workflow, name, job, step)
        for workflow, jobs in workflows.items()
        for name, job in jobs["jobs"].items()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).endswith(f"/{SETUP}")
    ]
    assert callers, "the shared Python setup has no workflow callers"
    problems = []
    steps = action["runs"]["steps"]
    capability = next((step for step in steps if step.get("id") == "postgres-fixture"), {})
    provision = next((step for step in steps if step.get("id") == "postgres"), {})
    script = provision.get("run", "")
    for workflow, name, job, setup in callers:
        if job.get("runs-on") != "ubuntu-24.04":
            problems.append(f"{workflow}:{name} does not use the PostgreSQL 16 runner image")
        if any(
            step.get("run", "").startswith("scripts/ci.sh test-python")
            for step in job["steps"][: job["steps"].index(setup)]
        ):
            problems.append(f"{workflow}:{name} runs tests before doing PostgreSQL setup")
        if (
            not capability
            or not provision
            or steps.index(capability) > steps.index(provision)
            or any(
                key in step for step in (setup, capability) for key in ("if", "continue-on-error")
            )
            or provision.get("if") != POSTGRES_FIXTURE_GUARD
            or "continue-on-error" in provision
            or not all(
                token in script
                for token in (
                    "set -euo pipefail",
                    "/postgresql/16/",
                    "127.0.0.1",
                    "pg_ctl",
                    "SHOW server_version_num",
                    "LIONAGI_TEST_PG_URL=",
                    "LIONAGI_TEST_PG_RUNNER=",
                    '"$GITHUB_ENV"',
                )
            )
        ):
            problems.append(f"{workflow}:{name} lacks guarded local PostgreSQL provisioning")
    return problems


def test_all_shared_python_setup_callers_provision_local_postgres():
    workflows = {path.name: _workflow(path.name) for path in (GITHUB / "workflows").glob("*.yml")}
    action = yaml.safe_load((GITHUB / SETUP.removeprefix(".github/") / "action.yml").read_text())
    assert _postgres_setup_problems(workflows, action) == []

    broken = copy.deepcopy(action)
    broken["runs"]["steps"] = [
        step for step in broken["runs"]["steps"] if step.get("id") != "postgres"
    ]
    assert sorted(_postgres_setup_problems(workflows, broken)) == [
        "ci.yml:test lacks guarded local PostgreSQL provisioning",
        "dev-full-matrix.yml:test lacks guarded local PostgreSQL provisioning",
        "release.yml:test lacks guarded local PostgreSQL provisioning",
    ]

    unguarded = copy.deepcopy(action)
    provision = next(step for step in unguarded["runs"]["steps"] if step.get("id") == "postgres")
    del provision["if"]
    assert sorted(_postgres_setup_problems(workflows, unguarded)) == [
        "ci.yml:test lacks guarded local PostgreSQL provisioning",
        "dev-full-matrix.yml:test lacks guarded local PostgreSQL provisioning",
        "release.yml:test lacks guarded local PostgreSQL provisioning",
    ]


@pytest.mark.parametrize(
    ("checkout_fixture", "expected", "diagnostic"),
    [
        ("current", True, ""),
        ("pre-move", True, ""),
        ("older", False, "marker was absent"),
        ("missing", False, "fixture file was absent"),
        ("read-error", False, "marker could not be read"),
    ],
)
def test_runner_postgres_capability_comes_from_the_test_checkout(
    tmp_path, checkout_fixture, expected, diagnostic
):
    action = yaml.safe_load((GITHUB / SETUP.removeprefix(".github/") / "action.yml").read_text())
    capability = next(
        step for step in action["runs"]["steps"] if step.get("id") == "postgres-fixture"
    )
    probe = capability["run"]
    current = (GITHUB.parent / PG_FIXTURE).read_text()
    workflow_source = tmp_path / "workflow"
    test_source = tmp_path / "tested"
    source_fixture = workflow_source / PG_FIXTURE
    test_fixture = test_source / (
        PRE_MOVE_PG_FIXTURE if checkout_fixture == "pre-move" else PG_FIXTURE
    )
    for fixture in (source_fixture, test_fixture):
        fixture.parent.mkdir(parents=True)
    source_fixture.write_text(current)
    if checkout_fixture == "older":
        test_fixture.write_text(
            'import os\n\ndef pg_url():\n    yield os.environ["LIONAGI_TEST_PG_URL"]\n'
        )
    elif checkout_fixture != "missing":
        test_fixture.write_text(current)
    if checkout_fixture == "read-error":
        # Simulate a failed marker read even on test runners using a privileged UID.
        probe = "grep() { return 2; }\n" + probe

    output = tmp_path / "output"
    completed = subprocess.run(
        ["bash", "-e", "-c", probe],
        cwd=workflow_source,
        env={
            "PATH": os.defpath,
            "GITHUB_WORKSPACE": str(test_source),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert output.read_text() == f"supported={str(expected).lower()}\n"
    if diagnostic:
        assert diagnostic in completed.stdout
    else:
        assert completed.stdout == ""


@pytest.mark.parametrize(
    ("token", "worker", "database"),
    [
        ("1f3a5c7e9b0d2f4a", "gw7", "test_db_1f3a5c7e9b0d2f4a_gw7"),
        ("1f3a5c7e9b0d2f4a", None, "test_db_1f3a5c7e9b0d2f4a_main"),
        (None, "gw7", "test_db"),
    ],
)
def test_runner_postgres_uses_one_database_per_worker_and_preserves_explicit_urls(
    token, worker, database
):
    helper = runpy.run_path(str(GITHUB.parent / PG_FIXTURE))["_runner_database_url"]
    prefix = "postgresql+asyncpg://test_user@127.0.0.1:55432/"
    url = prefix + "test_db?ssl=disable"
    assert helper(url, token, worker) == prefix + database + "?ssl=disable"


def test_runner_database_setup_works_inside_a_running_event_loop():
    """The session fixture can be set up from an async test, while a loop is running."""
    namespace = runpy.run_path(str(GITHUB.parent / PG_FIXTURE))
    set_up = namespace["_set_up_runner_database"]
    calls = []

    async def fake_manage(admin_url, worker_url, *, create):
        calls.append((admin_url, worker_url, create))

    set_up.__globals__["_manage_runner_database"] = fake_manage

    async def inside_loop():
        set_up("admin", "worker", create=True)
        set_up("admin", "worker", create=False)

    asyncio.run(inside_loop())
    assert calls == [("admin", "worker", True), ("admin", "worker", False)]
