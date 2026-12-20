"""`lion agent`: an actor's long-running agent built from its directory, served, or run one step at a
time with its evidence landed there (ADR-0013, ADR-0016)."""

from __future__ import annotations

import argparse
import json
import os
import time
import tomllib
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from hub.agent.agent import Agent, AgentError, Budget, Gtd, Wake, claude_code_options, codex_options
from hub.agent.chores import SPAWN_SALIENCE, Bounded, Chores, Outcome
from hub.agent.desk import Desk, Reader
from hub.agent.instruments import GH, GIT, LAUNCHCTL, instruments
from hub.agent.verdicts import Verdicts
from hub.areas import agent_notes, day_spend, partial
from hub.backend import ClaudeCodeSession, Codex, CodexSession, OpenRouter
from hub.guidance import guidance
from hub.hooks import install, load
from hub.khive import Khive, KhiveError, actor_name
from hub.notes import COMMANDS as NOTE_COMMANDS
from hub.notes import KhiveNoteStore
from hub.store import Store
from hub.tools import LocalTree, files, khive_ops
from lion1 import Actor, Profile
from lion1.actor import DEFAULT_HANDLERS

__all__ = (
    "DEFAULT_MODEL",
    "MAX_TURNS",
    "build",
    "chair",
    "land",
    "arm",
    "render",
    "stats",
    "backend_for",
    "agent_main",
)

DEFAULT_MODEL = (
    "deepseek/deepseek-v4.1-flash"  # what a resident runs when neither --model nor its file names one
)
MAX_TURNS = 6  # the turns of one wake, a chair's burst


def _string_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{where} must be a list of strings")
    return value


def _desk_agents_line(agent: Agent) -> str | None:
    """What `lion agent` says once at start about whose mail its desk treats as an agent's; None with
    no front desk. An empty `[desk] agents` is said in words, so a desk that asks, files and answers
    nothing reads as configured that way, not as broken."""
    desk = getattr(agent, "desk", None)  # set by `build` only for a front desk
    if desk is None:
        return None
    if not desk.agents:
        return (
            "desk: no agents are configured ([desk] agents is empty), so the desk asks no sender a "
            "clarify, files no sender's work and answers no sender from the record"
        )
    return f"desk: the agents are the senders matching {', '.join(desk.agents)}"


