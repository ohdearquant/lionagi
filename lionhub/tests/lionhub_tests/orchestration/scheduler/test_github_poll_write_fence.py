# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Check every target-dependent scheduler write, including new calls and service wrappers."""

import ast
import inspect

import pytest

from lionhub.orchestration.scheduler.engine import SchedulerEngine
from lionhub.orchestration.scheduler.scheduler_state import (
    _DBSchedulerStateService,
    _target_generation_kwargs,
)


def test_zero_is_a_claim_and_legacy_unfenced_calls_omit_the_argument():
    assert _target_generation_kwargs(0) == {"expect_target_generation": 0}
    assert _target_generation_kwargs(None) == {}


@pytest.mark.parametrize("owner", [SchedulerEngine, _DBSchedulerStateService])
def test_target_dependent_writes_take_the_poll_fence(owner):
    target_fields = {"github_cursor", "predispatch_refusal_event", "predispatch_refusal_count"}
    http_health = {"last_healthy_poll_at", "poller_consecutive_401"}
    occurrence_writers = {
        "create_occurrence",
        "create_schedule_run_and_advance",
        "_create_schedule_run_and_advance",
        "create_failed_schedule_run_and_advance",
    }
    for method in ast.parse(inspect.getsource(owner)).body[0].body:
        if not isinstance(method, ast.AsyncFunctionDef):
            continue
        args = {arg.arg for arg in method.args.args + method.args.kwonlyargs}
        poll_method = bool(args & {"github_poll_observation", "observation"})
        for call in (node for node in ast.walk(method) if isinstance(node, ast.Call)):
            callee = ast.unparse(call.func).rsplit(".", 1)[-1]
            fields = {kw.arg for kw in call.keywords}
            if callee == "update_schedule":
                # HTTP health describes the observer even if its target changed during the fetch.
                if fields and fields <= http_health:
                    continue
                if owner is SchedulerEngine and not (poll_method or fields & target_fields):
                    continue
            elif callee == "record_github_poll_stagnation":
                # This established service/DB interface uses a distinct keyword.
                assert "expected_target_generation" in fields
                continue
            elif callee == "_fire" and method.name == "_github_due_pass_observed":
                assert "github_poll_observation" in fields
                continue
            elif callee in {"_fire_inner", "_write_occurrence"}:
                assert "github_poll_observation" in fields
                continue
            elif callee not in occurrence_writers:
                continue
            assert any(
                kw.arg is None
                and isinstance(kw.value, ast.Call)
                and ast.unparse(kw.value.func) == "_target_generation_kwargs"
                for kw in call.keywords
            ), f"{owner.__name__}.{method.name} bypasses the poll target fence at {callee}"
