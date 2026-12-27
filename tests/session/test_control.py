# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from lionagi.session.branch import Branch
from lionagi.session.control import LoopBreak, LoopControl, LoopDirective
from lionagi.session.session import Session
from lionagi.session.signal import StructuredOutput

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


# CANCEL stops the stream and finally still runs


class TestCancelFinallyBehavior:
    async def test_observer_queues_cancel_on_payload(self):
        from pydantic import BaseModel

        class _TestFinding(BaseModel):
            description: str

        s = Session()
        b = s.default_branch
        signals_seen: list = []

        @s.observe(_TestFinding)
        def on_finding(payload, session):
            signals_seen.append(payload)
            b.control(LoopDirective.CANCEL, reason="finding received, stopping")

        await b.emit(StructuredOutput(data=_TestFinding(description="critical bug found")))

        assert len(signals_seen) == 1
        ctrl = b.poll_control()
        assert ctrl is not None
        assert ctrl.directive is LoopDirective.CANCEL
        assert ctrl.reason == "finding received, stopping"

    async def test_cancel_after_payload_then_poll_is_one_shot(self):
        from pydantic import BaseModel

        class _TestEscalation(BaseModel):
            reason: str

        s = Session()
        b = s.default_branch

        @s.observe(_TestEscalation)
        def on_escalation(payload, session):
            b.control(LoopDirective.CANCEL)

        await b.emit(StructuredOutput(data=_TestEscalation(reason="blocker")))

        ctrl = b.poll_control()
        assert ctrl is not None
        assert ctrl.directive is LoopDirective.CANCEL
        assert b.poll_control() is None  # one-shot
