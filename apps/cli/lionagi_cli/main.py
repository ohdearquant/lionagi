"""`lion <command>`: what a project can run, and what it ran (lionagi ADR-0167 D3).

The answer goes to standard output and everything else to standard error, so the answer can be piped.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from typing import Any

from lionagi.project import Project, ProjectError
from lionagi.runtime import Entry, Kind, StoreError
from lionagi.runtime.chat import line
from lionagi.runtime.flow import FlowError
from lionagi.version import __version__

__all__ = ("main", "parser")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="lion", description="Runs the agents of a lionagi project.")
    top.add_argument("--version", action="version", version=f"lionagi {__version__}")
    where = argparse.ArgumentParser(add_help=False)
    where.add_argument(
        "-C",
        "--dir",
        default=".",
        help="the project, with its files in .lionagi; here when left out",
    )
    who = argparse.ArgumentParser(add_help=False)
    who.add_argument("-p", "--profile", help="a [profile.<name>] of profiles.toml")
    who.add_argument("-m", "--model", help="provider/model, in place of the profile's")
    data = argparse.ArgumentParser(add_help=False)
    data.add_argument("--json", action="store_true", help="print the whole row as JSON")
    commands = top.add_subparsers(dest="command", required=True, metavar="command")

    def command(name: str, act: Any, about: str, *parents: Any) -> argparse.ArgumentParser:
        made = commands.add_parser(name, parents=[where, *parents], help=about, description=about)
        made.set_defaults(act=act)
        return made

    run = command("run", _run, "Give a profile one task and print its answer.", who, data)
    run.add_argument("text", help="the task, or - to read it from standard input")
    run.add_argument("-q", "--quiet", action="store_true", help="do not show the run as it goes")
    talk = command(
        "chat", _chat, "Talk with a profile. An empty line, /quit or Ctrl-D ends it.", who
    )
    talk.add_argument(
        "--resume", metavar="ID", help="go on from a run; `last` is the latest, flows left out"
    )
    flow = command("flow", _flow, "Run a [flow.<name>] of flows.toml and print its output.", data)
    flow.add_argument("name")
    flow.add_argument(
        "--var", action="append", default=[], metavar="NAME=VALUE", help="a variable of the flow"
    )
    command("profiles", _profiles, "List the profiles and the flows of the project.")
    runs = command("runs", _runs, "List the latest runs, the last first.", data)
    runs.add_argument("-n", type=int, default=20, help="how many; 20 when left out")
    show = command("show", _show, "Print a run's outcome and output.", data)
    show.add_argument("id", nargs="?", default="last", help="the latest when left out")
    show.add_argument("--record", action="store_true", help="print every entry of its record too")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        with Project(args.dir) as project:
            return asyncio.run(args.act(project, args))
    except KeyboardInterrupt:
        return 130
    except (ProjectError, FlowError, StoreError) as e:
        _note(f"lion {args.command}: {e}")
    except Exception as e:  # a model that cannot be made or asked; the run's row has it too
        _note(f"lion {args.command}: {type(e).__name__}: {e}")
    return 1


def _note(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _print(value: Any) -> None:
    """A text as it is, and any other output as JSON."""
    if value is not None:
        print(value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False))


def _ended(row: dict[str, Any], as_json: bool) -> int:
    if as_json:
        _print(row)
    elif row["outcome"] == "success":
        _print(row["output"])
    else:
        why = row["error"] or row["output"]
        _note(f"{row['id']} ended {row['outcome']}" + (f": {why}" if why else ""))
    return 0 if row["outcome"] == "success" else 1


def _step(entry: Entry) -> None:
    """A turn that asks for commands, and how each of them ended."""
    if entry.kind is Kind.RESULT:
        _note(
            f"  {'ok' if entry.content.ok else 'no'}  {entry.content.spec}: {entry.content.preview(100)}"
        )
    elif entry.kind is Kind.TEXT and "<lact" in str(entry.content):
        _note(str(entry.content))


async def _run(project: Project, args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.text == "-" else args.text
    say = (lambda entry: None) if args.quiet else _step
    opened = (lambda run_id: None) if args.quiet else (lambda run_id: _note(f"run {run_id}"))
    run = await project.run(text, args.profile, model=args.model, opened=opened, say=say)
    return _ended(await project.result(run.id), args.json)


async def _flow(project: Project, args: argparse.Namespace) -> int:
    variables = {}
    for given in args.var:
        name, equals, value = given.partition("=")
        if not equals:
            raise ProjectError(f"--var {given}: write it as NAME=VALUE")
        variables[name] = value
    ended = await project.flow(
        args.name, variables, opened=lambda what, run_id: _note(f"{what} {run_id}")
    )
    return _ended(await project.result(ended.id), args.json)


async def _chat(project: Project, args: argparse.Namespace) -> int:
    resume = await _latest(project, flows=False) if args.resume == "last" else args.resume
    shown = 0 if resume is None else len(await project.store.history(resume))
    interrupted = False

    async def ask() -> str | None:
        nonlocal interrupted
        try:
            return _typed()
        except KeyboardInterrupt:  # the conversation is closed as by any other end
            interrupted = True
            return None

    def say(entry: Entry) -> None:
        if entry.seq < shown:
            return  # of the conversation it goes on from
        if entry.kind is Kind.TEXT:
            print(f"\n{entry.content}\n", flush=True)
        else:
            _step(entry)

    run = await project.chat(ask, args.profile, model=args.model, say=say, resume=resume)
    if run is not None:
        _note(f"run {run.id}; go on with: lion chat --resume {run.id}")
    return 130 if interrupted else 0


def _typed() -> str | None:
    """The next message. Nothing else runs while the person types, so the loop may wait with it, and Ctrl-C
    is theirs: the loop's own handler would only take it once the line is entered."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return input("> ").strip() or None
    except EOFError:
        return None
    finally:
        signal.signal(signal.SIGINT, before)


async def _latest(project: Project, *, flows: bool = True) -> str:
    rows = await project.runs(1, flows=flows)
    if not rows:
        raise ProjectError(f"{project.folder / 'runs.db'}: nothing ran here yet")
    return rows[0]["id"]


async def _profiles(project: Project, args: argparse.Namespace) -> int:
    for name, settings in project.profiles().items():
        about = [settings.model or "(default model)", *settings.tools]
        print(
            f"{name}  {' '.join(about)}"
            + (f"  {settings.description}" * bool(settings.description))
        )
    for name, flow in project.flows().items():
        print(f"flow {name}  {' > '.join(step.name for step in flow.steps)}")
    return 0


async def _runs(project: Project, args: argparse.Namespace) -> int:
    rows = await project.runs(args.n)
    if args.json:
        _print(rows)
    else:
        for row in rows:
            print(
                row["id"], row["started"][:19], row["outcome"] or "open", row["profile"], sep="  "
            )
    return 0


async def _show(project: Project, args: argparse.Namespace) -> int:
    run_id = await _latest(project) if args.id == "last" else args.id
    row = await project.result(run_id)
    entries = await project.store.history(run_id) if args.record else ()
    if args.json:
        _print(row | ({"record": [line(entry) for entry in entries]} if args.record else {}))
        return 0
    _note(f"{row['id']}  {row['started'][:19]}  {row['outcome'] or 'open'}  {row['profile']}")
    for step in row.get("steps", ()):
        _note(f"  {step['run_id']}  {step['outcome'] or 'open'}  {step['name']}")
    for entry in entries:
        print(line(entry))
    if row["error"]:
        _note(row["error"])
    _print(row["output"])
    return 0