def build(directory: Path, backend) -> tuple[Chores, Agent]:
    """The agent from its directory: the trusted senders are the floor (owner, steward, itself) plus
    the config's own `trusted` list; the khive client is bounded to read verbs and to those
    recipients and the desks `[desk.routes]` names; mail from anyone else is dropped at the agent's
    gate before any run."""
    cfg = tomllib.loads((directory / "chores.toml").read_text())
    claude_code_options(cfg.get("claude_code"))  # whoever built the backend
    if isinstance(backend, ClaudeCodeSession) and (backend.tools or backend.allowed or backend.mcp_config):
        # `backend_for` builds none; a session handed in with tools would act outside every gate
        raise ValueError("a claude_code session with tools of its own: the model gets none (ADR-0016/D3)")
    codex_options(cfg.get("codex"))
    if isinstance(backend, Codex) and backend.unmeasured:
        # `backend_for` builds none; on an unmeasured CLI release the model may act unseen (ADR-0009/S23)
        raise ValueError("a codex backend built to run an unmeasured CLI release: never served (ADR-0016/D3)")
    # every name the file gives is checked before anything is built (khive.py)
    actor_id = actor_name(cfg.get("actor"), "chores.toml actor")
    actor_name(cfg.get("owner"), "chores.toml owner")
    if cfg.get("steward") is not None:
        actor_name(cfg["steward"], "chores.toml steward")
    trusted_names = _string_list(cfg.get("trusted", []), "chores.toml trusted")
    for name in trusted_names:
        actor_name(name, "chores.toml trusted")
    trusted = frozenset({cfg["owner"], cfg.get("steward"), actor_id, *trusted_names} - {None})
    d = cfg.get("desk") or {}
    routes = dict(d.get("routes", {}))  # the desk forwards to these; `Desk` checks them
    for name in routes.values():
        actor_name(name, "[desk.routes]")
    if routes and not d.get("front", True):  # no Desk would check them, yet they widen the sends
        raise ValueError("[desk.routes] needs the front desk: front = false names no routes")
    agents: list[str] = []
    v = None
    escalate_from: list[str] = []
    verdict_from: list[str] = []
    actor_map: dict = {}
    actor_prefix: dict = {}
    author_actor: dict = {}
    if d and d.get("front", True):
        agents = d.get("agents", [])  # a string would iterate as one-character globs, and "*" admits all
        if not isinstance(agents, list) or not all(isinstance(g, str) and g for g in agents):
            raise ValueError("[desk] agents is a list of globs on a sender's name, e.g. ['builder-*']")
        v = d.get("verdicts")  # `[desk.verdicts]` absent: a verdict notice is listed like any mail
        if v is not None and not v.get("verdict_dir"):
            raise ValueError("[desk.verdicts] names the verdict_dir the review daemon writes its verdicts to")
        escalate_from = _string_list(d.get("escalate_from", []), "[desk] escalate_from")
        for sender in escalate_from:
            actor_name(sender, "[desk] escalate_from")
        verdict_from = _string_list((v or {}).get("from", []), "[desk.verdicts] from")
        for sender in verdict_from:
            actor_name(sender, "[desk.verdicts] from")
        actor_map = dict((v or {}).get("actor_map", {}))
        for actor in actor_map.values():
            actor_name(actor, "[desk.verdicts] actor_map value")
        actor_prefix = dict((v or {}).get("actor_prefix", {}))
        if any(not isinstance(prefix, str) or not prefix for prefix in actor_prefix.values()):
            raise ValueError("[desk.verdicts] actor_prefix values must be non-empty strings")
        author_actor = dict((v or {}).get("author_actor", {}))
        for actor in author_actor.values():
            actor_name(actor, "[desk.verdicts] author_actor value")
    store = Store(Khive(directory, actor_id))  # the runtime's own rows and notes, unbounded (ADR-0025)
    khive = Bounded(store.khive, recipients=trusted | frozenset(routes.values()))
    actor = Actor("chores", privileges={"comm.send"}, store=store)
    if (hooks := directory / "hooks.toml").exists():
        install(actor, load(hooks), directory)
    profiles: dict[str, Profile] = {}
    budget = Budget.load(cfg.get("budget"))  # `[budget]`: the caps, each defaulting to Budget's own
    agent = Agent(
        actor,
        khive,
        backend,
        lambda mail: profiles["wake"],
        state=KhiveNoteStore(store.khive, "agent"),
        # an actor as the chair takes every sender's mail (`[chair] admit = "all"`): the gate would silently
        # shelve a new peer; the guidance still says whose mail is work. Anything else keeps the trusted gate.
        admit=None
        if isinstance(cfg.get("chair"), dict) and cfg["chair"].get("admit") == "all"
        else (lambda m: m is not None and chores.admit(m)),
        owner=cfg["owner"],
        # sweep, route, OUT is three clean turns; a slip (measured: an unquoted dict key) costs one each
        max_turns=MAX_TURNS,
        batch=int(cfg.get("batch", 5)),
        budget=budget,
        # the chair is one conversation for the life of the process: a burst of mail, a plain reply,
        # the next burst in the same run; no wake of its own for what arrives meanwhile
        continuous=isinstance(cfg.get("chair"), dict),
        # `[wake]`: which mail wakes now, which waits for a batch, which is dropped (none = every mail now);
        # the file is re-read while serving, so a cap or a rule edited from outside takes effect
        wake_rules=Wake.load(cfg.get("wake")),
        gtd=Gtd.load(cfg.get("gtd")),  # `[gtd]`: the queue as a wake source and a notification line
        config=directory / "chores.toml",
    )
    reader = None
    if d:  # the owner's box, read through a reader that only reads: the front desk's
        reader = Reader(Khive(Path(d["actor_dir"]), cfg["owner"]))
    chores = Chores(
        agent,
        cfg["owner"],
        cfg.get("steward"),
        instruments(cfg, khive, agent.state),
        directory / "ledger.jsonl",
        trusted=trusted,
        aged_after=int(cfg.get("aged_after", 2)),
        aged_every=cfg.get("aged_every", "every:1h"),
        dead_after=int(cfg.get("dead_after", 3)),
    )
    # the front desk reads the owner's box through that reader; `front = false` builds no front desk
    if d and d.get("front", True):
        chores.digest_every = str(d.get("brief", "every:12h"))  # the digest is the front desk's brief
        agent.desk = Desk(
            agent,
            chores,
            reader,
            directory / "desk.jsonl",
            answers_per_hour=int(d.get("answers_per_hour", 10)),
            clarify_hours=int(d.get("clarify_hours", 24)),
            escalate_from=tuple(escalate_from),
            agents=tuple(agents),
            escalations_per_day=int(d.get("escalations_per_day", 40)),
            routes=routes,
            tasks_per_day=int(d.get("tasks_per_day", 20)),
            admit_replies=d.get("admit_replies") is True,  # on for the boolean only: a string reads as off
            verdicts=None
            if v is None
            else Verdicts(
                verdict_dir=str(v["verdict_dir"]),
                actor_map=actor_map,
                actor_prefix=actor_prefix,
                author_actor=author_actor,
                stub_decisions=frozenset(v.get("stub_decisions", ["ENGINE-UNAVAILABLE"])),
            ),
            verdict_from=tuple(verdict_from),
        )
    profiles["chores"], profiles["reader"] = chores.profiles()
    # `[chair]`: the chair itself is the resident; admitted mail runs under its own hat, not the chores'
    profiles["wake"] = chair(directory, cfg, actor, khive) if "chair" in cfg else profiles["chores"]
    return chores, agent


