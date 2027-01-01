"""What `lionagi.conversation` gives, and that it loads it when it is asked for."""

import subprocess
import sys

import pytest

import lionagi.conversation as package


def test_the_package_names_what_it_gives_and_loads_it_when_asked():
    script = """
import sys
import lionagi.conversation as c
assert not {"lionagi.conversation.branch", "lionagi.runtime"} & {*sys.modules}
assert c.Branch.__module__ == "lionagi.conversation.branch"
assert c.Session.__module__ == "lionagi.conversation.session"
assert "lionagi.runtime" not in sys.modules and "lionagi.backends" not in sys.modules
assert c.iModel.__module__ == "lionagi.conversation.model"
"""
    ran = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    names = (
        "AnswerPart",
        "Branch",
        "LoopBreak",
        "LoopControl",
        "LoopDirective",
        "MCPTools",
        "Session",
        "ToolCall",
    )
    names += ("Turn", "iModel", "load_mcp_tools")
    assert package.__all__ == names
    with pytest.raises(AttributeError, match="no attribute 'Actor'"):
        package.Actor
