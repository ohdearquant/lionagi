"""`examples/one_chat.py`: a chat from a program that is given a model, a key and nothing else."""

import http.server
import io
import json
import os
import runpy
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest

from tests.wire import answer_with

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "examples" / "one_chat.py"
KEY = "a.made.up.key"
WATCHED = """
import json, os, runpy, sys
root, program, *rest = sys.argv[1:]
sys.path.insert(0, root)
writes, calls = [], []
def hook(event, args):
    if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
        writes.append(str(args[0]))
    elif event in ("os.mkdir", "os.rename", "os.remove", "subprocess.Popen"):
        writes.append(event)
    elif event == "socket.connect":
        calls.append(args[1][:2])
sys.addaudithook(hook)
sys.argv = [program, *rest]
try:
    runpy.run_path(program, run_name="__main__")
finally:
    print(json.dumps([writes, calls]), file=sys.stderr)
"""


def completion(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


class Ran:
    def __init__(self, tmp_path, monkeypatch, capsys):
        self.sent, self.capsys = [], capsys
        self.answer, self.status = completion("4"), 200
        self.key = tmp_path / "key"
        self.key.write_text(KEY + "\n")
        self.key.chmod(0o600)
        answer_with(monkeypatch, self.open)

    def open(self, request):
        self.sent.append(request)
        return httpx.Response(self.status, json=self.answer)

    def __call__(self, *given):
        code = runpy.run_path(str(PROGRAM))["main"](list(given))
        out, err = self.capsys.readouterr()
        assert KEY not in out + err
        return code, out, err


@pytest.fixture
def ran(tmp_path, monkeypatch, capsys):
    return Ran(tmp_path, monkeypatch, capsys)


SERVER = ("--model", "org/m", "--base-url", "http://127.0.0.1:1/v1")


def test_a_question_is_answered_by_a_provider(ran):
    ran.answer = {"content": [{"type": "text", "text": "4"}], "stop_reason": "end_turn"}
    asked = ("--model", "anthropic/claude-haiku-5-5", "--key-file", str(ran.key), "What is 2 + 2?")
    assert ran(*asked) == (0, "4\n", "")
    [request] = ran.sent
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == KEY and KEY.encode() not in request.content
    said = json.loads(request.content)
    assert "What is 2 + 2?" in str(said["messages"])
    assert "tools" not in said  # the model is offered nothing that could read the key's file


def test_a_question_is_answered_by_a_server_at_an_address(ran, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("What is 2 + 2?"))
    options = ("--system", "Be brief.", "--timeout", "5", "--key-file", str(ran.key))
    assert ran(*SERVER, *options, "-") == (0, "4\n", "")
    [request] = ran.sent
    assert str(request.url) == "http://127.0.0.1:1/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    said = json.loads(request.content)
    assert said["model"] == "org/m"  # the server's own name, whole
    assert "tools" not in said
    assert "Be brief." in str(said["messages"][0]) and "2 + 2" in str(said["messages"][-1])


def test_a_server_that_wants_no_key_is_sent_none(ran, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    assert ran(*SERVER, "one")[0] == 0
    [request] = ran.sent
    assert "authorization" not in request.headers and KEY not in str(request.headers.items())


def test_over_plain_http_only_the_key_that_is_given_leaves_this_machine(ran, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "the.providers.own")
    there = ("--model", "m", "--base-url", "http://10.0.0.7:8000/v1")
    assert ran(*there, "one")[0] == 0 and ran(*there, "--key-file", str(ran.key), "one")[0] == 0
    without, given = ran.sent
    assert "authorization" not in without.headers
    assert given.headers["authorization"] == f"Bearer {KEY}"
    ran.sent.clear()
    address = "http://127.0.0.1@models.example/v1"  # a user in it, and the host is the other one
    code, out, err = ran("--model", "m", "--base-url", address, "--key-file", str(ran.key), "one")
    assert (code, out, ran.sent) == (1, "", []) and "with no user in it" in err


def test_an_error_does_not_show_the_key(ran):
    ran.answer, ran.status = {"error": f"{KEY} is not a key"}, 401
    code, out, err = ran(*SERVER, "--key-file", str(ran.key), "one")
    assert (code, out) == (1, "") and err.startswith("one_chat: ") and "is not a key" in err


@pytest.mark.parametrize("answer", ["", " \n"])
def test_an_empty_answer_is_none(ran, answer):
    ran.answer = completion(answer)
    code, out, err = ran(*SERVER, "one")
    assert (code, out) == (1, "") and err.startswith("one_chat: ")


@pytest.mark.parametrize(
    "held, mode, why",
    [
        (KEY, 0o640, "other users can read it"),
        (KEY, 0o604, "other users can read it"),
        ("", 0o600, "holds one line"),
        (" \n", 0o600, "holds one line"),
        (f"{KEY}\n{KEY}\n", 0o600, "holds one line"),
        (None, 0o600, "No such file"),
    ],
)
def test_a_key_file_that_will_not_do_is_refused_before_anything_is_sent(ran, held, mode, why):
    if held is None:
        ran.key.unlink()
    else:
        ran.key.write_text(held)
        ran.key.chmod(mode)
    code, out, err = ran(*SERVER, "--key-file", str(ran.key), "one")
    assert (code, out, ran.sent) == (1, "", []) and why in err


@pytest.mark.parametrize("given", [("--model", "openai/m", " "), ("one",)])
def test_arguments_that_ask_nothing_are_refused(ran, given):
    with pytest.raises(SystemExit) as stopped:
        ran(*given)
    assert stopped.value.code == 2 and ran.sent == []


def test_it_calls_the_models_server_alone_and_writes_nothing(tmp_path):
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            asked.append((self.path, self.headers["Authorization"], body))
            answer = json.dumps(completion("4")).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_):
            pass

    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except PermissionError:
        pytest.skip("no loopback port may be bound here")
    key, empty = tmp_path / "key", tmp_path / "empty"
    key.write_text(KEY)
    key.chmod(0o600)
    empty.mkdir()
    port = server.server_port
    options = ["--model", "m", "--base-url", f"http://127.0.0.1:{port}/v1", "--key-file", str(key)]
    with server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            done = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    WATCHED,
                    str(ROOT),
                    str(PROGRAM),
                    *options,
                    "one",
                ],
                cwd=empty,
                env={"HOME": str(empty), "PATH": os.defpath},
                capture_output=True,
                text=True,
                timeout=60,
            )
        finally:
            server.shutdown()
    assert (done.returncode, done.stdout) == (0, "4\n"), done.stderr
    assert json.loads(done.stderr.splitlines()[-1]) == [[], [["127.0.0.1", port]]]
    assert KEY not in done.stderr and list(empty.iterdir()) == []
    [(path, sent, body)] = asked
    assert (path, sent) == ("/v1/chat/completions", f"Bearer {KEY}") and KEY.encode() not in body