def chair(directory: Path, cfg: dict, actor: Actor, khive: Bounded) -> Profile:
    """The chair as the resident: what the trusted senders mail is its own work, answered on the
    thread with `send`, with the directory's files, the bounded khive reads and its notes as the
    runtime's tools; `[chair].system` adds the chair's own role text. No chore runs under it. The
    model has no tools of its own (`backend_for`), so what needs git, gh or a click goes back to its
    sender as an ask."""
    if not isinstance(
        cfg["chair"], dict
    ):  # `chair = true` is not a section: name the shape, not an AttributeError
        raise ValueError("[chair] is a table: `[chair]` with an optional `system`")
    specs = files(actor, LocalTree(directory)) | khive_ops(actor, khive) | {"send"}
    specs |= {h.name for h in DEFAULT_HANDLERS} | set(NOTE_COMMANDS)
    tools = (
        f"read(path), list_dir(path), khive_ops(ops) signing as {khive.actor} (these verbs and no other: "
        f"{', '.join(sorted(khive.allowed))}; memory.remember with an explicit salience <= "
        f"{SPAWN_SALIENCE}), send(to, thread, text), note.put(key, value), note.get(key), note.list()"
    )
    senders = ", ".join(sorted(khive.recipients or ()))
    text = guidance("chair", actor=cfg["actor"], owner=cfg["owner"], senders=senders, tools=tools)
    if role := str(cfg["chair"].get("system", "")).strip():
        text += "\n\n" + role
    return Profile(name="chair", specs=frozenset(specs), privileges=frozenset({"comm.send"}), system=text)


def land(directory: Path, name: str, text: str) -> Path:
    """Landing evidence lives in the agent directory where a reader can open it, not on a console:
    `landing/<date>-<name>.txt`, overwritten by the day's latest run of that name."""
    path = directory / "landing" / f"{time.strftime('%Y%m%d')}-{name}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


