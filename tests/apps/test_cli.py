"""The `lion` command (ADR-0167 D3): the answer on standard output, all else on standard error."""

import io
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from lionagi_cli.main import main
from tests.apps.projects import project_at


@pytest.fixture
def lion(tmp_path, capsys):
    project_at(tmp_path)

    def ran(command, *args):
        code = main([command, "-C", str(tmp_path), *args])
        return code, *capsys.readouterr()

    return ran


def test_run_prints_the_answer_alone(lion, monkeypatch):
    code, out, err = lion("run", "hi", "-p", "reader")
    assert (code, out) == (0, "It says hello.\n") and "read" in err
    assert lion("run", "hi", "-p", "plain", "-q") == (0, "Hi.\n", "")
    monkeypatch.setattr("sys.stdin", io.StringIO("from a pipe"))
    code, out, _ = lion("run", "-", "-p", "plain", "--json")
    row = json.loads(out)
    assert (code, row["outcome"], row["output"]) == (0, "success", "Hi.")
    assert "from a pipe" in lion("show", "--record")[1]


def test_a_run_that_fails_says_why_and_ends_with_1(lion):
    for args in (("hi", "-p", "none"), ("hi", "-p", "gone"), ("hi", "-m", "nobody/x")):
        code, out, err = lion("run", *args)
        assert (code, out) == (1, "") and err.strip(), args


def test_a_flow_prints_its_output(lion):
    code, out, err = lion("flow", "f", "--var", "topic=a=b")
    assert code == 0 and json.loads(out) == [{"r": 1}, {"r": 2}]
    assert "work[1]" in err
    assert "plan a=b" in lion("show", err.split("step plan ")[1].split()[0], "--record")[1]
    assert json.loads(lion("show")[1]) == [{"r": 1}, {"r": 2}]  # the flow, not its last step
    code, out, err = lion("flow", "f", "--var", "topic")
    assert (code, out) == (1, "") and "NAME=VALUE" in err


def test_a_conversation_is_gone_on_with(lion, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("one\n"))
    code, out, err = lion("chat", "-p", "plain")
    assert code == 0 and "Hi." in out and "--resume" in err
    monkeypatch.setattr("sys.stdin", io.StringIO("two\n/quit\n"))
    code, out, err = lion("chat", "-p", "plain", "--resume", "last")
    assert code == 0 and out.count("Hi.") == 1  # the earlier reply is not said again
    assert "one" in lion("show", "--record")[1]


def test_a_flow_is_no_conversation_to_go_on_with(lion, monkeypatch):
    assert lion("run", "-p", "plain", "one")[0] == 0
    assert lion("flow", "f", "--var", "topic=t")[0] == 0
    flow = json.loads(lion("runs", "--json")[1])[0]["id"]
    monkeypatch.setattr("sys.stdin", io.StringIO("two\n"))
    assert lion("chat", "-p", "plain", "--resume", "last")[0] == 0
    assert "one" in lion("show", "--record")[1]  # it went on from the run before the flow
    monkeypatch.setattr("sys.stdin", io.StringIO("two\n"))
    code, _, err = lion("chat", "-p", "plain", "--resume", flow)
    assert code == 1 and "no conversation" in err


def test_an_interrupt_at_the_prompt_closes_the_conversation_and_ends_with_130(lion, monkeypatch):
    typed = iter(["one"])

    def line(prompt):
        for text in typed:
            return text
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", line)
    code, out, err = lion("chat", "-p", "plain")
    assert code == 130 and "Hi." in out and "--resume" in err
    (row,) = json.loads(lion("runs", "--json")[1])
    assert row["outcome"] == "stopped"  # as when /quit ends it
    assert lion("chat", "-p", "plain")[0] == 130  # before the first message, too


def test_what_there_is_and_what_ran(lion):
    assert lion("show")[0] == 1
    out = lion("profiles")[1]
    assert "reader  scripted/x read" in out and "says hi" in out and "flow f  plan > work" in out
    lion("run", "hi", "-p", "plain")
    (row,) = json.loads(lion("runs", "--json")[1])
    assert row["id"] in lion("runs")[1]
    assert lion("show", row["id"])[1] == "Hi.\n"


def test_an_interrupt_closes_the_run_and_ends_with_130(tmp_path, lion):
    root = Path(__file__).parents[2]
    run = subprocess.Popen(
        [sys.executable, "-m", "lionagi_cli", "run", "go", "-p", "slow", "-C", str(tmp_path)],
        stderr=subprocess.PIPE,
        env=os.environ | {"PYTHONPATH": os.pathsep.join([str(root), str(root / "apps/cli")])},
    )
    assert run.stderr.readline().startswith(b"run ")
    run.send_signal(signal.SIGINT)
    run.communicate(timeout=30)
    assert run.returncode == 130
    (row,) = json.loads(lion("runs", "--json")[1])
    assert row["outcome"] not in (None, "success")
