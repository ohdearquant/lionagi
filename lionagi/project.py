"""A directory's profiles and flows, and the runs made with them (ADR-0167 D2).

The command line and the MCP server are programs over this module, and a program of your own can be another.

The files are in the directory's `.lionagi`, or in lionagi's home when it has none: `profiles.toml`, with a
table `[profile.<name>]` for each way to set up a model, `flows.toml`, with the flows (ADR-0156 D5), and
`runs.db`, the store of what ran. The tools of a profile work in the directory itself.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lionagi import _paths
from lionagi.conversation.model import iModel
from lionagi.handlers import BUILTIN, builtin, web
from lionagi.runtime import Actor, Entry, Profile, Run, RunRequest, SqliteStore
from lionagi.runtime.chat import chat
from lionagi.runtime.flow import Ended, Flow, flow_from, run_flow

__all__ = ("TOOLS", "Project", "ProjectError", "Settings")

_STEP = "project-step"  # the actor of a flow's steps, which `runs` leaves out
TOOLS = (*BUILTIN, "bash", "web_fetch")  # every tool a profile may name


class ProjectError(ValueError):
    """A project that cannot be used as its files are, or a profile it does not have."""


@dataclass(frozen=True)
class Settings:
    """A `[profile.<name>]` table. `options` are the keywords of `iModel` and `bounds` those of a run."""

    description: str = ""
    model: str | None = None  # None: the one the settings of lionagi name
    system: str = ""
    tools: tuple[str, ...] = ()
    options: dict[str, Any] = field(default_factory=dict)
    bounds: dict[str, float] = field(default_factory=dict)


_KEYS = {
    "description": (str, "a text"),
    "model": (str, "a text, such as 'openai/gpt-5.4'"),
    "system": (str, "a text"),
    "tools": (list, f"a list of {', '.join(TOOLS)}"),
    "options": (dict, "a table of options of the model"),
    "bounds": (dict, "a table of the bounds of a run"),
}


class Project:
    """The profiles, flows and runs of `directory`. Close it, or use it in a `with`."""

    def __init__(self, directory: str | os.PathLike[str] = ".") -> None:
        self.directory = Path(directory).resolve()
        if not self.directory.is_dir():
            raise ProjectError(f"{directory} is no directory")
        own = self.directory / ".lionagi"
        self.folder = own if own.is_dir() else _paths.LIONAGI_HOME
        self._store: SqliteStore | None = None
        self._models: dict[str, iModel] = {}

    def __enter__(self) -> Project:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._store is not None:
            self._store.disconnect()
            self._store = None

    @property
    def store(self) -> SqliteStore:
        """The store in `runs.db`, which is made when it is first asked for."""
        if self._store is None:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            ignored = self.folder / ".gitignore"
            if self.folder.parent == self.directory and not ignored.exists():
                ignored.write_text("runs.db*\n")  # the conversations are not the repository's
            self._store = SqliteStore(self.folder / "runs.db")
        return self._store

    def profiles(self) -> dict[str, Settings]:
        """The profiles of `profiles.toml`, read now. A key or a value it cannot have is refused."""
        path = self.folder / "profiles.toml"
        tables = _tables(path, "profile")
        return {name: _settings(f"{path}: [profile.{name}]", t) for name, t in tables.items()}

    def flows(self) -> dict[str, Flow]:
        """The flows of `flows.toml`, read now."""
        names = _tables(self.folder / "flows.toml", "flow")
        return {name: flow_from(self.folder, name) for name in names}

    def settings(self, profile: str | None, model: str | None = None) -> Settings:
        """Those of `profile`, or with None those of a model with no instructions and no tools. `model`
        takes the place of the profile's."""
        if profile is None:
            found = Settings()
        elif (found := (held := self.profiles()).get(profile)) is None:
            raise ProjectError(
                f"{self.folder / 'profiles.toml'}: no [profile.{profile}]; "
                f"there is {', '.join(held) or 'none'}"
            )
        return found if model is None else replace(found, model=model)

    @asynccontextmanager
    async def _cast(
        self, name: str, settings: Settings, *, plain: bool, actor: str = "project"
    ) -> AsyncIterator[tuple[Actor, Profile, Any]]:
        actor_ = Actor(actor, store=self.store)
        builtin(actor_, self.directory, enable=[t for t in settings.tools if t != "web_fetch"])
        web(actor_, fetch="web_fetch" in settings.tools)
        profile = Profile(
            name,
            system=settings.system,
            language="plain" if plain else "core",
            defaults=dict(settings.bounds),
        )
        # one for each way a model is described, so that runs at once share its `concurrency_limit`
        described = json.dumps([settings.model, settings.options], sort_keys=True, default=str)
        if (model := self._models.get(described)) is None:
            model = self._models[described] = iModel(model=settings.model, **settings.options)
        specs = [actor_.handlers[spec].spec for spec in actor_.subset(profile)]
        backend = model.backend(specs=specs, actor=actor_ if settings.tools else None)
        async with model._slots or nullcontext():
            try:
                yield actor_, profile, backend
            finally:
                model.learned(backend)

    def cast(self, name: str) -> Any:
        """The actor, profile and backend of one run of a profile: what `run_flow` takes as its `cast`."""
        return self._cast(name, self.settings(name), plain=False, actor=_STEP)

    async def run(
        self,
        text: str,
        profile: str | None = None,
        *,
        model: str | None = None,
        opened: Callable[[str], None] = lambda run_id: None,
        say: Callable[[Entry], None] = lambda entry: None,
    ) -> Run:
        """One run of a profile on `text`, whose output is the model's answer. `opened` is given its id as
        it starts, and `say` each entry of its record as it lands."""
        settings = self.settings(profile, model)
        plain, said = not settings.tools, 0

        def flush(run: Run) -> None:
            nonlocal said
            while said < len(run.record):
                said += 1
                say(run.record.by_seq(said - 1))

        async with self._cast(profile or "default", settings, plain=plain) as (actor, hat, backend):

            def landed(event: Any) -> None:  # the actor is this run's alone
                if event.kind == "run.started":
                    opened(event.payload["run"])
                if (run := actor.runs.get(event.payload.get("run"))) is not None:
                    flush(run)

            actor.bus.subscribe("*", landed)
            run = await actor.run(hat, RunRequest(inputs=(text,), answer=not plain), backend)
            flush(run)
            return run

    async def chat(
        self,
        ask: Callable[[], Awaitable[str | None]],
        profile: str | None = None,
        *,
        model: str | None = None,
        say: Callable[[Entry], None] = lambda entry: None,
        resume: str | None = None,
    ) -> Run | None:
        """A conversation with a profile (`lionagi.runtime.chat`). With `resume` it goes on from that run."""
        settings = self.settings(profile, model)
        history = () if resume is None else await self.store.history(resume)
        if resume is not None and not history:
            raise ProjectError(f"{resume} holds no conversation to go on from")  # a flow's id
        cast = self._cast(profile or "default", settings, plain=not settings.tools)
        async with cast as (actor, hat, backend):
            return await chat(actor, hat, backend, ask, say=say, history=history, replays=resume)

    async def flow(
        self,
        name: str,
        variables: Mapping[str, str] | None = None,
        *,
        opened: Callable[[str, str], None] = lambda what, run_id: None,
    ) -> Ended:
        """Runs `[flow.<name>]`. `opened` is given the flow's id first and then that of each step's run."""
        flow = flow_from(self.folder, name)
        for step in flow.steps:
            self.settings(
                step.profile
            )  # a profile that is missing refuses the flow before it starts
        return await run_flow(
            self.store, flow, dict(variables or {}), lambda step: self.cast(step), opened=opened
        )

    async def runs(self, limit: int = 20, *, flows: bool = True) -> list[dict[str, Any]]:
        """The latest runs, and flows unless `flows` is False, the last first. The steps of a flow are in its
        `result`."""
        hidden = {_STEP} if flows else {_STEP, "flow"}
        kept: list[dict[str, Any]] = []
        size, last = max(limit, 50), None
        while len(kept) < limit:
            page = await self.store.runs(limit=size, before=last)
            kept += [_row(row) for row in page if row["actor"] not in hidden]
            if len(page) < size:
                break
            last = page[-1]["id"]
        return kept[:limit] if limit > 0 else []

    async def result(self, run_id: str) -> dict[str, Any]:
        """A run with its output, and the steps of a flow. `outcome` is None until it ends, and stays so when
        its process was killed."""
        row = _row(await self.store.result(run_id))
        steps = await self.store.steps(run_id)
        return row | ({"steps": [_step(s) for s in steps]} if steps else {})