async def arm(chores: Chores, agent: Agent) -> tuple[int, list[str]]:
    """The landing arm, run once from the agent directory: (1) identity, the actor's own inbox read
    through the bounded client returns rows addressed to it; (2) boundary, write verbs, a call the
    boundary cannot name, mail as an op, a memory above spawn salience and a send to an outsider are
    refused by the client, the client's own denial text quoted. 0 only when both hold."""
    rc, lines = 0, []
    (page,) = await agent.khive.exec('comm.inbox(limit=5, status="all")')
    rows = page.get("messages", []) if isinstance(page, dict) else (page or [])
    mine = [m for m in rows if (m.get("properties") or {}).get("to_actor") == agent.khive.actor]
    lines.append(
        f"identity: {agent.khive.actor} from {agent.khive.cwd}: {len(rows)} row(s), "
        f"{len(mine)} addressed to it"
    )
    if not mine:
        lines.append("identity: FAILED, no row addressed to the actor (seed one with comm.send first)")
        rc = 1
    for probe in (
        'gtd.complete(id="00000000-0000-0000-0000-000000000000")',
        'gtd.transition(id="00000000-0000-0000-0000-000000000000", status="done")',
        'update(id="x", content="y")',
        'x.gtd.complete(id="a")',
        'comm.send(to="email:outsider@example.com", content="arm")',
        'memory.remember(content="arm", salience=0.9)',
    ):
        try:
            await agent.khive.exec(probe)
            lines.append(f"boundary: FAILED, {probe} was not refused")
            rc = 1
        except AgentError as e:
            lines.append(f"boundary: refused {probe}: {e}")
    try:
        await agent.khive.send("email:outsider@example.com", "arm")
        lines.append("boundary: FAILED, a send to an outsider was not refused")
        rc = 1
    except AgentError as e:
        lines.append(f"boundary: refused send to an outsider: {e}")
    lines.append(f"trusted senders: {sorted(chores.trusted)}")
    lines.append(f"programs: gh={GH} git={GIT} launchctl={LAUNCHCTL}")
    # the claude CLI child inherits this process's env and prefers ANTHROPIC_API_KEY when it is set: a
    # resident on the subscription shows both absent (the CLI's own login) or the OAuth token alone
    seen = {
        k: "set" if os.environ.get(k) else "absent" for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
    }
    account = (
        os.environ.get("CC_ACCOUNT") or "unnamed (the CLI's own login)"
    )  # CC_ACCOUNT: the account's name, as whatever launched the agent set it
    lines.append(f"auth env the claude child would inherit: {seen}; account: {account}")
    if seen["ANTHROPIC_API_KEY"] == "set":
        lines.append("auth: FAILED, ANTHROPIC_API_KEY is set; a resident bills the key, not the subscription")
        rc = 1
    return rc, lines


def render(name: str, inst: Any, out: Outcome) -> str:
    """One instrument's outcome as the landing file and the console show it, unvetted, and saying so."""
    control = "ok" if out.control else "FAILED"
    lines = [
        f"{name}: control {control}, {len(out.findings)} finding(s), escalate={out.escalate}, "
        f"count={out.count}, direction {inst.direction}",
        "unvetted: run outside the chore path, so no refusal ran over it (a blank population, predicate, "
        "count or known-positive passes), nothing was sent and no ledger row was written",
        f"answers: {inst.answers}",
        f"known-positive: {out.positive or '(none)'}",
        f"population: {out.population}\npredicate: {out.predicate}",
    ]
    lines += [f"- {f}" for f in out.findings]
    return "\n".join(lines + [out.evidence])


