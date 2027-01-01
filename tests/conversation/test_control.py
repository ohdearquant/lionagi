"""The order a program leaves for the operation that is running. What `run` does with one is in `test_run`."""

import pytest

from lionagi.conversation import Branch, LoopBreak, LoopControl, LoopDirective


def test_an_order_is_read_once_and_a_later_one_takes_its_place():
    branch = Branch()
    assert branch.poll_control() is None
    branch.control(LoopDirective.CONTINUE)
    branch.control(LoopDirective.CANCEL, reason="enough")
    assert branch.poll_control() == LoopControl(LoopDirective.CANCEL, "enough")
    assert branch.poll_control() is None
    branch.control(LoopDirective.BREAK)
    assert branch.poll_control() == LoopControl(LoopDirective.BREAK)


def test_an_order_is_named_by_its_word_too():
    branch = Branch()
    for order in LoopDirective:
        branch.control(order.value)
        assert branch.poll_control().directive is order
    with pytest.raises(ValueError, match="stop"):
        branch.control("stop")
    assert branch.poll_control() is None


def test_a_break_says_why():
    assert (str(LoopBreak("late")), LoopBreak("late").reason) == ("late", "late")
    assert (str(LoopBreak()), LoopBreak().reason) == ("the run was told to stop", None)
