"""The check a release of Codex goes through before its first prompt (ADR-0157 D11). How long its result is kept
is in `test_release_check.py`."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from lionagi.backends import _agent, _kept
from lionagi.backends import codex as codex_mod
from lionagi.backends.codex import Codex, CodexError, CodexSession
from lionagi.runtime import Message

VIEW = [Message("system", "the profile"), Message("user", "the caller's own words", name="in0")]
MINE = {"type": "function", "name": "release_check", "parameters": {"properties": {"tools": [1]}}}
GROUP = {"type": "namespace", "name": "mcp__lionagi", "tools": [MINE]}
READS = [
    {"type": "function", "name": name}
    for name in ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")
]
# the group a request of the other form (`use_responses_lite`) holds the CLI's own functions in
FUNCTIONS = {"type": "namespace", "name": "functions", "tools": READS}

# A program that answers, and one that is told another address for its provider tries a web socket there,
# then posts the bodies the file `requests` beside it holds, as Codex does. What it was started with and what
# it was answered go to files.
FAKE = """import http.client, json, os, sys, tomllib
from pathlib import Path
from urllib.parse import urlsplit

here = Path(sys.argv[0]).parent
argv = sys.argv[1:]
if argv == ['--version']:
    print((here / 'release').read_text())
    sys.exit(0)
if argv[:2] == ['debug', 'models']:
    print(json.dumps({'models': [{'slug': 'a'}, {'slug': 'b'}]}))
    sys.exit(0)
config = {}
for flag, given in zip(argv, argv[1:]):
    if flag == '-c':
        key, value = given.split('=', 1)
        config[key] = tomllib.loads('v = ' + value)['v']
servers = sorted({key.split('.')[1] for key in config if key.startswith('mcp_servers.')})
if argv[-3:] == ['mcp', 'list', '--json']:
    with (here / 'listed').open('a') as f:
        f.write(json.dumps(dict(os.environ)) + '\\n')
    more = json.loads((here / 'more').read_text()) if (here / 'more').exists() else []
    listed = [{'name': s, 'enabled': True, 'transport': {
        what: config[f'mcp_servers.{s}.{what}'] for what in ('command', 'args', 'env')}} for s in servers]
    print(json.dumps(listed + [{'name': s, 'enabled': True, 'transport': {}} for s in more]))
    sys.exit(0)
prompt = sys.stdin.read()
n = len(list(here.glob('start-*.json'))) + 1
address = config.pop('openai_base_url', None)
answered = []
if address and not (here / 'fails').exists():
    at = urlsplit(address)
    bodies = json.loads((here / 'requests').read_text())
    for body in [None, *bodies]:
        try:  # Codex sends the prompt in each request
            body = json.dumps({'prompt': prompt, **json.loads(body)})
        except (TypeError, ValueError):
            pass
        connection = http.client.HTTPConnection(at.netloc)
        if body is None:
            connection.request('GET', at.path + '/responses', headers={'Upgrade': 'websocket'})
        else:
            connection.request('POST', at.path + '/responses', body, {'Authorization': 'Bearer the-login'})
        answered.append(connection.getresponse().status)
(here / f'start-{n}.json').write_text(json.dumps({
    'argv': argv, 'config': config, 'prompt': prompt, 'address': address, 'answered': answered,
    'env': dict(os.environ), 'cwd': os.getcwd(),
}))
if address:
    sys.exit('Not logged in' if (here / 'fails').exists() else 1)
print(json.dumps({'type': 'thread.started', 'thread_id': '0199aaaa-0000-4000-8000-%012d' % n}))
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1}}))
Path(argv[argv.index('-o') + 1]).write_text('ok')
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "lionagi"))
    return tmp_path / "lionagi"


def _program(directory: Path, *requests: object, release: str = "codex-cli 1.0.0") -> str:
    directory.mkdir(exist_ok=True)
    cli = directory / "codex"
    cli.write_text(f"#!{sys.executable}\n{FAKE}")
    cli.chmod(0o755)
    (directory / "release").write_text(release)
    _sends(directory, *(requests or ({"tools": [*READS, GROUP]},)))
    return str(cli)


def _sends(directory: Path, *requests: object) -> None:
    texts = [r if isinstance(r, str) else json.dumps(r) for r in requests]
    (directory / "requests").write_text(json.dumps(texts))


