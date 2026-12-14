# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""Playbook argument warnings and strict-mode validation."""

from __future__ import annotations

import pytest

from lionhub.orchestration import console
from lionhub.orchestration.flow.spec import validate_flow_spec_fields
from lionhub.serve.cli.orchestrate import _interpolate_prompt


def test_legacy_placeholder_warns_and_keeps_its_original_text(monkeypatch):
    warnings = []
    monkeypatch.setattr(console, "warn", warnings.append)
    assert _interpolate_prompt("{known} {missing}", None, {"known": 0}) == "0 {missing}"
    assert warnings == ["undeclared playbook placeholder 'missing'"]
    assert _interpolate_prompt("No placeholders", "argument", {}) == "No placeholders\n\nargument"
    assert _interpolate_prompt("{text}", None, {"text": "{other}", "other": "inner"}) == "{other}"


@pytest.mark.parametrize(("declared", "reason"), [(set(), "undeclared"), ({"topic"}, "unbound")])
def test_strict_rejects_unbound_placeholders(declared, reason):
    assert validate_flow_spec_fields({"strict_args": True}) is None
    assert validate_flow_spec_fields({"strict_args": "yes"}) is not None
    with pytest.raises(ValueError, match=reason):
        _interpolate_prompt("Process {topic}", None, {}, strict=True, declared=declared)
    assert _interpolate_prompt("{input}:{flag}", "", {"flag": False}, strict=True) == ":False"


@pytest.fixture
def play(monkeypatch, tmp_path):
    import json
    from unittest.mock import AsyncMock

    from lionhub.serve.cli import orchestrate
    from lionhub.serve.cli.main import main

    monkeypatch.chdir(tmp_path)
    books = tmp_path / ".lionagi" / "playbooks"
    books.mkdir(parents=True, exist_ok=True)
    path = books / "check_values.playbook.yaml"
    run = AsyncMock(return_value=("ok", "completed"))
    monkeypatch.setattr(orchestrate, "_run_flow", run)

    def invoke(spec, *args, expected=None):
        path.write_text(json.dumps(spec))
        code = main(["play", "check_values", *args])
        if expected is None:
            assert code == 1
            run.assert_not_called()
        else:
            assert code == 0
            run.assert_awaited_once()
            assert run.await_args.kwargs["prompt"] == expected

    return invoke


@pytest.mark.parametrize(
    ("field", "flags", "expected"),
    [
        (None, [], None),
        ({}, [], None),
        ({"default": "dry"}, [], "dry"),
        ({"default": "dry"}, ["--sample", "full"], "full"),
        ({"type": "bool", "default": False}, [], "False"),
        ({"type": "int", "default": 1}, ["--sample", "0"], "0"),
        ({"default": "dry"}, ["--sample="], ""),
        ({}, ["--sample", "{other}"], "{other}"),
    ],
    ids=["undeclared", "unbound", "default", "override", "false", "zero", "empty", "literal"],
)
def test_local_strict_play_checks_the_resolved_arguments(play, field, flags, expected):
    fields = {} if field is None else {"sample": field}
    play(
        {"prompt": "value={sample}", "args": fields, "strict_args": True},
        *flags,
        expected=None if expected is None else f"value={expected}",
    )


@pytest.mark.parametrize(
    "flags",
    [
        ["--playbook.args={"],
        ["--playbook.args=[]"],
        ["--playbook.args=false"],
        ["--playbook.args={}", "--playbook.args={}"],
        [r'--playbook.args={"sample":"a","\u0073ample":"b"}'],
        ['--playbook.args={"sample":{}}'],
        ['--playbook.args={"sample":null}'],
        ['--playbook.args={"sample":1e999}'],
        [r'--playbook.args={"sample":"\ud800"}'],
        ['--playbook.args={"sample":"a"}', "--sample", "b"],
        ['--playbook.args={"unknown":"b"}'],
        ["--playbook.args={}"],
    ],
    ids=[
        "json",
        "array",
        "false",
        "repeat",
        "duplicate",
        "nested",
        "null",
        "overflow",
        "unicode",
        "conflict",
        "extra",
        "unbound",
    ],
)
def test_bad_forwarded_arguments_refuse_before_model_work(play, flags):
    play({"prompt": "value={sample}", "args": {"sample": {}}, "strict_args": False}, *flags)


@pytest.mark.parametrize("extra", [0, 1], ids=["at", "above"])
def test_forwarded_limit_counts_utf8_bytes(play, extra):
    # The payload is valid and below the character limit in both cases.
    raw = '{"sample":"é"}'
    value = raw + " " * (65536 - len(raw.encode()) + extra)
    play(
        {"prompt": "value={sample}", "args": {"sample": {}}},
        "--playbook.args=" + value,
        expected=None if extra else "value=é",
    )


