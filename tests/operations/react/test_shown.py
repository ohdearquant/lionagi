"""What `verbose=True` of `ReAct` prints of a round."""

import sys
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi.operations.react import _show


class Said(BaseModel):
    analysis: str = "two\nlines"
    more: bool | None = None
    held: object = None


YAML = "```yaml\nanalysis: |-\n  two\n  lines\nmore: null\nheld: null\n```"
JSON = '```json\n{\n  "analysis": "two\\nlines",\n  "more": null,\n  "held": null\n}\n```'


@pytest.mark.parametrize(("written_as", "text"), [("yaml", YAML), ("json", JSON)])
def test_a_round_is_printed_in_either_form(written_as, text, capsys):
    _show("Round", Said(), written_as, None)
    assert capsys.readouterr().out == f"\n### ReAct Round:\n\n{text}\n---------\n\n"


def test_an_answer_that_is_a_text_or_holds_any_object_is_printed(capsys):
    _show("Final Answer", '{"a": 1', "yaml", None)
    _show("Final Answer", [Said(held=Said), 2], "json", None)
    out = capsys.readouterr().out
    assert '```\n{"a": 1\n```' in out and '"held": "<class ' in out


@pytest.mark.parametrize("written_as", ["yaml", "json"])
def test_what_cannot_be_written_does_not_end_the_run(written_as, capsys):
    class Silent:
        def __repr__(self):
            raise RuntimeError("no text")

    ring = [1]
    ring.append(ring)
    _show("Round", Said(analysis="kept", held=ring), written_as, None)
    out = capsys.readouterr().out
    assert "kept" in out and "[1, [...]]" in out
    _show("Round", Said(held=Silent()), written_as, None)
    assert "<Said, not shown: RuntimeError>" in capsys.readouterr().out


def test_a_long_one_is_cut(capsys):
    _show("Round", "a" * 9, "yaml", 4)
    assert "```\naaaa...\n\n[Truncated output]\n```\n" in capsys.readouterr().out


def test_a_fence_in_the_text_does_not_end_the_block(capsys):
    _show("Final Answer", "```\n[a link](https://example.com)\n````", "yaml", None)
    assert "\n`````\n```\n[a link](https://example.com)\n````\n`````\n" in capsys.readouterr().out


@pytest.mark.parametrize("written_as", ["yaml", "json"])
def test_what_a_terminal_would_obey_is_shown(written_as, capsys):
    told = "\x1b[2J\x9b1m\x07\r\x7f\r\n\tb"
    _show("Final Answer", told, written_as, None)
    assert "\\x1b[2J\\x9b1m\\x07\\r\\x7f\r\n\tb" in capsys.readouterr().out
    _show("Round", Said(analysis=told), written_as, None)
    assert not {"\x1b", "\x9b", "\x07", "\x7f"} & {*capsys.readouterr().out}
    turning = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    _show("Final Answer", f"{turning}\u2028\ud800", written_as, None)
    out = capsys.readouterr().out
    assert r"\u061c\u200e\u200f\u202a" in out and r"\u2069\u2028\ud800" in out
    assert not {*turning, "\u2028", "\ud800"} & {*out}


def test_a_terminal_has_a_panel_if_rich_is_installed(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    _show("Round", Said(), "yaml", None)
    out = capsys.readouterr().out
    assert "\u256d" in out and "ReAct Round" in out and "```" not in out
    monkeypatch.setitem(sys.modules, "rich.console", None)
    _show("Round", Said(), "yaml", None)
    assert YAML in capsys.readouterr().out


def test_a_notebook_has_markdown(monkeypatch, capsys):
    shown = []
    shell = type("ZMQInteractiveShell", (), {})()
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda: shell))
    display = SimpleNamespace(Markdown=lambda text: text, display=shown.append)
    monkeypatch.setitem(sys.modules, "IPython.display", display)
    _show("Round", Said(), "yaml", None)
    assert YAML in shown[0] and not capsys.readouterr().out