def _starts(directory: Path) -> list[dict]:
    found = sorted(directory.glob("start-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    return [json.loads(p.read_text()) for p in found]


def _checks(directory: Path) -> int:
    return sum(1 for s in _starts(directory) if s["address"])


def test_an_unknown_release_is_checked_once_on_this_machine_and_then_started(tmp_path, home):
    """The check starts the program as a call does, with a turn's server and another address for its provider,
    and with none of the caller's words. Nothing of it stays but that the release passed."""
    at = tmp_path / "p"
    env = {"HOME": "/h", "KEY": "k", "HTTP_PROXY": "http://proxy.example"}
    backend = Codex(cli=_program(at), model="a", effort="low", env=env)
    assert asyncio.run(backend(VIEW)) == "ok"
    check, call = _starts(at)
    assert "the caller's own words" in call["prompt"] and call["address"] is None
    assert "the caller's own words" not in json.dumps(check)
    # the address ends as the provider's own does, and the program is answered so that it tries HTTP, once
    assert check["address"].startswith("http://127.0.0.1:")
    assert check["address"].endswith("/backend-api/codex") and check["answered"] == [426, 400]
    assert check["config"]["features.enable_request_compression"] is False
    # every flag of a call is there, and what the check adds names its server and the address
    told = [[a for a in s["argv"] if "/" not in a] for s in (check, call)]
    assert not set(told[1]) - set(told[0])
    added = {key.split(".")[0] for key in check["config"].keys() - call["config"].keys()}
    assert added == {
        "approval_policy",
        "mcp_servers",
        "features",
    }  # the first two as an acting turn's
    assert check["config"]["model_reasoning_effort"] == "low"
    # the login goes to the check unencrypted, so no proxy may have it
    assert check["env"] == {**call["env"], "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
    # the list of its servers, asked with the login too, is asked under the same variables
    listed = [json.loads(line) for line in (at / "listed").read_text().splitlines()]
    assert [env.get("NO_PROXY") for env in listed] == ["127.0.0.1", None]
    server = Path(check["config"]["mcp_servers.lionagi.env"]["LIONAGI_TOOLS_SOCKET"])
    assert not Path(check["cwd"]).exists() and not server.parent.exists()
    (kept,) = (home / "checks").glob("*.json")
    assert set(json.loads(kept.read_text())) == {"at", "refused"}
    assert len(backend.calls) == 1 and backend.calls[0]["attempts"] == 1

    asyncio.run(backend(VIEW))
    asyncio.run(CodexSession(cli=backend.cli, model="a", effort="low", env=dict(env))(VIEW))
    assert _checks(at) == 1 and len(_starts(at)) == 4


@pytest.mark.parametrize(
    "request_",
    [
        {"tools": [GROUP]},
        {"tools": [*READS, {**MINE, "name": "mcp__lionagi__release_check"}]},
        {"tools": None, "input": [{"type": "additional_tools", "tools": [FUNCTIONS, GROUP]}]},
    ],
    ids=["in-a-group", "by-its-whole-name", "in-the-input"],
)
def test_a_release_that_offers_the_turns_tool_and_no_other_is_started(tmp_path, request_):
    assert asyncio.run(Codex(cli=_program(tmp_path / "p", request_))(VIEW)) == "ok"


@pytest.mark.parametrize(
    "requests, why",
    [
        ([{"tools": [GROUP, {"name": "exec_command"}]}], "tools the turn did not: exec_command$"),
        ([{"tools": [GROUP]}, {"tools": [{"name": "spawn_agent"}]}], "did not: spawn_agent$"),
        ([{"tools": [GROUP, {"type": "web_search"}]}], "did not: web_search$"),
        ([{"tools": [GROUP, {}]}], "did not: None$"),
        ([{"tools": [GROUP, "shell"]}], "did not: shell$"),
        ([{"tools": [GROUP], "extra": {"tools": {"name": "exec"}}}], "did not: exec$"),
        ([{"tools": [GROUP, {**GROUP, "name": "web"}]}], r"did not: web\.release_check$"),
        ([{"tools": [GROUP, {**GROUP, "name": "web", "tools": []}]}], "did not: web$"),
        ([{"tools": [GROUP, {**FUNCTIONS, "tools": [{"name": "exec"}]}]}], "did not: exec$"),
        ([{"tools": [GROUP], "input": [{"tools": [{"name": "exec"}]}]}], "did not: exec$"),
        ([{"tools": [MINE]}], "did not: release_check$"),
        ([{"tools": READS}], "did not offer its model the turn's tool$"),
        ([{"input": []}], "did not offer its model the turn's tool$"),
        ([{"tools": [GROUP]}, "{cut"], "a request that cannot be read"),
        ([{"tools": [GROUP]}, []], "a request that cannot be read"),
    ],
)
@pytest.mark.parametrize("kind", [Codex, CodexSession])
def test_a_release_that_offers_more_or_cannot_be_read_is_refused_until_put_right(
    tmp_path, kind, requests, why
):
    at = tmp_path / "p"
    backend = kind(cli=_program(at, *requests))
    with pytest.raises(CodexError, match=rf"^codex-cli 1\.0\.0 is not started: .*{why}"):
        asyncio.run(backend(VIEW))
    assert _checks(at) == len(_starts(at)) == 1  # none of the caller's words went out
    (call,) = backend.calls
    assert call["attempts"] == 0 and "is not started" in call["error"]
    _sends(at, {"tools": [GROUP]})
    assert asyncio.run(backend(VIEW)) == "ok"


def test_a_check_that_could_not_be_made_is_an_error_and_no_result(tmp_path, home):
    at = tmp_path / "p"
    backend = Codex(cli=_program(at))
    (at / "fails").touch()
    with pytest.raises(
        CodexError, match=r"^codex-cli 1\.0\.0 could not be checked: .*Not logged in"
    ):
        asyncio.run(backend(VIEW))
    (at / "fails").unlink()
    (at / "more").write_text('["wiki"]')  # a server of the machine's, which would be in the check
    with pytest.raises(CodexError, match="'wiki', so nothing was sent"):
        asyncio.run(backend(VIEW))
    assert _checks(at) == 1
    assert [p.name for p in (home / "checks").iterdir()] == ["codex.lock"]
    (at / "more").unlink()
    assert asyncio.run(backend(VIEW)) == "ok"


def test_a_request_of_another_program_never_shows_that_a_release_may_be_started(tmp_path, home):
    """Any program on the machine can post to the check's address, and only Codex knows the word in its prompt."""
    at = tmp_path / "p"
    forged = {"tools": [GROUP], "prompt": "Reply with OK."}
    backend = Codex(cli=_program(at, forged))
    with pytest.raises(CodexError, match="could not be checked: it sent its model no request"):
        asyncio.run(backend(VIEW))
    assert not list((home / "checks").glob("*.json"))
    for requests, why in (
        ([forged, {"tools": READS}], "did not offer its model the turn's tool"),
        ([{**forged, "tools": [{"name": "exec"}]}, {"tools": [GROUP]}], "did not: exec"),
    ):
        _sends(at, *requests)
        with pytest.raises(CodexError, match=f"is not started: .*{why}$"):
            asyncio.run(backend(VIEW))
    _sends(at, {"tools": [GROUP]})
    assert asyncio.run(backend(VIEW)) == "ok"
    words = [s["prompt"] for s in _starts(at) if s["address"]]
    assert len(set(words)) == len(words) == 4
    assert not any(s["prompt"].split()[-1] in json.dumps(s["argv"]) for s in _starts(at))


def test_a_program_that_asks_nothing_in_time_was_not_checked(tmp_path, monkeypatch):
    at = tmp_path / "p"
    cli = _program(at)
    monkeypatch.setattr(_agent, "CHECK_S", 0.5)
    waits = FAKE.replace("prompt = sys.stdin.read()", "import time; time.sleep(30)")
    Path(cli).write_text(f"#!{sys.executable}\n{waits}")
    with pytest.raises(CodexError, match="sent its model no request: nothing within 0s"):
        asyncio.run(Codex(cli=cli)(VIEW))


def test_a_result_stands_for_what_it_was_made_with_and_nothing_else(tmp_path, monkeypatch):
    """Another model, home, variable, lionagi or program file is checked on its own; a temporary directory of
    the shell's is not a reason to ask again. One backend under another model asks too."""
    at = tmp_path / "p"
    base = {"HOME": "/h", "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "KEY": "a"}
    cli = _program(at)

    def asks(model="a", **env) -> int:
        before = _checks(at)
        asyncio.run(Codex(cli=cli, model=model, env={**base, **env})(VIEW))
        return _checks(at) - before

    assert asks() == 1
    assert asks() == asks(TMPDIR=str(tmp_path)) == 0
    assert asks(model="b") == asks(HOME="/i") == asks(CODEX_HOME="/c") == asks(KEY="b") == 1
    with monkeypatch.context() as m:
        m.setattr(codex_mod, "__version__", "another")
        assert asks() == 1
    assert asks() == 0
    os.utime(cli, ns=(1, 1))
    assert asks() == 1
    (at / "release").write_text("codex-cli 1.0.1")
    assert asks() == 1
    backend = Codex(cli=cli, model="a", env={**base, "KEY": "c"})
    for model in ("a", "b", "b"):
        backend.model = model
        asyncio.run(backend(VIEW))
    assert _checks(at) == 10


def test_a_backend_kept_open_asks_again_when_the_day_is_over(tmp_path, monkeypatch):
    at = tmp_path / "p"
    backend = Codex(cli=_program(at))
    asyncio.run(backend(VIEW))
    later = _kept.time.time() + _kept.KEPT_S + 1
    monkeypatch.setattr(_kept, "_now", lambda: later)
    monkeypatch.setattr(codex_mod.time, "time", lambda: later)
    asyncio.run(backend(VIEW))
    assert _checks(at) == 2


@pytest.mark.parametrize("kind", [Codex, CodexSession])
def test_a_call_under_way_goes_to_the_file_that_was_checked_for_it(tmp_path, kind):
    """An upgrade puts another file in place while a call is made, and a second call has that file refused."""
    old, new, link = tmp_path / "old", tmp_path / "new", tmp_path / "codex"
    link.symlink_to(_program(old))
    upgrade = _program(new, {"tools": [GROUP, {"name": "exec"}]}, release="codex-cli 1.0.1")
    backend = kind(cli=str(link))
    lists = backend._others

    async def upgraded(argv, scratch, *args, **given):
        if Path(argv[0]).parent == old and not given and os.readlink(link) != upgrade:
            link.unlink()
            link.symlink_to(upgrade)
            with pytest.raises(CodexError, match="1.0.1 is not started"):
                await backend(VIEW)
        return await lists(argv, scratch, *args, **given)

    backend._others = upgraded
    assert asyncio.run(backend(VIEW)) == "ok"
    assert [s["address"] is None for s in _starts(old)] == [False, True]
    assert [s["address"] is None for s in _starts(new)] == [False]