def stats(directory: Path, notes: dict[str, Any] | None = None) -> str:
    """The numbers behind "does a long-running agent save tokens": the day's spend row (model calls,
    tokens in and out, dollars, wakes that ran, mail handled, idle polls at zero) beside the last
    wake's cursor, read from the agent's own notes (`notes` by key, else the store the directory's
    actor writes); nothing is computed that the agent did not write."""
    if notes is None:
        try:
            notes = agent_notes(directory)
        except (KhiveError, ValueError) as e:
            return f"notes unread at {directory}: {e}"
    if not notes:
        return f"no notes at {directory}: the agent has not run from this directory"
    spend = notes.get("spend") if isinstance(notes.get("spend"), dict) else {}
    cost, unknown = day_spend(notes.get("spend"), spend.get("day"))  # the row's own day, as the cap read it
    cursor = notes.get("cursor") if isinstance(notes.get("cursor"), dict) else {}
    tokens = cursor.get("tokens") or {}
    mail = spend.get("mail", 0)
    used = (spend.get("in", 0), spend.get("out", 0))
    lines = [
        f"day {spend.get('day')}: {spend.get('calls', 0)} model call(s), {spend.get('in', 0)} in, "
        f"{spend.get('out', 0)} out, ${cost:.4f}"
        + partial(unknown)
        + f"; {spend.get('runs', 0)} wake(s) with {mail} mail; "
        f"{spend.get('idle', 0)} idle poll(s) at 0 tokens",
        (  # counts are whole numbers as the agent writes them; any other is not divided, an absent one is 0
            "per handled message: not computed, the spend row's counts are not all whole numbers under 2**63"
            if not all(type(n) is int and 0 <= n < 2**63 for n in (mail, *used))
            else f"per handled message: {round(Fraction(sum(used), mail))} tokens"
            if mail
            else "per handled message: no mail handled today"
        ),
        f"last wake {cursor.get('wake')} at {cursor.get('at')}: {cursor.get('outcome')} after "
        f"{cursor.get('turns')} turn(s), {len(cursor.get('mail') or [])} mail, {cursor.get('sent')} sent; "
        f"{tokens.get('calls', 0)} call(s), {tokens.get('in', 0)} in, {tokens.get('out', 0)} out, "
        f"${tokens.get('cost', 0.0):.4f}"
        + partial(tokens.get("unknown", 0))
        + f"; {cursor.get('idle_polls', 0)} idle poll(s) before it",
    ]
    ledger = directory / "ledger.jsonl"
    if ledger.exists():
        rows = [json.loads(ln) for ln in ledger.read_text().splitlines() if ln.strip()]
        answered = sum(1 for r in rows if isinstance(r, dict) and r.get("answered", r.get("control")))
        lines.append(f"ledger: {len(rows)} check(s), {answered} answered, {len(rows) - answered} not")
    desk, day = directory / "desk.jsonl", spend.get("day")
    if desk.exists() and spend and not isinstance(day, str):
        # a day the agent would not have written (none, or not a string) places no desk row on it, as
        # day_spend reads it partial
        lines.append(f"desk: not counted, the spend row's day {day!r} is not a date")
    elif desk.exists() and day:
        rows = [json.loads(ln) for ln in desk.read_text().splitlines() if ln.strip()]
        dated, mine = 0, []  # a row that is no object, or whose `at` is no timestamp, is on no day
        for r in rows:
            try:
                on = datetime.fromisoformat(r["at"]).date().isoformat()
            except (KeyError, TypeError, ValueError):
                continue
            dated += 1
            if on == day:  # the date the timestamp reads as, however it is written
                mine.append(r)
        answered = sum(1 for r in mine if r.get("class") == "answered")
        left = len(mine) - answered
        undated = len(rows) - dated
        lines.append(
            f"desk: {len(mine)} of the owner's message(s) read today, {answered} answered, {left} left"
            + (f", {undated} row(s) with no date not counted" if undated else "")
        )
    return "\n".join(lines)


def backend_for(
    model: str, options: dict | None = None, *, cwd: Path | None = None, codex: dict | None = None
) -> OpenRouter | ClaudeCodeSession | CodexSession:
    """The console and agent backend: DeepSeek models route to CoreWeave, then DeepInfra or Fireworks,
    never the first-party endpoint; other models take OpenRouter's own routing. `claude_code` or
    `claude_code/<model>` is the claude CLI on the subscription, never an API key, on one resumed
    session per run: each turn sends only what the view gained, so the prefix caches (the chat shape
    resent the whole transcript every turn). `options` is the config's `[claude_code]` table:
    `timeout` seconds a turn may take (a turn of real work can run past the default, 300), `effort`
    the CLI's effort level, `cli` the binary. The model gets no tools of its own, as in the chat: one
    turn per call in `cwd`, and everything it does is a command the runtime runs, gates and records.
    Any other key, `tools` among them, is refused by name whatever the model, never ignored.
    `codex` or `codex/<model>` is the codex CLI on its subscription, one resumed thread per run, the
    model again without tools of its own; `codex` is the config's `[codex]` table: `timeout`,
    `effort`, `cli`, and `home`, a private CODEX_HOME holding the login. It runs only on a CLI
    release the tools-off claim was measured on (ADR-0009/S22): no key here lifts that."""
    o = claude_code_options(options)
    c = codex_options(codex)
    if model == "codex" or model.startswith("codex/"):
        return CodexSession(
            model=model.partition("/")[2] or None,
            timeout=float(c.get("timeout", 300.0)),
            effort=c.get("effort"),
            cli=c.get("cli"),
            home=c.get("home"),
        )
    if model == "claude_code" or model.startswith("claude_code/"):
        return ClaudeCodeSession(
            model=model.partition("/")[2] or None,
            timeout=float(o.get("timeout", 300.0)),
            effort=o.get("effort"),  # the CLI's --effort; absent = the CLI's default
            cwd=cwd,
            cli=o.get("cli"),  # under launchd the PATH holds no claude: the config names the binary
        )
    deepseek = model.startswith("deepseek")
    return OpenRouter(
        model=model,
        timeout=120,
        provider=(
            {
                "order": ["coreweave", "deepinfra", "fireworks"],
                "allow_fallbacks": False,
                "data_collection": "deny",
            }
            if deepseek
            else None
        ),
        reasoning={"max_tokens": 2000},
        stop=["<system turn="],
    )


