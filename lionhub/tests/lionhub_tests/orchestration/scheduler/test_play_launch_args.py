# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Play launches: typed playbook args and the prompt positional in argv,
plus the Operator's placeholder guard."""

from __future__ import annotations

import pytest

from lionhub.orchestration.schedule.action_validation import (
    _validate_playbook_args,
    validate_launch_fields,
)
from lionhub.orchestration.scheduler.subprocess import build_argv

from ..schedule._test_support_play_launch_args import _play_schedule


class TestBuildArgvPlay:
    def test_bare_play(self):
        # Even an empty map tells the child this launch requires strict binding.
        argv, tmp = build_argv(_play_schedule(action_prompt=None), {}, executable_prefix=["li"])
        assert argv == ["li", "play", "audit", "--playbook.args={}"]
        assert tmp is None

    def test_prompt_becomes_positional(self):
        argv, _ = build_argv(
            _play_schedule(action_prompt="review the parser"), {}, executable_prefix=["li"]
        )
        assert argv == ["li", "play", "audit", "--playbook.args={}", "review the parser"]

    def test_typed_arguments_precede_the_prompt(self):
        argv, _ = build_argv(
            _play_schedule(
                action_prompt="target text",
                action_playbook_args={"mode": "deep", "max_workers": 4},
            ),
            {},
            executable_prefix=["li"],
        )
        assert argv == [
            "li",
            "play",
            "audit",
            '--playbook.args={"mode":"deep","max_workers":4}',
            "target text",
        ]

    def test_both_boolean_values_reach_the_child(self):
        argv_true, _ = build_argv(
            _play_schedule(action_playbook_args={"strict": True}),
            {},
            executable_prefix=["li"],
        )
        # A missing flag used to let a true default win over an explicit false.
        # The helper also supplies a real empty prompt, which occupies its own slot.
        assert argv_true == ["li", "play", "audit", '--playbook.args={"strict":true}', ""]
        argv_false, _ = build_argv(
            _play_schedule(action_playbook_args={"strict": False}),
            {},
            executable_prefix=["li"],
        )
        assert argv_false == ["li", "play", "audit", '--playbook.args={"strict":false}', ""]

    def test_leading_dash_prompt_rejected(self):
        with pytest.raises(ValueError, match="must not start with '-'"):
            build_argv(_play_schedule(action_prompt="--bypass"), {}, executable_prefix=["li"])

    def test_leading_dash_refusal_does_not_carry_the_rendered_value(self):
        # The refusal is stored on the run and served, and the value can come from an event.
        schedule = _play_schedule(action_prompt="{{pr_title}}")
        with pytest.raises(ValueError, match="must not start with '-'") as refused:
            build_argv(schedule, {"pr_title": "--private-title"}, executable_prefix=["li"])
        assert "private-title" not in str(refused.value)

    @pytest.mark.parametrize("kind", ["play", "playbook"])
    @pytest.mark.parametrize("playbook", [None, ""])
    @pytest.mark.parametrize("name", ["list", "check", "status"])
    def test_extra_args_that_open_with_a_play_subcommand_are_refused_without_a_playbook(
        self, kind, playbook, name
    ):
        # Without a playbook the extra arguments follow `li play` directly.
        schedule = _play_schedule(
            action_kind=kind, action_playbook=playbook, action_extra_args=[name]
        )
        with pytest.raises(ValueError, match=f"action_extra_args starts with '{name}'"):
            validate_launch_fields(schedule)
        with pytest.raises(ValueError, match=f"action_extra_args starts with '{name}'"):
            build_argv(schedule, {}, executable_prefix=["li"])

    def test_extra_args_after_a_playbook_or_a_playbook_word_still_launch(self):
        argv, _ = build_argv(
            _play_schedule(action_prompt=None, action_extra_args=["list"]),
            {},
            executable_prefix=["li"],
        )
        assert argv == ["li", "play", "audit", "--playbook.args={}", "list"]
        argv, _ = build_argv(
            _play_schedule(action_playbook=None, action_extra_args=["triage", "status"]),
            {},
            executable_prefix=["li"],
        )
        assert argv == ["li", "play", "triage", "--playbook.args={}", "status"]

    def test_the_refused_names_are_the_subcommands_li_play_reads(self):
        import ast
        import importlib
        import inspect

        from lionhub.orchestration.schedule.action_validation import _PLAY_SUBCOMMANDS

        # The module, not the `main` function the package exports under the same name.
        cli_main = importlib.import_module("lionhub.serve.cli.main")

        (shortcut,) = [
            node
            for node in ast.walk(ast.parse(inspect.getsource(cli_main)))
            if isinstance(node, ast.FunctionDef) and node.name == "_handle_play_shortcut"
        ]
        # `head == "list"` and `head in ("list", ...)` both read a word as a subcommand.
        read = set()
        for node in ast.walk(shortcut):
            if not (
                isinstance(node, ast.Compare)
                and isinstance(node.left, ast.Name)
                and node.left.id == "head"
            ):
                continue
            for op, comparator in zip(node.ops, node.comparators):
                if isinstance(op, ast.Eq):
                    candidates = [comparator]
                elif isinstance(op, ast.In) and isinstance(
                    comparator, (ast.Tuple, ast.List, ast.Set)
                ):
                    candidates = comparator.elts
                else:
                    continue
                read |= {
                    c.value
                    for c in candidates
                    if isinstance(c, ast.Constant) and isinstance(c.value, str)
                }
        # Flags (--resume) are refused by the identifier check already.
        assert {name for name in read if not name.startswith("-")} == _PLAY_SUBCOMMANDS

    @pytest.mark.parametrize("playbook", [None, ""])
    def test_a_leading_dash_prompt_is_kept_when_no_playbook_sends_it(self, playbook):
        schedule = _play_schedule(action_playbook=playbook, action_prompt="--bypass")
        assert validate_launch_fields(schedule) == "play"

    @pytest.mark.parametrize(
        "bad_args",
        [
            {"--mode": "deep"},
            {"mode": "-deep"},
            {"mode": ["deep"]},
            {"bad name": "x"},
        ],
    )
    def test_invalid_args_rejected(self, bad_args):
        with pytest.raises(ValueError):
            build_argv(_play_schedule(action_playbook_args=bad_args), {}, executable_prefix=["li"])

    def test_a_scheduled_row_reads_the_args_its_target_declares(self):
        """A scheduled row carries its play args in the resolved target snapshot,
        in place of the one-shot args field; the launch must read them there."""
        argv, _ = build_argv(
            _play_schedule(
                resolved_target={
                    "target": {"kind": "playbook", "name": "audit", "args": {"depth": 2}}
                }
            ),
            {},
            executable_prefix=["li"],
        )
        assert argv == ["li", "play", "audit", '--playbook.args={"depth":2}', ""]

    @pytest.mark.parametrize("bad_args", [[], "", 0, False])
    def test_empty_values_of_the_wrong_shape_are_refused_too(self, bad_args):
        """An empty list, string, zero or false is a stored value of the wrong
        shape, not the absence of args, on either path."""
        with pytest.raises(ValueError, match="must be an object"):
            build_argv(_play_schedule(action_playbook_args=bad_args), {}, executable_prefix=["li"])
        with pytest.raises(ValueError, match="must be an object"):
            build_argv(
                _play_schedule(
                    resolved_target={
                        "target": {"kind": "playbook", "name": "audit", "args": bad_args}
                    }
                ),
                {},
                executable_prefix=["li"],
            )

    def test_an_empty_object_reads_the_target_snapshot(self):
        argv, _ = build_argv(
            _play_schedule(
                action_playbook_args={},
                resolved_target={
                    "target": {"kind": "playbook", "name": "audit", "args": {"depth": 2}}
                },
            ),
            {},
            executable_prefix=["li"],
        )
        assert argv == ["li", "play", "audit", '--playbook.args={"depth":2}', ""]

    def test_args_of_the_wrong_shape_are_refused_rather_than_dropped(self):
        """A stored args value that is not an object is refused at launch; it is
        never read as no args, which would run the play with its defaults."""
        with pytest.raises(ValueError):
            build_argv(_play_schedule(action_playbook_args=["mode"]), {}, executable_prefix=["li"])
        with pytest.raises(ValueError):
            build_argv(
                _play_schedule(
                    resolved_target={
                        "target": {"kind": "playbook", "name": "audit", "args": ["mode"]}
                    }
                ),
                {},
                executable_prefix=["li"],
            )

    def test_a_scheduled_row_with_no_declared_args_still_builds_a_bare_play(self):
        argv, _ = build_argv(
            _play_schedule(resolved_target={"target": {"kind": "playbook", "name": "audit"}}),
            {},
            executable_prefix=["li"],
        )
        assert argv == ["li", "play", "audit", "--playbook.args={}", ""]
