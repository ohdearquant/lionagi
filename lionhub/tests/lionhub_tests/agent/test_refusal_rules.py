# Copyright (c) 2023-2026, LionAGI contributors
# SPDX-License-Identifier: Apache-2.0

"""The refusal rules of the ``guards:`` settings block."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent import refusal_rules as module
from lionhub.agent.refusal_rules import COMMIT_WRITING_COMMANDS, parse_refusal_rules

UTC = dt.UTC
# Thursday 2026-12-03; New York is five hours behind UTC that day.
OPEN = dt.datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
AT_START = dt.datetime(2026, 12, 3, 14, 0, tzinfo=UTC)
LAST_MINUTE = dt.datetime(2026, 12, 3, 21, 59, tzinfo=UTC)
AT_END = dt.datetime(2026, 12, 3, 22, 0, tzinfo=UTC)
SATURDAY = dt.datetime(2026, 12, 5, 15, 0, tzinfo=UTC)

WINDOW = {
    "name": "office",
    "commands": ["git push", "gh pr merge"],
    "days": ["mon", "tue", "wed", "thu", "fri"],
    "start": "09:00",
    "end": "17:00",
    "timezone": "America/New_York",
    "note": "Push after five.",
}

# Secret-shaped values are built at run time so the file itself holds none.
ANTHROPIC = "sk-" + "ant-" + "a1B2" * 8
OPENAI = "sk-" + "proj-" + "Z9y8" * 6
GITHUB = "gh" + "p_" + "Q" * 36
GITHUB_FINE = "github" + "_pat_" + "Q1" * 20
SLACK = "xo" + "xb-" + "1234567890-abc"
AWS = "AK" + "IA" + "Q" * 16
GOOGLE = "AI" + "za" + "B" * 35
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----"
PEM_PLAIN = "-----BEGIN " + "PRIVATE KEY-----"

GOOD = "sample-person@project.example"
OTHER = "other-person@project.example"


def _rules(**guards):
    return parse_refusal_rules(guards)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- command_windows -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin main",
        "/usr/bin/git push",
        "command git push",
        "builtin git push",
        "env A=1 git push",
        "env -u HOME git push",
        "/usr/bin/env -C /tmp git push",
        "nohup git push",
        "time git push",
        "exec git push",
        "sudo -u root git push",
        "sudo -E git push",
        "xargs -n 1 git push",
        "echo x | git push",
        "( git push )",
        "{ git push; }",
        "echo $(git push)",
        "echo `git push`",
        "true && git push",
        "true;git push",
        "true\ngit push",
        "bash -c 'git push'",
        "sh -lc 'git push origin'",
        "zsh -o errexit -c 'git push'",
        "eval git push",
        "git -C repo push",
        "git -c a.b=c push",
        "! git push",
        "A=1 git push",
        "gh pr merge 12",
        "git push > out.txt",
        'echo "$(git push)"',
        'x="$(git push)"',
        'echo "`git push`"',
        "cat <<EOF\n$(git push)\nEOF",
        "cat <<'EOF'\nit's done\nEOF\ngit push",
        "ls # don't\ngit push",
        "sudo --user root git push",
        "bash <<EOF\ngit push\nEOF",
        "bash <<'EOF'\ngit push\nEOF",
        "sh -s <<EOF\ngit push\nEOF",
        "sudo zsh -x <<-EOF\n\tgit push\n\tEOF",
        "bash /dev/stdin <<EOF\ngit push\nEOF",
        "bash /dev/fd/0 <<EOF\ngit push\nEOF",
        "sh /proc/self/fd/0 arg <<EOF\ngit push\nEOF",
        "bash -- /dev/stdin <<EOF\ngit push\nEOF",
    ],
)
def test_a_named_command_is_refused_inside_the_window_however_it_is_written(command):
    refusal = _rules(command_windows=[WINDOW]).check(command=command, now=OPEN)

    assert refusal is not None and refusal.rule == "command_windows"
    assert refusal.message.startswith("refused by guards.command_windows[office]: ")
    assert refusal.message.endswith(" Push after five.")


@pytest.mark.parametrize(
    "command",
    [
        "echo git push",
        "echo 'git push'",
        "git pushx",
        "git log --grep push",
        "gitk push",
        "legit push",
        "gh pr view 12",
        "git status",
        "echo '$(git push)'",
        "cat <<'EOF'\n$(git push)\nEOF",
        "cat <<EOF\ngit push\nEOF",
        'echo "first line\ngit push"',
        "ls # don't git push",
        "bash script.sh <<EOF\ngit push\nEOF",
        "bash -c 'cat' <<EOF\ngit push\nEOF",
        "bash ./stdin <<EOF\ngit push\nEOF",
        "bash -- script.sh <<EOF\ngit push\nEOF",
    ],
)
def test_a_command_that_only_mentions_a_named_one_is_not_refused(command):
    assert _rules(command_windows=[WINDOW]).check(command=command, now=OPEN) is None


@pytest.mark.parametrize(
    ("now", "refused"),
    [(AT_START, True), (OPEN, True), (LAST_MINUTE, True), (AT_END, False), (SATURDAY, False)],
    ids=["start", "inside", "last-minute", "end", "saturday"],
)
def test_the_window_runs_from_its_start_up_to_its_end_on_its_days(now, refused):
    refusal = _rules(command_windows=[WINDOW]).check(command="git push", now=now)

    assert (refusal is not None) is refused


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ('git push "unclosed', True),
        ("/usr/bin/git -C repo push 'unclosed", True),
        ('gh pr merge 12 "unclosed', True),
        ('echo "unclosed', False),
        ('git status "unclosed', False),
        ("cat <<EOF\nnever closed", False),
    ],
)
def test_an_unreadable_command_refuses_in_a_window_only_if_it_names_a_listed_one(command, names):
    rules = _rules(command_windows=[WINDOW])

    inside = rules.check(command=command, now=OPEN)
    assert (inside is not None) is names
    if names:
        assert "cannot be read" in inside.message
    assert rules.check(command=command, now=AT_END) is None


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF' > notes.txt\nit's here\nEOF",
        "cat <<-EOF\n\tit's here\n\tEOF",
        "python - <<EOF\nprint('it''s')\nEOF",
        'git commit -m "first line\n\nit\'s the second"',
        "echo 'one\ntwo' && echo \"three\nfour\"",
        "ls  # it's a comment",
    ],
)
def test_here_documents_multi_line_strings_and_comments_are_split(command):
    assert module._segments(command)


def test_a_window_never_crosses_midnight():
    with pytest.raises(ConfigurationError, match="never crosses midnight"):
        _rules(command_windows=[{**WINDOW, "start": "22:00", "end": "06:00"}])
    with pytest.raises(ConfigurationError, match="never crosses midnight"):
        _rules(command_windows=[{**WINDOW, "start": "09:00", "end": "09:00"}])


def test_an_unquoted_time_is_refused_with_what_yaml_made_of_it():
    import yaml

    window = yaml.safe_load("start: 17:00")
    assert window["start"] == 1020
    with pytest.raises(ConfigurationError, match="1020"):
        _rules(command_windows=[{**WINDOW, **window, "start": window["start"]}])


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"days": ["funday"]}, "days"),
        ({"days": []}, "days"),
        ({"timezone": "Mars/Olympus"}, "timezone"),
        ({"timezone": None}, "timezone"),
        ({"commands": []}, "commands"),
        ({"commands": [""]}, "commands"),
        ({"name": ""}, "name"),
        ({"start": "9:00"}, "start"),
        ({"end": "24:00"}, "end"),
        ({"color": "red"}, "unknown keys"),
    ],
)
def test_a_malformed_window_is_refused(change, match):
    with pytest.raises(ConfigurationError, match=match):
        _rules(command_windows=[{**WINDOW, **change}])


# --- commit_author -------------------------------------------------------------------------------

# A stand-in for git that records how it was called and answers `git var` from an `ident` file in
# the directory it resolves, so where the identity was asked is part of every assertion.
FAKE_GIT = """
import json, os, sys
with open(os.environ["FAKE_GIT_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
args, where = sys.argv[1:], os.getcwd()
while args and args[0] != "var":
    if args[0] == "-C":
        where, args = os.path.join(where, args[1]), args[2:]
    else:
        args = args[1:]
ident = os.path.join(where, "ident")
if not os.path.exists(ident):
    sys.exit(128)
with open(ident) as handle:
    print(handle.read().strip() + " 1700000000 +0000")
"""


@dataclass
class Repo:
    work: Path
    env: dict[str, str]
    log: Path

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def check(self, command: str, cwd: Path | None = None):
        rules = _rules(commit_author={"email_sha256": _sha(GOOD), "note": "Use the work account."})
        return rules.check(command=command, cwd=str(cwd or self.work), env=self.env)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git = tmp_path / "fake_git.py"
    git.write_text(FAKE_GIT)
    monkeypatch.setattr(module, "_GIT_PROGRAM", (sys.executable, str(git)))
    work = tmp_path / "work"
    (work / "other").mkdir(parents=True)
    (work / "ident").write_text(f"Sample Person <{GOOD.upper()}>")
    (work / "other" / "ident").write_text(f"Other Person <{OTHER}>")
    (work / "empty").mkdir()
    log = tmp_path / "git.log"
    env = {"PATH": os.environ.get("PATH", ""), "FAKE_GIT_LOG": str(log)}
    return Repo(work, env, log)


def test_a_commit_under_the_configured_identity_passes(repo):
    assert repo.check("git commit -m done") is None

    calls = repo.calls()
    assert [call["argv"] for call in calls] == [
        ["var", "GIT_AUTHOR_IDENT"],
        ["var", "GIT_COMMITTER_IDENT"],
    ]
    assert {os.path.realpath(call["cwd"]) for call in calls} == {os.path.realpath(repo.work)}


@pytest.mark.parametrize("writer", sorted(COMMIT_WRITING_COMMANDS))
def test_every_commit_writing_command_is_checked(repo, writer):
    refusal = repo.check(f"git {writer} x", cwd=repo.work / "other")

    assert refusal is not None and refusal.rule == "commit_author"
    assert "author email (othe…[28 chars])" in refusal.message
    assert OTHER not in refusal.message
    assert refusal.message.endswith(" Use the work account.")


def test_the_identity_is_asked_where_the_commit_runs(repo):
    assert repo.check("cd other && git commit -m x") is not None
    assert repo.check("cd other; cd .. && git commit -m x") is None

    repo.log.unlink()
    assert repo.check("git -C other commit -m x") is not None
    assert repo.calls()[0]["argv"] == ["-C", "other", "var", "GIT_AUTHOR_IDENT"]

    repo.log.unlink()
    assert repo.check("git --git-dir=.git --work-tree=. commit -m x") is None
    assert repo.calls()[0]["argv"] == [
        "--git-dir=.git",
        "--work-tree=.",
        "var",
        "GIT_AUTHOR_IDENT",
    ]

    for moved in ("env -C other", "env --chdir=other", "sudo -D other"):
        repo.log.unlink()
        assert repo.check(f"{moved} git commit -m x") is not None
        assert os.path.realpath(repo.calls()[0]["cwd"]) == os.path.realpath(repo.work / "other")


@pytest.mark.parametrize(
    "command",
    [
        "cd $HOME && git commit -m x",
        "cd - && git commit -m x",
        "cd && git commit -m x",
        "cd *er && git commit -m x",
        "pushd other; popd; git commit -m x",
        "env -C $HOME git commit -m x",
    ],
)
def test_a_move_to_a_directory_not_written_out_refuses(repo, command):
    refusal = repo.check(command)

    assert refusal is not None and "not written out" in refusal.message


@pytest.mark.parametrize(
    "command",
    [
        f"GIT_AUTHOR_EMAIL={OTHER} git commit -m x",
        f"export GIT_COMMITTER_EMAIL={OTHER}; git commit -m x",
        "env GIT_AUTHOR_NAME=x git commit -m x",
        f"EMAIL={OTHER} git commit -m x",
        "GIT_CONFIG_GLOBAL=/tmp/c git commit -m x",
        f"git -c user.email={OTHER} commit -m x",
        "git -c user.name=x commit -m x",
        "git -c author.email=x commit -m x",
        f"git commit --author='Other <{OTHER}>' -m x",
        f"git config user.email {OTHER} && git commit -m x",
        "git config --local User.Name x; git commit -m x",
    ],
)
def test_a_command_that_sets_the_identity_itself_refuses_without_asking_git(repo, command):
    refusal = repo.check(command)

    assert refusal is not None and "sets the commit identity itself" in refusal.message
    assert repo.calls() == []


@pytest.mark.parametrize(
    "command",
    [
        "GIT_DIR=/elsewhere/.git git commit -m x",
        "export GIT_WORK_TREE=/elsewhere; git commit -m x",
        "env GIT_DIR=/elsewhere/.git git commit -m x",
        "GIT_COMMON_DIR=/elsewhere git commit -m x",
    ],
)
def test_a_command_that_moves_the_repository_refuses_without_asking_git(repo, command):
    refusal = repo.check(command)

    assert refusal is not None and "moves the repository" in refusal.message
    assert repo.calls() == []


def test_a_command_that_writes_no_commit_asks_nothing(repo):
    assert repo.check("git status && git log -1") is None
    assert repo.check("GIT_AUTHOR_EMAIL=x git log") is None
    assert repo.check("GIT_DIR=x git log") is None
    assert repo.calls() == []


def test_a_commit_whose_identity_cannot_be_resolved_refuses(repo, monkeypatch):
    missing = repo.check("cd nowhere && git commit -m x")
    unnamed = repo.check("git commit -m x", cwd=repo.work / "empty")
    monkeypatch.setattr(module, "_GIT_PROGRAM", (str(repo.work / "empty" / "git"),))
    no_git = repo.check("git commit -m x")

    assert missing is not None and "does not exist" in missing.message
    assert unnamed is not None and "could not name the commit's author" in unnamed.message
    assert no_git is not None and "could not name the commit's author" in no_git.message


def test_an_unreadable_command_refuses_only_when_it_mentions_git(repo):
    refusal = repo.check('git commit -m "unclosed')

    assert refusal is not None and "cannot be read" in refusal.message
    assert repo.check('echo "unclosed') is None
    assert repo.calls() == []


def test_the_configured_hash_must_be_a_sha256():
    with pytest.raises(ConfigurationError, match="64 hex"):
        _rules(commit_author={"email_sha256": GOOD})
    with pytest.raises(ConfigurationError, match="64 hex"):
        _rules(commit_author={})


# --- secrets -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", [ANTHROPIC, OPENAI, GITHUB, GITHUB_FINE, SLACK, AWS, GOOGLE, PEM, PEM_PLAIN]
)
def test_a_secret_shaped_value_is_refused_and_masked(value):
    rules = _rules(secrets={"note": "Read it from the keychain."})

    in_text = rules.check(texts=[f"config = '{value}'\n"])
    in_command = rules.check(command=f"curl -H 'x: {value}' https://example.invalid")

    for refusal in (in_text, in_command):
        assert refusal is not None and refusal.rule == "secrets"
        assert value not in refusal.message
        assert f"({value[:4]}…[{len(value)} chars])" in refusal.message
        assert refusal.message.endswith(" Read it from the keychain.")


@pytest.mark.parametrize(
    "text",
    [
        "the task-force met",
        "risk-adjusted-return-for-the-whole-portfolio",
        "mask-ant-" + "a" * 30,
        "AKIA",
        "AKIA alone",
        "X" + AWS,
        "-----BEGIN PUBLIC KEY-----",
        "-----BEGIN CERTIFICATE-----",
        "sk-short",
        "ghp_short",
        "xoxb-1",
    ],
)
def test_text_that_only_looks_like_a_secret_is_not_refused(text):
    assert _rules(secrets=None).check(texts=[text], command=f"echo {text!r}") is None


def test_a_here_document_body_is_still_read_as_text():
    rules = _rules(secrets=None, addresses=None)

    secret = rules.check(command=f"cat <<'EOF' > key.txt\nKEY = '{ANTHROPIC}'\nEOF")
    address = rules.check(command=f"cat <<EOF > notes.txt\nwrite to {OTHER}\nEOF")

    assert secret is not None and secret.rule == "secrets"
    assert address is not None and address.rule == "addresses"


def _patch(lines: str) -> str:
    return f"*** Begin Patch\n*** Update File: config.py\n@@ def load():\n{lines}\n*** End Patch"


def test_a_patch_is_read_for_what_it_adds():
    rules = _rules(secrets=None, addresses=None)
    removed = _patch(f"-KEY = '{ANTHROPIC}'\n+KEY = env('KEY')")
    added = _patch(f"-KEY = env('KEY')\n+KEY = '{ANTHROPIC}'")
    context = _patch(f" OLD = '{ANTHROPIC}'\n-x = 1\n+x = 2")
    new_file = f"*** Begin Patch\n*** Add File: {OTHER}.txt\n+hello\n*** End Patch"

    assert rules.check(texts=[removed]) is None
    assert rules.check(texts=[added]) is not None
    assert rules.check(texts=[context]) is None
    assert rules.check(texts=[new_file]).rule == "addresses"
    assert rules.check(command=f"apply_patch <<'EOF'\n{removed}\nEOF") is None
    assert rules.check(command=f"apply_patch <<'EOF'\n{added}\nEOF") is not None
    # Outside a patch a line that starts with a dash is ordinary text.
    assert rules.check(texts=[f"-KEY = '{ANTHROPIC}'"]) is not None


def test_a_rule_is_off_until_its_key_is_written():
    assert not parse_refusal_rules({})
    assert not parse_refusal_rules(None)
    assert parse_refusal_rules({}).check(texts=[ANTHROPIC, f"to {OTHER}"]) is None
    assert parse_refusal_rules({"secrets": None}).check(texts=[ANTHROPIC]) is not None


# --- addresses -----------------------------------------------------------------------------------


def test_an_address_outside_the_allow_list_is_refused_and_masked():
    rules = _rules(addresses={"allow": [GOOD, "@team.example"], "note": "Use a role address."})

    refusal = rules.check(texts=[f"Contact: {OTHER}"])
    assert refusal is not None and refusal.rule == "addresses"
    assert OTHER not in refusal.message
    assert f"(othe…[{len(OTHER)} chars])" in refusal.message
    assert refusal.message.endswith(" Use a role address.")

    assert rules.check(texts=[f"Contact: {GOOD.upper()}"]) is None
    assert rules.check(texts=["Contact: anyone@team.example"]) is None
    assert rules.check(texts=["Contact: anyone@sub.team.example"]) is not None
    assert rules.check(command=f"git log --author={OTHER}") is not None


@pytest.mark.parametrize(
    "text",
    [
        "git clone git@github.com:org/repo.git",
        "ssh://git@host.example/repo",
        "https://user@host.example/path",
        "pip install pkg@1.0",
        "name@localhost",
    ],
)
def test_a_remote_or_a_url_user_is_not_an_address(text):
    assert _rules(addresses=None).check(texts=[text]) is None


@pytest.mark.parametrize("entry", ["team.example", "@", "not an address", 7])
def test_the_allow_list_takes_addresses_and_domains_only(entry):
    with pytest.raises(ConfigurationError, match="allow"):
        _rules(addresses={"allow": [entry]})


# --- the settings block --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("guards", "match"),
    [
        ({"destructive": False}, "always on"),
        ({"destructive": True}, "always on"),
        ({"secret": None}, "unknown key"),
        ({"secrets": {"allow": []}}, "unknown keys"),
        ({"secrets": {"note": 3}}, "note must be text"),
        ({"command_windows": {}}, "list of windows"),
        ([], "must be a mapping"),
    ],
)
def test_a_malformed_guards_block_is_refused(guards, match):
    with pytest.raises(ConfigurationError, match=match):
        parse_refusal_rules(guards)


def test_a_settings_error_names_the_key_and_the_file():
    with pytest.raises(ConfigurationError) as own:
        parse_refusal_rules({"stray": 1}, global_file="user-settings.yaml")
    assert "'stray'" in str(own.value) and "user-settings.yaml" in str(own.value)

    with pytest.raises(ConfigurationError) as project:
        parse_refusal_rules(
            {}, {"addresses": {"allow": [GOOD]}}, project_file="project-settings.yaml"
        )
    assert "addresses.allow" in str(project.value)
    assert "project-settings.yaml" in str(project.value)


def test_a_project_layer_adds_refusals_and_never_loosens():
    project = {"command_windows": [WINDOW], "secrets": None, "addresses": {"note": "Project."}}
    rules = parse_refusal_rules({"addresses": {"allow": [GOOD]}}, project)

    assert rules.check(command="git push", now=OPEN) is not None
    assert rules.check(texts=[ANTHROPIC]) is not None
    assert rules.check(texts=[GOOD]) is None
    assert rules.check(texts=[OTHER]).message.endswith(" Project.")

    for key, value in (
        ("commit_author", {"email_sha256": _sha(GOOD)}),
        ("addresses", {"allow": [OTHER]}),
        ("destructive", False),
    ):
        with pytest.raises(ConfigurationError):
            parse_refusal_rules({}, {key: value})


def test_a_check_logs_and_records_nothing(caplog, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rules = _rules(secrets=None, addresses=None, command_windows=[WINDOW])

    with caplog.at_level(logging.DEBUG):
        rules.check(command=f"git push {ANTHROPIC}", texts=[OTHER], now=OPEN)
        rules.check(texts=[ANTHROPIC, OTHER])

    assert caplog.records == []
    assert list(tmp_path.iterdir()) == []
    assert not any(name == "logging" for name in vars(module))


# --- a secure agent ------------------------------------------------------------------------------


async def test_a_secure_agent_applies_the_rules_of_the_users_settings(tmp_path, monkeypatch):
    from lionagi.protocols.generic.event import EventStatus
    from lionhub.agent.factory import create_agent
    from lionhub.agent.gate import GateDeniedError
    from lionhub.agent.spec import AgentSpec

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    (tmp_path / ".lionagi").mkdir()
    (tmp_path / ".lionagi" / "settings.yaml").write_text(
        "guards:\n  secrets:\n    note: Read it from the keychain.\n"
    )
    target = tmp_path / "config.py"

    branch = await create_agent(AgentSpec.coding(cwd=str(tmp_path)), load_settings=False)
    call = await branch.acts.invoke(
        {
            "function": "editor",
            "arguments": {"action": "write", "file_path": str(target), "content": ANTHROPIC},
        }
    )

    assert call.status is EventStatus.FAILED
    assert isinstance(call.execution.error, GateDeniedError)
    assert call.execution.error.result.control == "guard_refusal_rules"
    assert ANTHROPIC not in str(call.execution.error)
    assert not target.exists()


def test_a_stray_guards_key_stops_a_secure_agent_and_names_the_file(tmp_path, monkeypatch):
    from lionhub.agent.spec import AgentSpec, _wire_secure_guards

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    (tmp_path / ".lionagi").mkdir()
    settings = tmp_path / ".lionagi" / "settings.yaml"
    settings.write_text("guards:\n  secret: {}\n")
    spec = AgentSpec.compose("implementer", tools=["editor"], cwd=str(tmp_path))

    with pytest.raises(ConfigurationError) as raised:
        _wire_secure_guards(spec, str(tmp_path))
    assert "'secret'" in str(raised.value) and str(settings) in str(raised.value)


def test_an_agent_without_rules_registers_no_rules_guard(tmp_path, monkeypatch):
    from lionhub.agent.spec import AgentSpec, _wire_secure_guards

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    spec = AgentSpec.compose("implementer", tools=["editor"], cwd=str(tmp_path))
    _wire_secure_guards(spec, str(tmp_path))

    names = {handler.__name__ for handlers in spec.hook_handlers.values() for handler in handlers}
    assert "guard_refusal_rules" not in names
    assert "guard_destructive" in names