async def agent_main(a: argparse.Namespace) -> None:
    directory = Path(a.dir).resolve()
    if a.stats:
        print(stats(directory))
        return
    cfg = tomllib.loads((directory / "chores.toml").read_text())
    backend = backend_for(
        a.model or cfg.get("model") or DEFAULT_MODEL,
        cfg.get("claude_code"),
        cwd=directory,
        codex=cfg.get("codex"),
    )
    chores, agent = build(directory, backend)
    pid = agent._claim()  # one process per identity: every branch below acts as it, and serve keeps the lock
    try:
        if a.check:
            inst = dict(chores.instruments)[a.check]
            text = render(a.check, inst, await inst.run({}))
            print(text)
            print(f"landed: {land(directory, f'check-{a.check}', text)}")
            return
        if a.ticks:
            print("created:", [] if "chair" in cfg else await chores.ensure_ticks())
            return
        if a.arm:
            rc, lines = await arm(chores, agent)
            text = "\n".join(lines + [f"exit {rc}"])
            print(text)
            print(f"landed: {land(directory, 'arm', text)}")
            raise SystemExit(rc)
        if a.forget is not None:  # the owner's act after a refused wake: no mail, no tick, no model call
            await agent.forget(a.forget)
            print(f"forgot {a.forget}: the next wake starts a new chain")
            return
        why = None if a.once or a.rerun else agent.unservable()
        if why is not None:  # refused before the start makes its ticks: a refused serve acts on nothing
            raise AgentError(why)
        # a chair runs no chore: no digest, no aged pass, no tick in its box (each would be a model call)
        created = [] if "chair" in cfg else await chores.ensure_ticks()
        if a.once or a.rerun:
            # one wake: the mail that arrives, or (--rerun) mail already read, back through a wake by id,
            # the batch a killed turn left unanswered; the ticks are read first, as a start reads them,
            # so a digest wake sees the first due of a tick already pending
            run = await agent.rerun(list(a.rerun)) if a.rerun else await agent.wake(wait_ms=a.wait * 1000)
            if run is None:
                print(f"no mail within {a.wait}s")
                return
            for e in list(run.record)[len(run.request.history) :]:  # its own: the history is the last run's
                print(
                    f"[{e.seq:>3} {e.name:>6} t{e.turn}]",
                    str(e.content)[:600].replace("\n", "\n" + " " * 18),
                )
            return
        settings = (  # the values this process holds; the file may say otherwise until a restart
            f"; claude_code timeout={backend.timeout:.0f}s" if isinstance(backend, ClaudeCodeSession) else ""
        )
        if isinstance(backend, CodexSession):
            settings = f"; codex timeout={backend.timeout:.0f}s"
        rules = agent.wake_rules  # [budget] and [wake] follow the file while serving; the start values here
        settings += (
            f"; budget cost_per_day={agent.budget.cost_per_day} wakes_per_hour={agent.budget.wakes_per_hour}"
            f"; wake {rules.describe() if rules is not None else 'every mail now'}"
            f"; gtd {agent.gtd.describe() if agent.gtd is not None else 'off'}"
        )
        print(
            f"serving {agent.khive.actor} from {directory} as pid {os.getpid()}; ticks created: {created}; "
            f"programs gh={GH} git={GIT}{settings}",
            flush=True,
        )
        if (line := _desk_agents_line(agent)) is not None:
            print(line, flush=True)
        await agent.serve(log=lambda line: print(time.strftime("%Y-%m-%d %H:%M:%S"), line, flush=True))
    finally:
        agent._release(pid)
