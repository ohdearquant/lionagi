# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from lionagi import Branch
from lionagi.session.control import LoopBreak, LoopControl, LoopDirective

# LoopDirective / LoopControl / LoopBreak construction


class TestControlTypes:
    def test_loop_directive_values(self):
        assert LoopDirective.CONTINUE.value == "continue"
        assert LoopDirective.CANCEL.value == "cancel"
        assert LoopDirective.BREAK.value == "break"

    def test_loop_directive_members(self):
        assert set(LoopDirective.__members__) == {"CONTINUE", "CANCEL", "BREAK"}

    def test_loop_control_frozen(self):
        lc = LoopControl(directive=LoopDirective.CANCEL)
        with pytest.raises((AttributeError, TypeError)):
            lc.directive = LoopDirective.BREAK  # frozen dataclass

    def test_loop_control_reason_defaults_none(self):
        lc = LoopControl(LoopDirective.CONTINUE)
        assert lc.reason is None

    def test_loop_control_with_reason(self):
        lc = LoopControl(LoopDirective.CANCEL, reason="timeout")
        assert lc.reason == "timeout"

    def test_loop_break_carries_reason(self):
        exc = LoopBreak(reason="test stop")
        assert exc.reason == "test stop"
        assert "test stop" in str(exc)

    def test_loop_break_no_reason(self):
        exc = LoopBreak()
        assert exc.reason is None
        assert str(exc) == "the run was told to stop"

    def test_loop_break_is_exception(self):
        assert issubclass(LoopBreak, Exception)


# Branch.control() / poll_control() — one-shot semantics


class TestBranchControlOneShot:
    def test_poll_before_any_control_returns_none(self):
        b = Branch()
        assert b.poll_control() is None

    def test_control_sets_directive(self):
        b = Branch()
        b.control(LoopDirective.CANCEL, reason="stop now")
        ctrl = b.poll_control()
        assert ctrl is not None
        assert ctrl.directive is LoopDirective.CANCEL
        assert ctrl.reason == "stop now"

    def test_one_shot_second_poll_returns_none(self):
        b = Branch()
        b.control(LoopDirective.BREAK)
        b.poll_control()  # consumes
        assert b.poll_control() is None  # cleared

    def test_overwrite_before_poll_last_write_wins(self):
        b = Branch()
        b.control(LoopDirective.CONTINUE)
        b.control(LoopDirective.BREAK)
        ctrl = b.poll_control()
        assert ctrl.directive is LoopDirective.BREAK

    def test_poll_clears_so_can_set_again(self):
        b = Branch()
        b.control(LoopDirective.CANCEL)
        b.poll_control()
        b.control(LoopDirective.CONTINUE)
        ctrl = b.poll_control()
        assert ctrl.directive is LoopDirective.CONTINUE

    def test_returns_loop_control_instance(self):
        b = Branch()
        b.control(LoopDirective.BREAK)
        ctrl = b.poll_control()
        assert isinstance(ctrl, LoopControl)

    def test_control_without_reason(self):
        b = Branch()
        b.control(LoopDirective.BREAK)
        ctrl = b.poll_control()
        assert ctrl.reason is None