def test_local_text_after_separator_cannot_force_strict_binding(play):
    play(
        {"prompt": "{input} {missing}"},
        "--",
        "--playbook.args={}",
        expected="--playbook.args={} {missing}",
    )


def test_local_input_preserves_playbook_version_text_after_separator(play):
    play(
        {"prompt": "{input}"},
        "--",
        "--playbook.version=literal",
        expected="--playbook.version=literal",
    )


def test_strict_binding_checks_the_actual_declaration_after_flag_projection(play, monkeypatch):
    from lionhub.serve.cli import orchestrate

    read = orchestrate._load_flow_spec
    calls = 0

    def replace(path):
        nonlocal calls
        calls += 1
        spec = read(path)
        if calls > 1:
            spec["args"] = {}
        return spec

    monkeypatch.setattr(orchestrate, "_load_flow_spec", replace)
    play({"prompt": "task", "strict_args": True, "args": {"sample": {}}}, "--sample", "changed")
    assert calls >= 2


def test_forwarded_input_distinguishes_all_falsy_values(play):
    play(
        {
            "prompt": "{switch}|{retries}|{ratio}|{message}|{input}",
            "args": {
                "switch": {"type": "bool", "default": True},
                "retries": {"type": "int", "default": 3},
                "ratio": {"type": "float"},
                "message": {"default": "fallback"},
            },
        },
        '--playbook.args={"switch":false,"retries":0,"ratio":"0.25","message":""}',
        "--",
        "",
        expected="False|0|0.25||",
    )


@pytest.mark.parametrize(
    "raw",
    [
        '{"ratio":"1e999"}',
        '{"ratio":"broken"}',
        '{"ratio":false}',
        '{"trial-mode":true,"trial_mode":false}',
        r'{"sample":"\u0000"}',
    ],
    ids=["float-overflow", "type", "bool", "alias", "nul"],
)
def test_conflicting_or_invalid_forwarded_values_never_invoke(play, raw):
    play(
        {
            "prompt": "work",
            "args": {"ratio": {"type": "float"}, "trial_mode": {"type": "bool"}, "sample": {}},
        },
        "--playbook.args=" + raw,
    )


def test_forwarding_option_stays_out_of_flow_help(capsys):
    from lionhub.serve.cli.main import main

    with pytest.raises(SystemExit) as exc:
        main(["o", "flow", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--playbook" in help_text
    assert "--playbook.args" not in help_text
    assert "--playbook.version" not in help_text


@pytest.mark.parametrize(
    ("field", "values", "expected"),
    [
        (None, {"sample": "value"}, None),
        ({}, {}, None),
        ({"default": "dry"}, {}, "dry"),
        ({"default": "dry"}, {"sample": "full"}, "full"),
        ({"type": "bool", "default": True}, {"sample": False}, "False"),
        ({"type": "int", "default": 1}, {"sample": 0}, "0"),
        ({"default": "dry"}, {"sample": ""}, ""),
        ({}, {"sample": "{other}"}, "{other}"),
    ],
    ids=["undeclared", "unbound", "default", "override", "false", "zero", "empty", "literal"],
)
def test_forwarded_flow_file_checks_its_own_declarations(
    tmp_path, monkeypatch, field, values, expected
):
    import json
    from unittest.mock import AsyncMock

    from lionhub.orchestration.flow.spec import _forward_playbook_args
    from lionhub.serve.cli import orchestrate
    from lionhub.serve.cli.main import main

    path = tmp_path / "review.yaml"
    fields = {} if field is None else {"sample": field}
    path.write_text(json.dumps({"args": fields, "prompt": "value={sample}", "strict_args": False}))
    run = AsyncMock(return_value=("ok", "completed"))
    monkeypatch.setattr(orchestrate, "_run_flow", run)
    code = main(["orchestrate", "flow", _forward_playbook_args(values), "-f", str(path)])
    if expected is None:
        assert code == 1
        run.assert_not_called()
    else:
        assert code == 0
        run.assert_awaited_once()
        assert run.await_args.kwargs["prompt"] == f"value={expected}"


def test_forwarded_file_keeps_builtin_options_separate(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from lionhub.serve.cli import orchestrate
    from lionhub.serve.cli.main import main

    path = tmp_path / "flow.yaml"
    path.write_text("prompt: work\nargs:\n  workers: {type: int}\n")
    run = AsyncMock(return_value=("ok", "completed"))
    monkeypatch.setattr(orchestrate, "_run_flow", run)
    assert main(["o", "flow", "-f", str(path), '--playbook.args={"workers":2}']) == 1
    run.assert_not_called()