def _tables(path: Path, kind: str) -> dict[str, dict[str, Any]]:
    """The `[<kind>.<name>]` tables of a file by name, and none of a file that is not there."""
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ProjectError(f"{path}: {e}") from None
    tables = doc.pop(kind, {})
    if doc or not isinstance(tables, dict) or not all(isinstance(t, dict) for t in tables.values()):
        raise ProjectError(f"{path}: it holds [{kind}.<name>] tables and nothing else")
    return tables


def _settings(where: str, table: dict[str, Any]) -> Settings:
    for key, value in table.items():
        if key not in _KEYS:
            raise ProjectError(f"{where} {key!r}: a profile holds {', '.join(_KEYS)}")
        kind, what = _KEYS[key]
        if not isinstance(value, kind) or key == "tools" and not all(t in TOOLS for t in value):
            raise ProjectError(f"{where} {key} is {what}, not {value!r}")
    return Settings(**{**table, "tools": tuple(table.get("tools", ()))})


def _time(ms: int | None) -> str | None:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, UTC).isoformat(" ", "seconds")


def _row(row: dict[str, Any]) -> dict[str, Any]:
    kept = {key: row[key] for key in ("id", "profile", "outcome", "error", "turns", "cost")}
    output = None if row["output"] is None else json.loads(row["output"])
    return kept | {
        "started": _time(row["started"]),
        "ended": _time(row["ended"]),
        "output": output,
    }


def _step(row: dict[str, Any]) -> dict[str, Any]:
    kept = {key: row[key] for key in ("name", "profile", "run_id", "outcome")}
    return kept | {"inputs_from": json.loads(row["inputs_from"])}
