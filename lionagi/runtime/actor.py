"""The actor, its profiles, its handlers, and the turn loop (ADR-0148, ADR-0149, ADR-0152,
ADR-0153, ADR-0160).

An actor is one addressable principal: its handlers are its Operable, and it has the inbox and the
privileges. A profile is how the model is configured when the actor runs. A run is
turns: one SYSTEM notification, one model call, extract, gate, dispatch, settle.
Nothing a handler does is awaited by the loop inline; the next turn starts when what the model
asked for has settled.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import functools
import inspect
import json
import logging
import math
import re
import time
import unicodedata
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import BaseModel, Field, RootModel, TypeAdapter, ValidationError

from lionagi.ln.fuzzy._string_similarity import levenshtein_distance

from . import lndl
from ._waits import finished, loss_logged, seen_through
from .bus import Bus
from .lndl import (
    LIMIT,
    Branch,
    Command,
    EvalError,
    Lact,
    Lvar,
    Pointer,
    Program,
    Script,
    _size,
    evaluate,
    program_guidance,
)
from .lndl import (
    Output as ProgramOutput,  # OUT{} inside a fenced program; `Output` below is the out command's request
)
from .lndl import check as check_script
from .lndl import read as read_script
from .record import (
    IMAGE_TOKENS,
    Directive,
    Entry,
    Image,
    Kind,
    Record,
    ViewEntry,
    directives,
    fold,
    is_head,
    parts_of,
    parts_text,
    row_json,
    whole_text,
)
from .spec import Operable, Spec, field_keys, read_keys, render_guidance, spec_name, unread, words

__all__ = (
    "Role",
    "Message",
    "Reply",
    "reported_cost",
    "SessionPlan",
    "Backend",
    "Language",
    "Profile",
    "HandlerFn",
    "BeforeFn",
    "AfterFn",
    "Effect",
    "Handler",
    "ProfileError",
    "JobError",
    "Reason",
    "Result",
    "Success",
    "Continue",
    "Spent",
    "Exhausted",
    "Refused",
    "Stopped",
    "Outcome",
    "Ending",
    "ending_of",
    "error_text",
    "Prepared",
    "RunRequest",
    "Handle",
    "Inbound",
    "Run",
    "Context",
    "ContextHide",
    "ContextShow",
    "ContextSummarize",
    "RunMore",
    "DEFAULT_HANDLERS",
    "Output",
    "Actor",
    "captured",
)

_logger = logging.getLogger(__name__)

# --- what a backend sees ---------------------------------------------------------------------

if TYPE_CHECKING:
    from .runstore import RunStore


Role = Literal["system", "user", "assistant"]
_ROLES = get_args(Role)


@dataclass(frozen=True)
class Message:
    role: Role
    content: str
    name: str | None = None  # the record entry this message renders, when it renders one
    spec: str | None = None  # for a RESULT that landed: its command (a failed one changed nothing)
    run: str | None = (
        None  # the run whose record this renders: a backend keeping sessions keys on it
    )
    # a stand-in for entries the view no longer shows whole: a placeholder or a summary. A session that
    # still holds the entry under this name holds more than the view, which it may keep
    folded: bool = False
    # the whole input when it holds images, its texts and its images in their places (ADR-0158 D7);
    # `content` is its texts alone. Empty for every other message
    parts: tuple[str | Image, ...] = ()

    def __post_init__(self) -> None:
        if self.role not in _ROLES:
            raise ValueError(f"message role {self.role!r} is not one of {', '.join(_ROLES)}")
        object.__setattr__(self, "content", whole_text(self.content))
        if self.parts:
            parts = tuple(whole_text(p) if isinstance(p, str) else p for p in self.parts)
            object.__setattr__(self, "parts", parts)


class Reply(str):
    """A backend's text with the provider's prompt count for the call (fresh input, cache read and cache
    write), None when the provider did not say; the actor anchors its `context:` figure on it. `cost` is
    what the call cost when the provider says, summed by the run against its `cost_budget`. With
    `limited`, the provider stopped the reply at its output limit: the text is what came before the
    cut, and the model is told its end was never received."""

    prompt_tokens: int | None
    cost: float | None
    limited: bool

    def __new__(
        cls,
        text: str,
        prompt_tokens: int | None = None,
        cost: float | None = None,
        limited: bool = False,
    ) -> Reply:
        reply = super().__new__(cls, text)
        reply.prompt_tokens = prompt_tokens
        reply.cost = cost
        reply.limited = limited
        return reply


def reported_cost(cost: object) -> float:
    """A cost a backend reported, as the caps read it (ADR-0150/C5): the float of an int or float,
    exactly those types, finite and zero or more. Anything else is NaN, never room: a negative figure
    would hand back what was spent, a subclass's comparison could say anything, a bool or a `Decimal`
    is not the figure owed, and an int past a float's range has no figure to sum."""
    if type(cost) is not int and type(cost) is not float:
        return math.nan
    try:
        figure = float(cost)
    except OverflowError:
        return math.nan
    return figure if math.isfinite(figure) and figure >= 0 else math.nan


@dataclass(frozen=True)
class SessionPlan:
    """What a backend keeping a session will do with the view it is about to get: its `plan(view,
    forced=..., run=...)` answers before the notification is written, so the notification says it.
    `restart`: the session starts over from the view, or from a point it passed
    before the view changed. `frees`: estimated tokens the session holds that the view does not show,
    which a restart drops. `tokens`: the prompt count the call is expected to stand in, from the
    backend's own last count, or None when it has none."""

    restart: bool
    frees: int
    tokens: int | None


Backend = Callable[[list[Message]], "Awaitable[str] | str"]
"""A chat completion backend: the view in, the model's text out, a `Reply` when it knows the prompt's
size (ADR-0157 D2). One that sends a message's images says so with an attribute
`images = True`; any other is never handed a view that holds one (ADR-0158 D7). One that gives its answer
as it is written says so with `parts = True`: a run that wants the parts calls it as `backend(view,
on_part=...)`, and it calls that with each `AnswerPart` and still returns the whole (ADR-0159 D12)."""


# --- agents and handlers -----------------------------------------------------------------------

# core: the three constructs; program: one fenced program (ADR-0155/C6); plain: the model is told of no
# command and its text is never read for one, so a run is a chat (ADR-0158 D2)
Language = Literal["core", "program", "plain"]
_LANGUAGES = get_args(Language)


@dataclass(frozen=True)
class Profile:
    """How the model is configured when the actor runs: a hat, not a principal.

    A profile has no inbox, no address and no credentials of its own; the actor has those. It names
    which of the actor's Operable the model is told about, the privileges the run acts under (a
    subset of the actor's), and the role's prose."""

    name: str
    # None: the actor's whole Operable; under `plain`, none of it
    specs: frozenset[str] | None = None
    privileges: frozenset[str] = frozenset()
    system: str = ""  # the role's own prose, ahead of the generated guidance
    language: Language = "core"
    # the role's values for the job's bounds, taken where the job leaves one unset (ADR-0150/C1)
    defaults: dict[str, float] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        if self.language not in _LANGUAGES:
            raise ProfileError(
                f"profile language {self.language!r} is not one of {', '.join(_LANGUAGES)}"
            )
        if self.language == "plain" and self.specs:
            raise ProfileError(
                f"profile {self.name!r} is plain, so its model is told of no command, and it names "
                f"specs: {sorted(self.specs)}"
            )
        unknown = sorted(set(self.defaults) - set(_BOUNDS))
        if unknown:
            raise ProfileError(f"profile {self.name!r} defaults name no bound: {unknown}")


HandlerFn = Callable[[BaseModel, "Context"], "Awaitable[Any] | Any"]
# a hook before a command runs, on its own copy of the request: None lets it run, a str refuses it with
# that reason, a dict or an instance of the spec replaces its arguments, rebuilt from its fields, and a
# model of another class refuses it; a hook that raises refuses it (a gate that fails admits nothing).
# The model reads what a hook returns, and of what it raises only the class: the text is on the record
BeforeFn = Callable[
    ["Run", Lact, BaseModel],
    "Awaitable[str | BaseModel | dict | None] | str | BaseModel | dict | None",
]
# a hook after a command settled, ok or not, on its own copies: None keeps the result, a Result replaces
# it; a hook that raises is told in the next notice and the result stands (the command already ran)
AfterFn = Callable[["Run", Lact, BaseModel, "Result"], "Awaitable[Result | None] | Result | None"]

Effect = Literal[
    "write", "read", "pure"
]  # what a handler does to live state, for the whole invocation
_EFFECTS = get_args(Effect)


@dataclass(frozen=True)
class Handler:
    spec: Spec
    fn: HandlerFn
    requires: frozenset[str] = frozenset()
    # write: waits for every earlier command of its turn but the pure ones; read: for the nearest
    # earlier write; pure: for its pointers only (ADR-0152/C6)
    effect: Effect = "write"

    def __post_init__(self) -> None:
        if self.effect not in _EFFECTS:
            raise ValueError(f"handler effect {self.effect!r} is not one of {', '.join(_EFFECTS)}")

    @property
    def name(self) -> str:
        return spec_name(self.spec)


async def _ended(value: Any) -> Any:
    """What a function gave, once it is there. Nothing of one that yields has run before it is asked for what it
    yields, so it is asked for all of it, and gives the list."""
    if inspect.isawaitable(value):
        value = await value
    if inspect.isgenerator(value):
        return list(value)
    if inspect.isasyncgen(value):
        async with contextlib.aclosing(value):
            return [one async for one in value]
    return value


class ProfileError(Exception):
    """A profile asks for what its actor does not have."""


class JobError(Exception):
    """A job the run refuses before a backend call: its view is over its `context_budget` before the first
    one, or holds an image and the backend sends none. `reason` names the bound it is over, as `Exhausted`
    does, and is None for the image."""

    def __init__(self, message: str, reason: Spent | None = None) -> None:
        super().__init__(message)
        self.reason = reason


# --- results and outcomes ----------------------------------------------------------------------


# why a command failed: no such command, arguments that did not validate, a privilege the run lacks, a
# hook's refusal, a handler that raised, a cancel before or while it ran
Reason = Literal["unknown", "invalid", "privilege", "refused", "failed", "cancelled"]
_REASONS = get_args(Reason)


@dataclass(frozen=True)
class Result:
    """What a settled command put on the record."""

    spec: str
    ok: bool
    value: Any = None
    error: str | None = None
    reason: Reason | None = None

    def __post_init__(self) -> None:
        if self.reason is not None and self.reason not in _REASONS:
            raise ValueError(f"result reason {self.reason!r} is not one of {', '.join(_REASONS)}")

    def preview(self, width: int = 120) -> str:
        text = self.error if not self.ok else _text(self.value)
        text = " ".join(text.split())
        return text if len(text) <= width else text[: width - 1] + "…"


@dataclass(frozen=True)
class Success:
    output: Any


@dataclass(frozen=True)
class Continue:
    pass


Spent = Literal["turns", "idle", "time", "cost", "context"]
_SPENT = get_args(Spent)


@dataclass(frozen=True)
class Exhausted:
    """A bound was spent at a turn's start, `turns` turns in: `reason` names it, turns (max_turns),
    idle (max_idle), time (time_budget), cost (cost_budget) or context (context_budget)."""

    turns: int
    reason: Spent = "turns"

    def __post_init__(self) -> None:
        if self.reason not in _SPENT:
            raise ValueError(f"exhausted reason {self.reason!r} is not one of {', '.join(_SPENT)}")


@dataclass(frozen=True)
class Refused:
    """OUT{} was refused by the request's accept gate `times` times in a row; the model was not converging."""

    why: str
    times: int


@dataclass(frozen=True)
class Stopped:
    turn: int


Outcome = Success | Continue | Exhausted | Refused | Stopped

# how a run without an outcome ended (ADR-0158 D4): an error, a `TimeoutError`, or its task cancelled
Ending = Literal["failed", "timed_out", "cancelled"]


def ending_of(error: BaseException) -> Ending:
    """The word for a run this error ended. An interrupt or an exit is no failure of the run's: it is
    cancelled, as the interrupt that reaches a task as its cancellation is."""
    if not isinstance(error, Exception):
        return "cancelled"
    return "timed_out" if isinstance(error, TimeoutError) else "failed"


def error_text(error: BaseException) -> str:
    """The error by its class and what it says."""
    text = str(error)
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


_CALL_SHAPED = re.compile(
    r"^\s*([A-Za-z_][\w.]*)\s*\(.*\)\s*$", re.DOTALL
)  # `name(...)` as a whole value
# the notification's own opening tag, in any case or spacing after `system`, its `<` as itself or `&lt;`
_SYSTEM_FRAME = re.compile(r"(?:<|&lt;)system\s+turn\s*=", re.IGNORECASE)
_BREAK = re.compile(r"\r\n|\r|\n")


# the runtime's value for each bound a job and its profile leave unset (ADR-0150/C1); None: unbounded
_BOUNDS: dict[str, float | None] = {
    "max_turns": 100,
    "max_idle": 3,
    "time_budget": None,
    "cost_budget": None,
    "context_budget": None,
    "max_refusals": 3,
}


# what of a request a run the program drives takes: the rest is about a model's turns
_WORKED = ("inputs", "trigger", "step")


def _grant(run: Run, bound: str, amount: float, reason: str) -> bool:
    return True


@dataclass(frozen=True, kw_only=True)
class Prepared:
    """The conversation a run opens with, as a request's `prepare` compiled it once the run's row was
    written (ADR-0158 D4)."""

    # as `RunRequest.history`, of entries made for this run, which keeps them
    history: tuple[Entry, ...] = ()
    inputs: tuple[str | tuple[str | Image, ...], ...] = ()  # as `RunRequest.inputs`
    meta: dict[str, Any] = field(
        default_factory=dict
    )  # what the inputs' entries carry beside their text
    # the first `replayed` entries of `history` are the ones run `replays` of the same store opens with, so
    # the store reads them there and writes only what follows (ADR-0158 D5)
    replays: str | None = None
    replayed: int = 0


@dataclass(frozen=True, kw_only=True)  # every field by name: the bounds are many and read alike
class RunRequest:
    # what the model is asked, each a text, or the texts and images of one input in their order
    inputs: tuple[str | tuple[str | Image, ...], ...] = ()
    emits: tuple[
        Spec, ...
    ] = ()  # what OUT{} fills; empty: OUT{} ends the run with its dereferenced fields
    # the bounds; one left None takes the profile's `defaults`, then the runtime's (`_BOUNDS`)
    max_turns: int | None = None
    max_idle: int | None = None  # consecutive turns without LNDL
    time_budget: float | None = None  # seconds of wall clock for the whole run
    cost_budget: float | None = None  # what the backend's replies report the calls cost, summed
    context_budget: int | None = None  # tokens, the notification's `context:` figure
    # the system's gate on OUT{} beyond validation: returns why the output is not acceptable, or None or
    # True when it is, and any other answer refuses; the last before hook of `out`, and a refusal is told
    # to the model and the run continues
    accept: Callable[[Run, Any], Awaitable[str | bool | None] | str | bool | None] | None = None
    max_refusals: int | None = None  # consecutive refusals of OUT{} before the run ends as Refused
    # a turn with neither a command nor OUT{}: the outputs its text holds, by name, or None. They are
    # validated and pass the hooks and `accept` as OUT{} does. A ValueError says what is wrong with the
    # text, and the model is told. With it a model of the core language is told only how to call and to answer
    read: Callable[[str], dict[str, Any] | None] | None = None
    # answers `run.more(bound, amount, reason)`: truthy grants, and the bound rises by the amount
    extend: Callable[[Run, str, float, str], Awaitable[bool] | bool] = _grant
    # the view folds once, to about half, when it measures past this (tokens, estimated); until then
    # and after, nothing leaves it but by the model's own hides
    view_budget: int = 60_000
    # a conversation: called at the start of a turn after one that ran nothing, so the model's
    # plain text was its reply and the next turn takes what the other side says. It queues the next
    # input on the actor and returns True, or returns False and the run ends Stopped. With it set, a
    # turn without LNDL is a reply, not idleness.
    wait: Callable[[Run], Awaitable[bool]] | None = None
    # the first turn with text and no command ends the run as `Success`, the text its output (ADR-0159 D5).
    # The model is told so in place of OUT{}. In the core language, and without `emits`, `accept` or `wait`
    answer: bool = False
    # with `wait`: a turn whose commands all landed is the reply too (the work was done on the model's own
    # tools; the turn carried what goes through the runtime). Off, only a turn without commands replies:
    # a console reads a command's result back before it answers the person.
    reply_on_commands: bool = False
    # under a long conversation the fold may hide the inputs and replies of earlier exchanges too (the
    # latest input stays); off, INPUT is never hidden and only results fold
    fold_inputs: bool = False
    # a resumed conversation: entries of an earlier run, replayed onto this run's record before its
    # inputs, their aliases and values in reach again (a pointer to an old result or value resolves)
    history: tuple[Entry, ...] = ()
    # the run of the same store that holds those entries, and how many of them, from the first, are its
    # own: all when left out. The store reads them there and writes only what follows. A history with no
    # entry, that of a run which ended before it wrote one, leaves nothing to refer to
    replays: str | None = None
    replayed: int | None = None
    # in place of `inputs` and `history`: called once, after the run's row is written, so a conversation
    # that cannot be compiled ends this run and is on its row (ADR-0158 D4)
    prepare: Callable[[Run], Awaitable[Prepared] | Prepared] | None = None
    # for the store (ADR-0147 D2): what started this run, by id
    trigger: tuple[str, ...] = ()
    # for the store too: this run as one step of a flow's run (ADR-0156 D5), its row written with the
    # run's own: `flow_run_id`, `idx`, `name` and `inputs_from`, the steps its text read
    step: dict[str, Any] | None = None


@dataclass(frozen=True)
class Handle:
    id: str


@dataclass(frozen=True)
class Inbound:
    """Something another actor queued here, or an answer coming back (ADR-0160/C1, ADR-0160/C3)."""

    handle: Handle
    content: Any
    origin_actor: str
    reply: bool = False
    # the run that asked, which the answer goes to. None when nobody waits for one: this is an answer, or
    # what a program put here itself
    asker: Run | None = field(default=None, repr=False)


class Run:
    def __init__(self, actor: Actor, profile: Profile, request: RunRequest):
        # a whole UUID4: the store keys rows by this id across every run it has held, and an open that
        # matches a held row is read as a retry, so a shorter id would let two runs share one record
        self.id = uuid.uuid4().hex
        self.actor = actor
        self.profile = profile
        self.request = request
        self.record = Record(self.id)
        # each bound resolved once, here: the job's value, else the profile's default, else the
        # runtime's; the checks read these, `run.more` raises them, nothing reads the profile's again
        self.bounds: dict[str, float | None] = {
            name: next(
                (v for v in (getattr(request, name), profile.defaults.get(name)) if v is not None),
                value,
            )
            for name, value in _BOUNDS.items()
        }
        self.extending = (
            asyncio.Lock()
        )  # `run.more` asks, answered one at a time in the order they came
        self.cost = 0.0  # what the backend's replies reported, summed
        self.unpriced = 0  # the calls no reply gave a cost for
        self.context_figure = 0  # the `context:` figure the last notification told
        self.started = time.monotonic()
        self.turn = 0
        self.values: dict[
            str, tuple[int, Any]
        ] = {}  # alias -> (seq of the TEXT that declared it, value)
        self.fields: dict[
            str, str
        ] = {}  # alias -> the output field it was declared for, for the whole run
        self.pending: dict[str, asyncio.Task] = {}
        self.tasks: set[asyncio.Task] = set()  # every command task no settle saw through
        self.calls: set[asyncio.Future] = (
            set()
        )  # one for each `Actor.call` at work, done when it is
        # the time limits of the walks and settles waiting now, which a grant of time by `run.more` moves
        self.timeouts: set[asyncio.Timeout] = set()
        self.entered: set[str] = set()  # pending aliases whose handler has been called
        self.pointing: dict[str, set[str]] = {}  # command alias -> the names its arguments point at
        self.waits: dict[
            str, set[str]
        ] = {}  # command alias -> the earlier commands its effect waits for
        self.settled: list[str] = []  # aliases settled since the last notification
        self.refused: list[tuple[str, str]] = []  # (alias, why) since the last notification
        self.failed: list[
            tuple[str, str]
        ] = []  # (alias, why) whose handler started, not succeeding
        self.unknown: list[tuple[str, str]] = []  # (alias, why) cancelled while their handler ran
        self.hook_errors: list[
            tuple[str, str]
        ] = []  # (alias, what) an after hook raised, this turn
        self.hook_failures: list[str] = []  # in full, those of an `out`, for the next system entry
        self.consumed: list[Inbound] = []  # inbound items this run took as INPUT
        self.asked: dict[str, tuple[str, asyncio.Future]] = {}  # handle id -> (alias, the answer)
        self.retry_error: str | None = None
        self.unfit: ValidationError | None = None  # why the last OUT{} that was read did not fit
        self.idle_note: str | None = None  # the last turn carried no LNDL; told once
        self.idle_turns = 0  # consecutive turns without LNDL
        self.limited = False  # the last reply was stopped at the output limit; told once
        self.replied = (
            False  # under a conversation (request.wait), the last turn was the reply: plain text, or
            # commands that all landed (the work was done on the model's own tools; the turn carried
            # what goes through the runtime: sends, context operations)
        )
        self.pause = (
            False  # hand the conversation back at the next turn boundary (a person's interrupt)
        )
        self.call: asyncio.Future | None = None  # the backend call in flight, what `interrupt` cuts
        self.carried = 0  # entries of an earlier conversation the record opens with, by count
        # the run of the store whose first `replayed` entries open this record, when one does (ADR-0158 D5)
        self.replays: str | None = None
        self.replayed = 0
        self.store_flushed = 0  # entries of the record the store holds, by count (ADR-0156 D3)
        self.store_unsure = False  # a flush failed part way: rows it sent may stand
        self.store_call_started = 0.0  # when the open call row's request went out
        self.last_call: str | None = None  # the store's id of the call made last
        self.cut = (
            False  # `interrupt` cancelled the call: the turn ends with no message, not the run
        )
        self.same_turns = 0  # consecutive turns byte-identical to the one before
        self.same_errors = 0  # consecutive turns ending in the same retry error
        self.viewed: set[int] = set()  # RESULT seqs in view at the last render
        # what a turn's view shows of the entries, kept by seq: an entry is frozen and its content
        # captured (ADR-0154/C1), so each is rendered once and a turn renders only what is new. An
        # entry shown whole is its message; a hidden one keeps only its part of the placeholder
        self.rendered: dict[int, Message] = {}
        self.parts: dict[int, str] = {}
        self.guidance: Message | None = (
            None  # the system message: a run's profile and outputs are fixed
        )
        self.view_est = 0  # the view the last notification measured, post-fold (tokens, estimated)
        self.anchor: tuple[int, int] | None = (
            None  # (prompt tokens a backend reported, the view_est sent)
        )
        self.grown = (
            0,
            0,
        )  # (reported, estimated) growth summed over counted calls whose view grew
        # the least a reported count stood above the view sent: the backend's own context beyond the
        # view (system prompt, tools), which no fold takes off; what it later stands above that is
        # history the record never saw (a session-keeping CLI's tool turns), which a fold does
        self.floor: int | None = None
        # a backend that keeps a session says what it will do with the view (`SessionPlan`); the
        # notification tells it, and what the session still holds beyond the view once told
        self.plan: Callable[..., SessionPlan] | None = None
        self.frees_told = 0
        self.refusals = 0  # consecutive refusals of OUT{}
        self.repairs: Counter[str] = (
            Counter()
        )  # repairs the reading applied to this run's turns, by name
        # each unknown command name, the nearest name the profile has and the edit distance between them:
        # what a name repair would have done, measured while it is off (ADR-0155/D2)
        self.misnamed: list[tuple[str, str | None, int | None]] = []
        self.thunks: dict[
            str, Callable[[], Awaitable[dict[str, Any]]]
        ] = {}  # a program command's arguments
        # asked as a command's handler is about to start, any one true refuses it whatever a later grant
        # raised: its walk's limits, or a grant that landed after the deadline while it was pending
        self.halts: dict[str, list[Callable[[], bool]]] = {}
        # results a program consumed, each with the seq it was consumed at, hidden by the next notification
        self.intermediates: dict[str, int] = {}
        # a program's values not computed yet, for the whole run: the seq of the TEXT that bound it and
        # its expression; a value nothing has read stays bound (ADR-0155/C6)
        self.unread: dict[str, tuple[int, ast.expr]] = {}
        self.computed: list[
            str
        ] = []  # program values computed since the last notification, which keeps them
        self.bound: list[
            str
        ] = []  # program values bound since the last notification, which carries them
        self.outcome: Outcome | None = None
        self.output: Any = None
        # with no outcome: how the run ended, in the store's word, and the error that ended it (ADR-0158 D4)
        self.ending: Ending | None = None
        self.error: str | None = None

    def interrupt(self) -> bool:
        """A person's interrupt. A backend call in flight is cut now and the conversation is theirs
        (True); otherwise the turn in flight finishes and it is theirs at its end (False)."""
        self.pause = True
        if self.call is not None and not self.call.done():
            self.cut = True
            self.call.cancel()
            return True
        return False

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def resolve(self, name: str) -> Any:
        """Dereference a pointer: an alias or a runtime name. An input that holds images is its text.
        KeyError when nothing has that name."""
        if name in self.values:
            return self.values[name][1]
        entry = self.record.get(name)
        if entry is not None:
            if entry.kind is Kind.RESULT:
                return entry.content.value if entry.content.ok else entry.content
            parts = parts_of(entry.content)
            return entry.content if parts is None else parts_text(parts)
        raise KeyError(name)

    def known(self, name: str) -> bool:
        try:
            self.resolve(name)
        except KeyError:
            return name in self.pending or name in self.unread
        return True


class Context:
    """What a handler needs and the model does not see (ADR-0152/C3). `get` gives a copy; `run` is the
    run itself, so what is read through it is what the record holds, to read and not to change."""

    def __init__(self, run: Run, alias: str, handler: Handler):
        self.run = run
        self.actor = run.actor
        self.profile = run.profile
        self.alias = alias
        self.handler = handler
        self.directive: Directive | None = None

    def get(self, name: str) -> Any:
        """What *name* resolves to, as a copy: the handler may change it, and the record stays."""
        return captured(self.run.resolve(name))

    def emit(self, kind: str, **payload: Any) -> None:
        self.actor.bus.emit(kind, run=self.run.id, alias=self.alias, **payload)

    def direct(self, op: str, refs: Iterable[str], text: str = "") -> None:
        """A context command's effect on the view; lands on this command's RESULT."""
        self.directive = Directive(op=op, refs=tuple(refs), text=text)


# --- the default Specs every profile has -------------------------------------------------------


class ContextHide(BaseModel):
    """Remove entries from your view; they stay on the record and their names still resolve. Hiding
    makes the provider re-read everything after the hidden entry, so hide in one batch when a phase
    ends, not one entry at a time."""

    __spec_name__ = "context.hide"
    refs: list[str]


class ContextShow(BaseModel):
    """Bring hidden entries back into view."""

    __spec_name__ = "context.show"
    refs: list[str]


class ContextSummarize(BaseModel):
    """Replace a span of entries with your summary; the summary keeps their names so you can reopen them."""

    __spec_name__ = "context.summarize"
    refs: list[str]
    text: str


class RunMore(BaseModel):
    """Ask for more of a bound before it is spent; the job decides. A grant raises the bound from the
    next check on; a refusal leaves it as it was, and the run ends when it is spent."""

    __spec_name__ = "run.more"
    bound: Literal[
        "max_turns", "max_idle", "time_budget", "cost_budget", "context_budget", "max_refusals"
    ]
    amount: float = Field(gt=0)
    reason: str


async def _hide(req: ContextHide, ctx: Context) -> str:
    ctx.direct("hide", req.refs)
    return f"hidden: {', '.join(req.refs)}"


async def _show(req: ContextShow, ctx: Context) -> str:
    ctx.direct("show", req.refs)
    return f"shown: {', '.join(req.refs)}"


async def _summarize(req: ContextSummarize, ctx: Context) -> str:
    ctx.direct("summarize", req.refs, req.text)
    return f"summarized: {', '.join(req.refs)}"


async def _more(req: RunMore, ctx: Context) -> str:
    run = ctx.run
    async with run.extending:  # the next ask is judged against the total this one leaves
        now = run.bounds[req.bound]
        if now is None:
            raise ValueError(f"{req.bound} is not bounded in this run; there is nothing to raise")
        # a count rises by whole turns, refusals or tokens; seconds and cost keep their fraction
        amount = (
            req.amount if req.bound in ("time_budget", "cost_budget") else math.ceil(req.amount)
        )
        granted = run.request.extend(run, req.bound, amount, req.reason)
        if inspect.isawaitable(granted):
            granted = await granted
        if not granted:
            raise PermissionError(
                f"{req.bound} stays at {now}: the job did not grant {amount} more"
            )
        late = req.bound == "time_budget" and run.elapsed >= now
        run.bounds[req.bound] = now + amount
        if late:
            # the deadline passed before the grant landed: it raises the bound for what follows the turn, and
            # each command the turn still has pending, waited for or not, is refused if its handler has not
            # started; one already in its handler is settled by the turn's wait or the run's end
            for alias in run.pending:
                if alias != ctx.alias:
                    run.halts.setdefault(alias, []).append(lambda: True)
        if req.bound == "time_budget":  # a walk or a settle waiting now runs to the new deadline
            clock = asyncio.get_running_loop().time()
            for limit in run.timeouts:
                if limit.expired():  # one that fired has cancelled its walk already
                    continue
                when = limit.when()
                if when is not None and clock >= when:
                    # the deadline passed while a synchronous grant held the loop: the limit fires now, as
                    # the loop would have, and the grant lands after it
                    limit.fire()
                    continue
                limit.reschedule(_deadline(run))
    return f"{req.bound} raised from {now} to {now + amount}"


DEFAULT_HANDLERS: tuple[Handler, ...] = (
    Handler(ContextHide, _hide),
    Handler(ContextShow, _show),
    Handler(ContextSummarize, _summarize),
    Handler(RunMore, _more),
)


class Output(BaseModel):
    """What OUT{} filled, assembled and validated: the `out` command's request, which a before hook may
    rewrite and the job's `accept` judges last (ADR-0150/C4). OUT{} is how the model asks for it, so
    the Operable does not list it as a command."""

    __spec_name__ = "out"
    fields: dict[str, Any]


def _held(run: Run, fields: dict[str, Any]) -> dict[str, Any]:
    """OUT{} held to the run's outputs: a field off the list, a required output missing or a value
    its output refuses is an error. The assembled fields and a before hook's rewrite of them go
    through the same rule, so a rewrite cannot hand back what the model could not (ADR-0150/C4)."""
    emits = {spec_name(s): s for s in run.request.emits}
    if emits and set(fields) - set(emits):
        raise ValueError(
            f"OUT{{}} holds {sorted(set(fields) - set(emits))}; the outputs are {sorted(emits)}"
        )
    missing = [
        n
        for n, s in emits.items()
        if n not in fields and any(f.is_required() for f in s.model_fields.values())
    ]
    if missing:
        raise ValueError(f"OUT{{...}} must fill: {missing}")
    return {
        k: v if (spec := emits.get(k)) is None or isinstance(v, spec) else spec.model_validate(v)
        for k, v in fields.items()
    }


async def _out(req: Output, ctx: Context) -> dict[str, Any]:
    return _held(ctx.run, req.fields)


_OUT = Handler(Output, _out)


# --- the actor ---------------------------------------------------------------------------------


class Actor:
    def __init__(
        self,
        name: str,
        *,
        privileges: Iterable[str] = (),
        bus: Bus | None = None,
        store: RunStore | None = None,
    ):
        if (
            store is None
        ):  # with none given, the runs' rows are kept in memory (lionagi ADR-0147 D2)
            from .runstore import InMemoryRunStore  # here: the store module imports this one

            store = InMemoryRunStore()
        self.name = name
        self.store = store  # the runs' rows (ADR-0147 D2)
        self.privileges = frozenset(privileges)
        self.bus = bus or Bus()
        self.handlers: dict[str, Handler] = {}
        self.operable = Operable()
        self.inbox: list[
            Inbound
        ] = []  # unaddressed inbound, taken by the next run that starts a turn
        self.runs: dict[str, Run] = {}  # live runs by id
        self.sections: list[Callable[[Run], Awaitable[str | None] | str | None]] = []
        self.befores: list[BeforeFn] = []
        self.afters: list[AfterFn] = []
        # the before and the after hooks of what this actor is part of, asked ahead of its own. Whoever
        # gives them keeps the lists, and one added there or taken out counts from the next command on
        self.shared: tuple[list[BeforeFn], list[AfterFn]] = ([], [])
        for h in DEFAULT_HANDLERS:
            self.register(h)

    # registration

    def register(self, handler: Handler | Any) -> Handler:
        """A `Handler`, or any object with a `spec` attribute that is callable as `(request, context)`."""
        if not isinstance(handler, Handler):
            spec = getattr(handler, "spec", None)
            if not (isinstance(spec, type) and issubclass(spec, BaseModel)) or not callable(
                handler
            ):
                raise TypeError(
                    "register() takes a Handler or an object with a .spec and a __call__(request, context)"
                )
            handler = Handler(
                spec,
                handler,
                frozenset(getattr(handler, "requires", ())),
                getattr(handler, "effect", "write"),
            )
        name = self.operable.add(handler.spec)
        self.handlers[name] = handler
        return handler

    def handler(
        self, spec: Spec, *, requires: Iterable[str] = (), effect: str = "write"
    ) -> Callable[[HandlerFn], HandlerFn]:
        def deco(fn: HandlerFn) -> HandlerFn:
            self.register(Handler(spec, fn, frozenset(requires), effect))
            return fn

        return deco

    def section(
        self, fn: Callable[[Run], Awaitable[str | None] | str | None]
    ) -> Callable[[Run], Awaitable[str | None] | str | None]:
        """A contributor to the notification: called every turn, awaited if it must look somewhere,
        its text (if any) is appended. This is where the system says what the model cannot hold: the
        state of the thing being worked on, not only the state of the conversation."""
        self.sections.append(fn)
        return fn

    def before(self, fn: BeforeFn) -> BeforeFn:
        """A gate on every command, called with the validated request after the privilege check and
        before the handler, in registration order: None lets it run, a str refuses it with that
        reason (the model reads `refused: ...`), a request of the same spec replaces its arguments.
        A hook that raises refuses the command: a gate that fails admits nothing. The model reads the
        class of what it raised, and the text is on the record alone."""
        self.befores.append(fn)
        return fn

    def after(self, fn: AfterFn) -> AfterFn:
        """An observer of every command that ran, ok or not, called with the request and the result
        in registration order: None keeps the result, a Result replaces it. A hook that raises is
        told in the next notice and the result stands: the command already ran."""
        self.afters.append(fn)
        return fn

    def check(self, profile: Profile) -> Profile:
        """A profile may only name Specs in this actor's Operable and privileges this actor holds."""
        if profile.specs is not None:
            unknown = sorted(profile.specs - self.operable.names())
            if unknown:
                raise ProfileError(
                    f"{profile.name} names specs this actor has no handler for: {unknown}"
                )
        if not profile.privileges <= self.privileges:
            raise ProfileError(
                f"{profile.name} asks privileges beyond this actor: "
                f"{sorted(profile.privileges - self.privileges)}"
            )
        return profile

    def subset(self, profile: Profile) -> Operable:
        if profile.language == "plain":  # told of no command, so none is its to run (ADR-0158 D2)
            return self.operable.subset(())
        names = profile.specs if profile.specs is not None else self.operable.names()
        return self.operable.subset(sorted(names, key=list(self.operable).index))

    def queue(self, content: Any, context: Context) -> Handle:
        """Hand something to this actor from inside a handler (ADR-0160/C1, ADR-0160/C2).

        It lands as INPUT in this actor's next run, or in a run already going. A handler that returns
        the Handle is settled by the answer: its alias resolves to what the other actor emitted, and
        the asking run's next turn starts when the answer is in. Running the other actor is not this
        method's business; something has to run it."""
        handle = Handle(uuid.uuid4().hex[:8])
        self.inbox.append(Inbound(handle, content, context.actor.name, asker=context.run))
        context.run.asked[handle.id] = (context.alias, asyncio.get_running_loop().create_future())
        self.bus.emit("inbox.queued", actor=self.name, handle=handle.id, origin=context.actor.name)
        return handle

    async def call(
        self,
        run: Run,
        name: str,
        args: dict[str, Any],
        *,
        alias: str = "call",
        handler: Handler | None = None,
    ) -> Result:
        """One command from outside the model's text: a command-line agent's tool call, which reaches
        the run's handlers over MCP (lionagi ADR-0157 D6). It takes every command's path (the
        profile's names, validation, the privilege check, the before hooks, the handler, the after
        hooks) and lands one RESULT on the run's record, which is returned. The entry is named
        *alias*, suffixed with the record's next seq while the record, a running command or a value
        holds that name. A cancel while it runs lands the command as cancelled and is raised on.

        With `handler`, that is what runs under *name*, whatever this actor has there and whatever the
        profile names: a program that keeps its commands itself registers none (ADR-0159 D4). The
        profile bounds what a model may ask for, and nothing a model writes brings a handler."""
        if self.runs.get(run.id) is not run:
            raise ValueError(f"run {run.id} is not a live run of {self.name}")
        if alias.startswith("_"):
            raise ValueError(
                f"alias {alias!r} starts with _, which the record keeps for its own names"
            )
        chosen, n = alias, run.record.seq
        while run.record.get(chosen) is not None or chosen in run.pending or chosen in run.values:
            chosen, n = f"{alias}_{n}", n + 1
        la = Lact(chosen, name, dict(args))
        admitted = asyncio.get_running_loop().create_future()
        admitted.set_result(None)  # nothing else of a turn is admitted with it
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Actor.call runs inside a task")
        run.pending[chosen] = task  # the name is held while it runs: a twin takes the next one
        ended = asyncio.get_running_loop().create_future()
        run.calls.add(ended)
        try:
            await self._perform(run, la, self.subset(run.profile), admitted, handler)
        finally:
            run.calls.discard(ended)
            ended.set_result(None)
        entry = run.record.get(chosen)
        if entry is None or not isinstance(entry.content, Result):
            return Result(
                name, False, error="its result did not land on the record", reason="failed"
            )
        return entry.content

    # the loop

    async def run(
        self,
        profile: Profile,
        request: RunRequest,
        backend: Backend,
        *,
        stop: Callable[[], bool] | None = None,
    ) -> Run:
        self.check(profile)
        plain = profile.language == "plain"
        reads = request.accept is not None or request.read is not None
        if plain and (request.emits or reads):
            raise ValueError(
                f"profile {profile.name!r} is plain, so its model is told of no output, and the request "
                "names one (`emits`, `accept` or `read`)"
            )
        if request.answer and (
            profile.language != "core" or request.emits or reads or request.wait is not None
        ):
            raise ValueError(
                f"`answer` ends a run with its model's text: profile {profile.name!r} is "
                f"{profile.language}, and it takes core, with no `emits`, `accept`, `read` or `wait`"
            )
        if request.prepare is not None and (request.inputs or request.history or request.replays):
            raise ValueError(
                "a request with `prepare` takes its inputs and its history from it, and names none itself"
            )
        run = Run(self, profile, request)
        run.plan = getattr(backend, "plan", None)
        subset = self.subset(profile)
        if request.prepare is None:
            count = request.replayed
            if count is None:
                count = len(request.history) if request.replays is not None else 0
            self._replay(
                run,
                Prepared(
                    history=request.history,
                    inputs=request.inputs,
                    replays=request.replays if request.history else None,
                    replayed=count,
                ),
            )
        await self._open(run)  # live from here: a history that does not replay leaves no run behind
        call, warned = None, False
        try:
            if request.prepare is not None:
                prepared = request.prepare(run)
                if inspect.isawaitable(prepared):
                    prepared = await prepared
                self._replay(run, prepared, made=True)
            while True:
                spent = _spent(run)  # the turn's first act: every bound, as resolved or raised
                if spent is not None:
                    run.outcome = Exhausted(run.turn, spent)
                    break
                turn_no = run.turn = run.turn + 1
                if request.wait is not None and (run.replied or run.pause) and not run.pending:
                    run.replied = run.pause = False
                    if not await request.wait(run):
                        run.turn = turn_no - 1
                        run.outcome = Stopped(turn_no)
                        break
                    if (
                        over := _over(run)
                    ) is not None:  # the wait may have outlasted the time left
                        run.turn = turn_no - 1
                        run.outcome = Exhausted(run.turn, over)
                        break
                self._take_inbox(run)
                if not plain:  # a plain chat is shown its conversation and nothing else
                    await self._tell(run)
                if stop is not None and stop():
                    # asked after the notification, not before it: the sections have just looked at
                    # the world, and what they saw (acceptance checks passing, a fix that has stood
                    # still) is what a stop decides on. Asked before, the model got one more turn
                    # after every notice that said the run was over.
                    run.turn = turn_no - 1
                    run.outcome = Stopped(turn_no)
                    break
                self.bus.emit("turn.started", run=run.id, turn=turn_no)
                view = self._fold(run)
                messages = self._render(run, subset, view)
                call = None
                if getattr(backend, "images", False) is not True and any(m.parts for m in messages):
                    raise JobError(
                        "the conversation holds an image, and this run's backend "
                        f"({_model(backend)}) sends none: it was not called"
                    )
                await self.store.flush(
                    run
                )  # every entry so far is a row before this call goes (C1)
                opening = asyncio.ensure_future(
                    self.store.call_open(run, turn_no, _model(backend), view)
                )
                cancelled = await seen_through(opening)
                call = run.last_call = opening.result()
                if cancelled is not None:  # raised once the call has its name, so it is closed
                    raise cancelled
                run.unpriced += 1  # until its reply says what it cost
                text = backend(messages)
                if inspect.isawaitable(text):
                    run.call = asyncio.ensure_future(text)
                    task = asyncio.current_task()  # there is one: awaiting a future needs a task
                    asked = task.cancelling()
                    try:
                        text = await run.call
                    except asyncio.CancelledError:
                        # the run itself is being cancelled: no cut, or a cancel of the run's task
                        # that arrived with one. Both reach here as one error; the task's count of
                        # cancel requests is what tells them apart, and the run's own wins
                        if not run.cut or task.cancelling() > asked:
                            raise
                        run.cut = False
                        if not plain:
                            run.record.append(
                                Kind.SYSTEM,
                                "the person cut this turn short: its call was abandoned, no message came of it",
                                turn=turn_no,
                            )
                        await finished(self.store.call_close(run, call, status="cut"))
                        call = None
                        if plain and request.wait is None:  # no other turn to go on with
                            run.outcome = Stopped(turn_no)
                            break
                        continue
                    finally:
                        run.call = None
                reported = getattr(text, "prompt_tokens", None)
                cost = getattr(text, "cost", None)
                limited = run.limited = getattr(text, "limited", False) is True
                if isinstance(text, str):
                    # a Reply's count and cost are read; the record keeps a plain str
                    text = whole_text(str(text))
                figure = None if cost is None else reported_cost(cost)
                if figure is None:
                    budget = run.bounds["cost_budget"]
                    if budget is not None and not warned:
                        warned = True
                        _logger.warning(
                            "run %s: %s did not say what a call cost, so the cost_budget of %g "
                            "does not count it",
                            run.id,
                            _model(backend),
                            budget,
                        )
                else:
                    run.unpriced -= 1
                    run.cost += (
                        figure  # a malformed figure is NaN: the run reads as spent from then on
                    )
                if isinstance(reported, int) and not isinstance(reported, bool) and reported > 0:
                    if run.anchor is not None and run.view_est > run.anchor[1]:
                        run.grown = (
                            run.grown[0] + reported - run.anchor[0],
                            run.grown[1] + run.view_est - run.anchor[1],
                        )
                    run.anchor = (reported, run.view_est)
                    beyond = reported - run.view_est
                    run.floor = beyond if run.floor is None else min(run.floor, beyond)
                previous = run.record.latest(Kind.TEXT)
                said: dict[str, Any] = {}
                if limited and (
                    plain or request.answer
                ):  # no notification may say it: the entry does
                    said["limited"] = True
                m = run.record.append(Kind.TEXT, text, turn=turn_no, **said)
                run.same_turns = (
                    run.same_turns + 1 if previous is not None and previous.content == text else 0
                )
                counted = isinstance(reported, int) and not isinstance(reported, bool)
                priced = figure is not None and not math.isnan(figure)  # a row keeps only a figure
                await finished(
                    self.store.call_close(
                        run,
                        call,
                        status="ok",
                        reply_seq=m.seq,
                        tokens_in=reported if counted else None,
                        cost=figure if priced else None,
                    )
                )
                call = None  # closed: a request that raises later is not this call
                if (
                    plain
                ):  # the text is the reply, whatever it holds: nothing in it is read for a command
                    if not isinstance(text, str):
                        raise TypeError(f"the backend answered a {type(text).__name__}, not text")
                    if request.wait is None:
                        run.output, run.outcome = text, Success(text)
                        break
                    run.replied, run.outcome = True, Continue()
                    continue
                try:
                    program = _read(text, run.profile.language)
                    run.repairs.update(
                        program.repairs
                    )  # applied by the reading, whatever the check says
                    if isinstance(program, Script):  # whole, before anything runs (ADR-0155/C1)
                        check_script(program, subset.names(), run.known)
                except lndl.LNDLError as e:
                    m.meta["unread"] = True  # a resumed log reads the refusal, not the turn again
                    # a turn refused whole held something: it was not idle, unless the reply was
                    # stopped at the output limit, which ran nothing and is counted like an idle turn
                    # so a row of them ends at max_idle (ADR-0150)
                    run.idle_turns = run.idle_turns + 1 if limited else 0
                    run.repairs.update(
                        getattr(e, "repairs", ())
                    )  # the readings before the one that failed
                    run.misnamed += [
                        _nearest(name, subset.names()) for name in getattr(e, "names", ())
                    ]
                    self._retry(run, str(e))
                    self.bus.emit("turn.retry", run=run.id, turn=turn_no, error=str(e))
                    continue
                run.idle_note = None
                noted = len(run.refused)
                for var in () if isinstance(program, Script) else program.lvars:
                    # a call written in a value tag runs nothing; say so by name
                    shaped = _CALL_SHAPED.match(var.value)
                    if shaped and shaped.group(1) in subset.names():
                        run.refused.append(
                            (
                                var.alias,
                                f"a value tag runs nothing; to run {shaped.group(1)}(...) write "
                                f"<lact {var.alias}>{shaped.group(1)}(...)</lact>",
                            )
                        )
                for problem in program.problems:
                    run.refused.append(("turn", problem))
                if request.answer and program.out is not None:
                    program = dataclasses.replace(program, out=None)
                    run.refused.append(
                        (
                            "OUT",
                            "this run fills no output; a turn with text and no command is the answer",
                        )
                    )
                failed = None
                if isinstance(program, Script):
                    walk = _Walk(self, run, subset, m.seq)
                    try:
                        found = await walk.execute(program)
                    except (
                        lndl.LNDLError
                    ) as e:  # the output could not be computed: a retry (ADR-0155/C7)
                        found, failed = None, str(e)
                    # the turn's class is what its walk did, never the program's text: a command launched,
                    # one computing an earlier turn's value ran included, or OUT{} reached (ADR-0149/C1)
                    acted, spoke = walk.acted, bool(program.body)
                    program = Program(
                        lacts=walk.lacts, out=None if found is None else lndl.Out(found)
                    )
                    referenced: set[str] = set()
                    tasks = walk.tasks
                else:
                    acted = bool(program.lacts) or program.out is not None
                    spoke = acted or bool(program.lvars)
                    self._declare(run, program, m.seq)
                    referenced = _referenced(program)
                    tasks = self._dispatch(run, program, subset)
                if request.read is not None and failed is None and not acted:
                    try:
                        answered = request.read(text)
                    except ValueError as e:
                        answered, failed, spoke = None, str(e), True
                    if answered is not None:  # in another form than OUT{}
                        program = dataclasses.replace(program, out=lndl.Out(answered))
                        acted = spoke = True
                # what the turn set going: a command started or OUT{} reached, a refused call aside
                ran = bool(tasks) or program.out is not None
                if request.answer and not acted:
                    answer = lndl.prose(text)
                    stray = lndl.stray_tags(text, subset.names())
                    doubted = bool(stray) or len(run.refused) > noted
                    # text that may have been meant as a command is asked about once, then taken as it
                    # is. Cut at the output limit it may be the start of one, so it is not taken
                    if answer.strip() and not (doubted and (limited or not run.idle_turns)):
                        run.output, run.outcome = answer, Success(answer)
                        break
                    run.idle_turns += 1
                    if not limited:
                        run.idle_note = _unanswered(stray, doubted)
                elif request.wait is not None and not acted and not limited:
                    run.replied = True  # the reply; the other side speaks next
                elif not spoke or (limited and not ran):
                    # a reply stopped at the output limit is no finished answer: one that set nothing
                    # going is idle whatever it held, and the limit note names why (ADR-0150)
                    run.idle_turns += 1
                    stray = lndl.stray_tags(text, subset.names())
                    run.idle_note = None if limited else _unread(run, stray, subset)
                else:
                    run.idle_turns = 0
                if failed is not None:
                    self._retry(run, failed)
                    self.bus.emit("turn.retry", run=run.id, turn=turn_no, error=failed)
                    continue
                if program.out is None:
                    await _settle(run, tasks)
                    if (
                        request.reply_on_commands
                        and request.wait is not None
                        and program.lacts
                        and not run.refused
                    ):
                        # a turn whose commands all landed is the reply: the other side speaks next and
                        # the results arrive with its next word. A refused or failed command earns one
                        # more turn, so the model sees it now.
                        landed = [
                            e.content for e in run.record if e.seq > m.seq and e.kind is Kind.RESULT
                        ]
                        if all(isinstance(r, Result) and r.ok for r in landed):
                            run.replied = True
                    run.refusals = 0  # a turn that did not declare done breaks the row
                    run.retry_error, run.same_errors = (
                        None,
                        0,
                    )  # a turn that read whole ends the error
                    run.outcome = Continue()
                    continue
                # OUT{} waits for what it points at still running, and for nothing else: an accepted
                # output ends the run and the reap takes the rest; one not accepted settles the turn
                await _settle(run, [run.pending[a] for a in referenced if a in run.pending])
                try:
                    run.output = self._assemble(run, program)
                except lndl.LNDLError as e:
                    await _settle(run, tasks)
                    # the error clears only once the whole turn, assembly included, read: a finish
                    # that fails the same way every turn is counted as the same error (ADR-0149/C3)
                    self._retry(run, str(e))
                    self.bus.emit("turn.retry", run=run.id, turn=turn_no, error=str(e))
                    continue
                # OUT{} is the `out` command: the actor's before hooks see the assembled output, and
                # the job's `accept` is the last of them, so it judges what they left (ADR-0150/C4)
                befores = [*self.shared[0], *self.befores]
                if request.accept is not None:

                    async def judge(run: Run, la: Lact, out: Output, accept=request.accept) -> Any:
                        # accept judges the rewrite held and validated, and what it approved is
                        # what leaves: a rewrite the outputs refuse never reaches it
                        try:
                            fields = _held(run, out.fields)
                        except ValueError as held:
                            return str(held)
                        verdict = accept(run, fields)
                        if inspect.isawaitable(verdict):
                            verdict = await verdict
                        if verdict is None or verdict is True:
                            return Output(fields=fields)
                        if isinstance(verdict, str):
                            return verdict
                        # an answer it does not know, `False` among them, refuses (ADR-0150/C4)
                        return (
                            f"{_hook_name(accept)} returned {type(verdict).__name__}, "
                            "neither None, True nor a text"
                        )

                    judge.__name__ = _hook_name(request.accept)
                    befores.append(judge)
                judged: dict[str, Any] = {}
                result, _ = await self._handle(
                    run, Lact("OUT", "out", {}), _OUT, Output(fields=run.output), befores, judged
                )
                run.hook_failures += judged.get("hook_failures", ())
                run.entered.discard("OUT")
                if not result.ok:  # told as any refusal is, and the run goes on; the turn settles
                    await _settle(run, tasks)
                    run.output = None
                    run.refusals += 1
                    why = result.error.removeprefix("refused: ")
                    if run.refusals >= run.bounds["max_refusals"]:
                        run.outcome = Refused(why, run.refusals)
                        break
                    self._retry(run, f"OUT{{}} {result.error}")
                    self.bus.emit("turn.retry", run=run.id, turn=turn_no, error=why)
                    continue
                run.output = result.value
                run.retry_error, run.same_errors = None, 0
                run.outcome = Success(run.output)
                break
            await _reap(run)
            run.record.append(
                Kind.SYSTEM, _closure(run), turn=run.turn, **_carried(run), **_hooks_failed(run)
            )
        except BaseException as e:
            await self._broken(run, e, call)
            raise
        await self._completed(run)
        return run

    @contextlib.asynccontextmanager
    async def work(self, profile: Profile, request: RunRequest) -> AsyncIterator[Run]:
        """A run the program drives and no model does (ADR-0159 D2): its row is written before the body and
        closed after it. In the body `call` runs one command on it, and a model's turn is a run of its own
        that names this one in its `step`. The run ends as `Success` with what the body left in
        `run.output`, or by the error that left the body, which is raised on. A call still running when the
        body ends is cancelled.

        The run takes no turn and has no bound. Its request says what was asked (`inputs`) and what the
        store is told (`trigger`, `step`); one that says more is refused."""
        self.check(profile)
        said = [
            f.name
            for f in dataclasses.fields(request)
            if f.name not in _WORKED and getattr(request, f.name) != f.default
        ]
        if said:
            raise ValueError(
                f"{', '.join(said)}: a run the program drives asks no model, and its request takes "
                f"{', '.join(_WORKED)}"
            )
        run = Run(self, profile, request)
        run.bounds = dict.fromkeys(run.bounds)
        self._replay(run, Prepared(inputs=request.inputs))
        await self._open(run)
        try:
            yield run
            await _reap(run)
            run.outcome = Success(run.output)
            run.record.append(Kind.SYSTEM, _closure(run), turn=run.turn)
        except BaseException as e:
            await self._broken(run, e)
            raise
        await self._completed(run)

    # how a run opens and closes, whoever drives it

    async def _open(self, run: Run) -> None:
        request = run.request
        self.runs[run.id] = run
        self.bus.emit("run.started", run=run.id, actor=self.name, profile=run.profile.name)
        try:
            cancelled = await seen_through(
                self.store.open(
                    run,
                    trigger=list(request.trigger) or None,
                    step=request.step,
                )
            )
        except BaseException as e:  # no rows: no model is asked, and it is not left behind
            self.runs.pop(run.id, None)
            self._failed(run, e)
            raise
        if cancelled is not None:  # it has its row, which nobody else would close
            await self._broken(run, cancelled)
            raise cancelled

    async def _broken(self, run: Run, error: BaseException, call: str | None = None) -> None:
        """Closes a run an error ended, and the call it had open. The caller raises the error on, unless a
        cancel arrived meanwhile, which is raised here from it."""
        # whoever queued work here and is waiting on the answer hears that, with the error, or its own
        # command waits forever. The run has no outcome (ADR-0149/C4): the Continue a settled turn left is
        # not its end
        run.outcome = None
        try:
            cancelled = await _reaped(run)
        except BaseException:  # what a command raised as it was ended goes to the caller instead
            self._failed(run, error)
            raise
        finally:
            self.runs.pop(run.id, None)
            self._deliver(run, error=error)
            _unasked(run)
        run.ending, run.error = (
            "cancelled" if cancelled is not None else ending_of(error),
            error_text(error),
        )
        cancelled = await seen_through(self._close_broken(run, error, call)) or cancelled
        self._failed(run, error, run.ending)
        if cancelled is not None and not isinstance(error, asyncio.CancelledError):
            raise cancelled from error

    def _failed(self, run: Run, error: BaseException, ending: Ending | None = None) -> None:
        """Tells that an error ended the run, by the error's class. What it says is on the record alone."""
        self.bus.emit(
            "run.failed",
            run=run.id,
            ending=ending or ending_of(error),
            turns=run.turn,
            error=type(error).__name__,
        )

    async def _close_broken(self, run: Run, error: BaseException, call: str | None) -> None:
        """The open call and the run close as what they are. A store that fails here does not hide what ended
        the run, and one that refuses the call, which a cancel met as it was closed, still closes the run."""
        if call is not None:
            why = f"{type(error).__name__}: {error}"
            with loss_logged(f"call {call}"):
                await self.store.call_close(run, call, status="failed", error=why)
        with loss_logged(f"run {run.id}"):
            await self.store.close(run)

    async def _completed(self, run: Run) -> None:
        _unasked(run)
        try:
            cancelled = await seen_through(self.store.close(run))
        except BaseException as e:  # it is over all the same, and whoever waits for it hears that
            self.runs.pop(run.id, None)
            self._deliver(run, error=e)
            self._failed(run, e)
            raise
        self.runs.pop(run.id, None)
        self._deliver(run)
        self.bus.emit(
            "run.completed", run=run.id, outcome=type(run.outcome).__name__, turns=run.turn
        )
        if cancelled is not None:
            raise cancelled

    # pieces of a turn

    def _replay(self, run: Run, given: Prepared, *, made: bool = False) -> None:
        """The conversation a run opens with, onto its record: the history whole and in order, then the
        inputs. Everything is checked before the first entry lands. Entries `made` for this run are kept as
        they are; those of a request are the caller's, so the record holds its own."""
        language, count = run.profile.language, len(given.history)
        for i, e in enumerate(given.history):
            # the replay numbers entries as it appends them, and a value, a result pointer or a
            # directive names its entry by seq: a gap or a reordered row would point them elsewhere
            if e.seq != i:
                raise ValueError(
                    f"history entry {i} holds seq {e.seq}: a history replays whole and in order"
                    " from seq 0, so a missing or reordered entry is refused"
                )
            if is_head(e) and i:
                raise ValueError(f"history entry {i} is a head, which is the first entry or none")
        if given.replays is None and given.replayed:
            raise ValueError(f"{given.replayed} entries are replayed from a run that is not named")
        if given.replays is not None and not 0 < given.replayed <= count:
            raise ValueError(
                f"{given.replayed} entries replayed from run {given.replays}, of a history of {count}"
            )
        for e in given.history:
            replayed = e if made else dataclasses.replace(e, meta=dict(e.meta))
            run.record.keep(replayed)
            if (
                e.kind is Kind.TEXT and language == "core"
            ):  # the values that turn declared, admitted
                # against the record so far; a program's prose is scratch and its turn is folded, not rerun
                if replayed.meta.get(
                    "unread"
                ):  # the live loop refused it: nothing of it was admitted
                    continue
                try:
                    program = _read(str(e.content))
                except lndl.LNDLError:
                    continue
                _admit(run, program, replayed.seq)
            if language == "program":  # the values a program computed, bound again as they were
                for alias, seq, line, source in e.meta.get(
                    "bound", ()
                ):  # bound, and read by nothing yet
                    expr = ast.parse(source, mode="eval").body
                    ast.increment_lineno(expr, line - 1)
                    run.unread[alias] = (seq, expr)
                for alias, seq, value in e.meta.get("values", ()):
                    run.values[alias] = (seq, value)
                    run.unread.pop(alias, None)
        for text in given.inputs:
            run.record.append(Kind.INPUT, text, **given.meta)
        run.carried, run.replays, run.replayed = count, given.replays, given.replayed
        run.store_flushed = given.replayed  # rows already, of the run it replays

    async def _tell(self, run: Run) -> None:
        """The turn's notification, onto the record with what the view and a replay read off it."""
        text, folded = await self._notify(run)
        carried = _carried(run)
        if folded is not None:  # the fold event rides its own notification, at its seq
            carried["directive"] = dataclasses.replace(folded, at=run.record.seq)
        run.record.append(Kind.SYSTEM, text, turn=run.turn, **carried, **_hooks_failed(run))
        if run.turn == 1 and _crowded(run):
            # over before any backend call: the job is the caller's error, not a run that ended
            raise JobError(
                f"the job's view is ~{run.context_figure} tokens before any call, over its "
                f"context_budget of {run.bounds['context_budget']}",
                "context",
            )

    def _retry(self, run: Run, error: str) -> None:
        """The error the next notification carries; repeats are counted so the next turn differs."""
        run.same_errors = run.same_errors + 1 if run.retry_error == error else 0
        run.retry_error = error

    def _take_inbox(self, run: Run) -> None:
        items, self.inbox = self.inbox, []
        for item in items:
            run.consumed.append(item)
            run.record.append(
                Kind.INPUT,
                item.content,
                turn=run.turn,
                inbound=item.handle.id,
                origin=item.origin_actor,
                reply=item.reply,
            )

    def _declare(self, run: Run, program: Program, seq: int) -> None:
        for lv, why in _admit(run, program, seq):
            if why is not None:
                run.refused.append((lv.alias, why))
                continue
            if lv.spec is not None and lv.spec not in {spec_name(sp) for sp in run.request.emits}:
                # `<lvar qa.smoke>` reads as spec `qa`, field `smoke`; with no such output the model is
                # told the value stands under its alias alone
                run.refused.append(
                    (
                        lv.alias,
                        f"<lvar {lv.spec}.{lv.field}> names an output `{lv.spec}` this run does not emit, "
                        f"so it is a plain value `{lv.alias}`",
                    )
                )

    def _dispatch(self, run: Run, program: Program, subset: Operable) -> list[asyncio.Task]:
        # Every command in the turn runs, OUT{} or not: a model writes "edit, then done" in one turn
        # and means both (why not scratch: ADR-0149, Alternatives).
        # every command of the turn is admitted before any of them runs: under an eager task factory
        # the coroutine would otherwise run inside create_task, settle, and only then be registered as
        # pending (a second RESULT under its alias from `_never_started`), and a pointer at a later
        # command of the same turn would find nothing to wait for
        admitted: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        tasks = []
        effectful: list[str] = []  # this turn's write and read commands so far, in source order
        last_write: str | None = None
        try:
            for la in program.lacts:
                if la.alias.startswith("auto_"):
                    # a generated alias (native tool-call syntax, no name given) may recur verbatim in a
                    # later turn; the model never chose it, so it is not held to uniqueness
                    alias, n = la.alias, run.record.seq
                    while (
                        run.record.has_alias(alias) or alias in run.pending or alias in run.values
                    ):
                        alias, n = f"{la.alias}_{n}", n + 1
                    la = dataclasses.replace(la, alias=alias)
                if la.alias.startswith("_"):
                    run.refused.append((la.alias, _OWN.format(alias=la.alias)))
                    continue
                if (
                    run.record.has_alias(la.alias)
                    or la.alias in run.pending
                    or la.alias in run.values
                ):
                    prior = run.record.get(la.alias)
                    where = (
                        prior.name
                        if prior is not None
                        else ("a value" if la.alias in run.values else "a call still running")
                    )
                    run.refused.append((la.alias, _TAKEN.format(alias=la.alias, where=where)))
                    continue
                if la.field is not None:
                    run.fields[la.alias] = la.field
                run.pointing[la.alias] = {p.name for p in la.pointers()}
                # an unknown command has no handler and nothing to wait for: it settles at once
                effect = self.handlers[la.name].effect if la.name in subset else "pure"
                if effect == "write":
                    run.waits[la.alias] = set(effectful)
                elif effect == "read":
                    run.waits[la.alias] = {last_write} if last_write is not None else set()
                if effect != "pure":
                    effectful.append(la.alias)
                if effect == "write":
                    last_write = la.alias
                task = asyncio.create_task(self._perform(run, la, subset, admitted))
                task.add_done_callback(functools.partial(self._never_started, run, la))
                run.pending[la.alias] = task
                run.tasks.add(task)
                tasks.append(task)
        finally:
            admitted.set_result(None)
        return tasks

    def _never_started(self, run: Run, la: Lact, task: asyncio.Task) -> None:
        """A command cancelled before its coroutine ran: none of `_perform`'s exits happened, so the
        alias would stay in `pending` and no RESULT would land. One cancelled before it entered is
        recorded by the loop (ADR-0149/C1) and `pending` drops the alias on every exit (ADR-0152/C1)."""
        if run.pending.get(la.alias) is not task:
            return  # `_perform` ran and settled the command itself
        run.pending.pop(la.alias)
        run.waits.pop(la.alias, None)
        run.pointing.pop(la.alias, None)
        run.thunks.pop(la.alias, None)  # its arguments were never computed: nothing holds them now
        run.halts.pop(la.alias, None)
        result = Result(la.name, False, error="cancelled before it started", reason="cancelled")
        run.record.append(
            Kind.RESULT, result, alias=la.alias, turn=run.turn, execution="not executed"
        )
        run.refused.append((la.alias, result.error))
        self.bus.emit(
            "command.settled",
            run=run.id,
            alias=la.alias,
            name=la.name,
            ok=False,
            reason="cancelled",
            execution="not executed",
        )

    async def _perform(
        self,
        run: Run,
        la: Lact,
        subset: Operable,
        admitted: asyncio.Future[None],
        handler: Handler | None = None,
    ) -> None:
        """One command, from request to RESULT. Every exit takes the alias out of `pending` and leaves
        a RESULT: a handler's error, a validator's own exception and a cancellation (recorded, then
        raised on) all settle the command; nothing is advertised as running after it stopped."""
        await (
            admitted
        )  # set once the whole turn is in `pending`; already set under the default factory
        try:
            told = captured(la.args)  # a copy: one who hears of the call does not change it
        except RecursionError:  # too deep to copy, for which `_execute` refuses it
            told = {}
        self.bus.emit("command.requested", run=run.id, alias=la.alias, name=la.name, args=told)
        cancelled: asyncio.CancelledError | None = None
        provenance: dict[
            str, Any
        ] = {}  # the request the handler entered and its return, once reached
        try:
            try:
                result, directive = await self._execute(run, la, subset, provenance, handler)
            except asyncio.CancelledError as e:
                result = Result(
                    la.name, False, error="cancelled before it finished", reason="cancelled"
                )
                directive, cancelled = None, e
            # whether the handler was called, never read off a reason a handler or a hook can write
            if la.alias not in run.entered:
                execution, told = "not executed", run.refused
            elif cancelled is not None:
                execution, told = "completion unknown", run.unknown
            else:
                execution, told = "started", run.failed
            if directive is not None:
                missing = [ref for ref in directive.refs if run.record.get(ref) is None]
                if (
                    missing
                ):  # a result of this same turn not landed yet, or a name that is nobody's:
                    # stored as sequences it would hide nothing forever and report success
                    result = Result(
                        la.name,
                        False,
                        error=f"{directive.op}: nothing on the record is named {', '.join(missing)}; "
                        "a result of this turn is addressable next turn",
                        reason="failed",
                    )
                else:
                    provenance["directive"] = dataclasses.replace(
                        directive,
                        at=run.record.seq,
                        seqs=tuple(run.record.get(ref).seq for ref in directive.refs),
                    )
            try:
                run.record.append(
                    Kind.RESULT,
                    result,
                    alias=la.alias,
                    turn=run.turn,
                    execution=execution,
                    **provenance,
                )
            except (
                ValueError
            ) as e:  # the alias was taken meanwhile; the call ran, its result has no name
                told.append((la.alias, str(e)))
                return
            if result.ok:
                run.settled.append(la.alias)
            else:
                told.append((la.alias, result.error or result.reason or "failed"))
            self.bus.emit(
                "command.settled",
                run=run.id,
                alias=la.alias,
                name=la.name,
                ok=result.ok,
                reason=result.reason,
                execution=execution,
            )
        finally:
            run.pending.pop(la.alias, None)
            run.waits.pop(la.alias, None)  # its rows are read by nobody once it has settled
            run.pointing.pop(la.alias, None)
            run.thunks.pop(la.alias, None)  # refused before its arguments were computed
            run.entered.discard(la.alias)
            run.halts.pop(la.alias, None)
        if cancelled is not None:
            raise cancelled  # the one that arrived: a timeout knows its own by what it says

    async def _execute(
        self,
        run: Run,
        la: Lact,
        subset: Operable,
        provenance: dict[str, Any],
        handler: Handler | None,
    ) -> tuple[Result, Directive | None]:
        if handler is None and la.name not in subset:
            run.misnamed.append(_nearest(la.name, subset.names()))
            return Result(
                la.name, False, error=f"unknown command {la.name!r}", reason="unknown"
            ), None
        handler = handler or self.handlers[la.name]
        prior = [run.pending[a] for a in run.waits.get(la.alias, ()) if a in run.pending]
        if prior:  # the effect wait (C6); a command it waits for settles itself, however it ends
            await asyncio.wait(prior)
        try:
            # copied: a field validation passes through would hand the handler the record's own value
            args = captured(await self._deref(run, la))
            request = _request(handler.spec, args)
        except KeyError as e:
            return Result(
                la.name, False, error=f"pointer *{e.args[0]} names nothing", reason="invalid"
            ), None
        except lndl.LNDLError as e:
            return Result(la.name, False, error=str(e), reason="invalid"), None
        except ValidationError as e:
            error = f"invalid arguments: {_validation_text(e)}"
            return Result(la.name, False, error=error, reason="invalid"), None
        except Exception as e:  # a validator's own exception: the arguments were not accepted
            error = f"invalid arguments: {type(e).__name__}: {e}"
            return Result(la.name, False, error=error, reason="invalid"), None
        befores = [*self.shared[0], *self.befores]
        return await self._handle(run, la, handler, request, befores, provenance)

    async def _handle(
        self,
        run: Run,
        la: Lact,
        handler: Handler,
        request: BaseModel,
        befores: list[BeforeFn],
        provenance: dict[str, Any],
    ) -> tuple[Result, Directive | None]:
        """A validated request, from the privilege check on: every command's path, `out`'s too.
        `provenance` takes the request the handler entered and its return, once reached, and what a hook
        raised."""
        admitted = await self._gate(run, la, request, handler.requires, befores, provenance)
        if isinstance(admitted, Result):
            return admitted, None
        request = admitted
        try:
            entered = captured(
                request
            )  # the request as the handler entered, whatever it does to its own
            provenance["request"] = entered.model_dump()
        except (
            Exception
        ) as e:  # a computed field or a serializer raised: nothing ran, the run goes on
            error = f"invalid arguments: the request cannot be captured, {type(e).__name__}: {e}"
            return Result(la.name, False, error=error, reason="invalid"), None
        spent = _over(
            run
        )  # re-read after the pointer waits and the hooks, before the handler starts
        if spent is not None:
            bound = f"{spent}_budget"
            why = f"refused: the {bound} of {run.bounds[bound]:g} is spent"
            return Result(la.name, False, error=why, reason="refused"), None
        # its walk's fired deadline, or a grant that landed late while it was pending, refuses it
        if any(halt() for halt in run.halts.get(la.alias, ())):
            why = "refused: the time budget its turn ran under is spent; a later grant does not reach it"
            return Result(la.name, False, error=why, reason="refused"), None
        ctx = Context(run, la.alias, handler)
        run.entered.add(la.alias)  # from here the handler may have acted on the world
        try:
            value = await _ended(handler.fn(request, ctx))
            if isinstance(value, Handle) and value.id in run.asked:
                # the answer, under the same alias; the ask is dropped once consumed, answer or
                # failure, so an answer that lands before the handler returns is still found here
                handle_id = value.id
                try:
                    value = await run.asked[handle_id][1]
                except Exception:
                    run.asked.pop(handle_id, None)
                    raise
                run.asked.pop(handle_id, None)
            result = Result(la.name, True, value=value)
        except Exception as e:
            result = Result(la.name, False, error=f"{type(e).__name__}: {e}", reason="failed")
        # the return before the first after hook rides the entry; each hook works on copies, so only
        # a replacement it returns changes the result, and a failed hook's copy is dropped. The out
        # command returns the record's own captures, held: taken as they are, the output holds what
        # its names resolve to (ADR-0154/C1), not a copy of it
        try:
            result = result if handler is _OUT else captured(result)
        except (
            Exception
        ) as e:  # a value too deep to copy, or a model holding itself: the command failed
            error = f"the result cannot be captured, {type(e).__name__}: {e}"
            result = Result(la.name, False, error=error, reason="failed")
        provenance["returned"] = dict(vars(result))
        for hook in [*self.shared[1], *self.afters]:
            try:
                seen = hook(run, la, captured(entered), captured(result))
                if inspect.isawaitable(seen):
                    seen = await seen
                if isinstance(seen, Result):
                    seen = captured(seen)
            except Exception as e:
                _hook_failed(provenance, hook, e)
                run.hook_errors.append((la.alias, f"{_hook_name(hook)}: {type(e).__name__}"))
                continue
            if (
                isinstance(seen, Result) and handler is _OUT
            ):  # the caller receives what accept approved
                run.hook_errors.append(
                    (la.alias, f"{_hook_name(hook)}: a replacement of out is refused")
                )
            elif isinstance(seen, Result):
                result = seen
        return result, (ctx.directive if result.ok else None)

    async def _gate(
        self,
        run: Run,
        la: Lact,
        request: BaseModel,
        requires: frozenset[str],
        befores: list[BeforeFn],
        provenance: dict[str, Any],
    ) -> Result | BaseModel:
        """The privilege check, then the before hooks in order: the refusal as the command's Result,
        else the request the hooks left. `provenance` takes the text of what a hook raised."""
        if not requires <= run.profile.privileges:
            missing = sorted(requires - run.profile.privileges)
            return Result(la.name, False, error=f"{la.name} requires {missing}", reason="privilege")
        spec = type(request)
        for hook in befores:
            try:
                verdict = hook(run, la, captured(request))
                if inspect.isawaitable(verdict):
                    verdict = await verdict
                # a class is no receipt: a replacement is rebuilt from its fields by the Spec itself
                if isinstance(verdict, dict | spec):
                    if isinstance(verdict, dict):
                        request = _request(spec, verdict)
                    else:
                        request = spec.model_validate(_fields(verdict))
            except Exception as e:
                _hook_failed(provenance, hook, e)
                why = f"refused: {_hook_name(hook)} failed, {type(e).__name__}"
                return Result(la.name, False, error=why, reason="refused")
            if isinstance(verdict, str):
                return Result(la.name, False, error=f"refused: {verdict}", reason="refused")
            if verdict is not None and not isinstance(verdict, dict | spec):
                # an answer it does not know, `False` among them, refuses: a gate fails closed
                why = (
                    f"refused: {_hook_name(hook)} returned {type(verdict).__name__}, "
                    f"neither None, a text, a dict nor {spec.__name__}"
                )
                return Result(la.name, False, error=why, reason="refused")
        return request

    async def _deref(self, run: Run, la: Lact) -> dict[str, Any]:
        """Wait for any pointer still pending, then substitute values for pointers."""
        thunk = run.thunks.pop(la.alias, None)
        if (
            thunk is not None
        ):  # a program's command: its expressions computed now, waiting on what they read
            return await thunk()
        for p in la.pointers():
            task = run.pending.get(p.name)
            if task is not None and task is not asyncio.current_task():
                if _reaches(run, p.name, la.alias):
                    raise lndl.LNDLError(
                        f"*{p.name} waits on {la.alias}: a circle of pointers never settles, and a "
                        "command that writes or reads waits for earlier commands of its turn"
                    )
                await _waited(task)

        def sub(v: Any) -> Any:
            if isinstance(v, Pointer):
                return run.resolve(v.name)
            if isinstance(v, dict):
                return {k: sub(x) for k, x in v.items()}
            if isinstance(v, list):
                return [sub(x) for x in v]
            if isinstance(v, tuple):
                return tuple(sub(x) for x in v)
            return v

        return sub(la.args)

    def _assemble(self, run: Run, program: Program) -> Any:
        assert program.out is not None
        emits = {spec_name(s): s for s in run.request.emits}
        out: dict[str, Any] = {}
        run.unfit = None
        for key, value in program.out.fields.items():
            if emits and key not in emits and len(emits) == 1 and len(program.out.fields) == 1:
                (only,) = emits
                run.refused.append(
                    ("OUT", f"OUT{{{key}: ...}} read as OUT{{{only}: ...}}, the run's one output")
                )
                key = only
            if emits and key not in emits:
                first = sorted(emits)[0]
                raise lndl.LNDLError(
                    f"OUT{{{key}: ...}}: this run's outputs are {sorted(emits)}; write "
                    f"OUT{{{first}: [aliases]}} or OUT{{{first}: {{field: value, ...}}}}"
                )
            spec = emits.get(key)
            out[key] = _output(run, key, spec, value)
        for name, spec in emits.items():
            written = [fld for output, fld in program.declared if output == name]
            if written and (left := _left_out(spec, written, out.get(name))):
                raise lndl.LNDLError(
                    f"OUT{{...}}: this turn has a value for {name}.{left}, and the output has none. Name its "
                    f"alias in the list, OUT{{{name}: [aliases]}}, or write OUT{{{name}: {{{left}: *alias, ...}}}}, "
                    "or leave the tag out"
                )
        try:
            return _held(run, out)
        except ValueError as e:
            raise lndl.LNDLError(str(e)) from None

    def _deliver(self, run: Run, error: BaseException | None = None) -> None:
        """What this run took from others goes back to them under the same handle (ADR-0160/C2, C3): to the
        command that waits for it, or, when none does any more, an answer to the actor's inbox."""
        done = error is None and isinstance(run.outcome, Success)
        how = (
            f"in error ({type(error).__name__}: {error})"
            if error is not None
            else type(run.outcome).__name__
        )
        for item in run.consumed:
            asker = item.asker
            if asker is None:
                continue
            # the asking command pops its ask when it reads it, and one cut short or whose run has ended
            # has cancelled it
            _alias, answer = asker.asked.get(item.handle.id, (None, None))
            if answer is not None and not answer.done():
                if done:
                    answer.set_result(_plain(run.output))
                else:
                    answer.set_exception(RuntimeError(f"{self.name} ended {how} without answering"))
            elif done:
                asker.actor.inbox.append(Inbound(item.handle, run.output, self.name, reply=True))
            else:
                continue
            self.bus.emit(
                "inbox.answered", actor=asker.actor.name, handle=item.handle.id, by=self.name
            )

    # what the model sees

    async def _notify(self, run: Run) -> tuple[str, Directive | None]:
        """The turn's notification, and the fold event when the view has outgrown its budget."""
        r = run.record
        clock = _clock(run.elapsed)
        if run.bounds["time_budget"] is not None:
            clock += f"/{_clock(run.bounds['time_budget'])}"
        turn = f"{run.turn}/{run.bounds['max_turns']}"
        lines = [f"<system turn={turn} time={clock}{_counted(run)} seq={r.seq}>"]
        # consumed since the last notification: hidden before the model sees them, folded with the hides
        # this notification will carry, so a show the program made after a consumption stands over it
        # here as it will on the record (ADR-0155/D3) and the figure counts what the backend receives
        view = self._fold(run, _consumed(run))
        used = _tokens(_messages(run, view))
        context_line = len(lines)
        lines.append("")  # the context figure, written once the fold below has settled the view
        folded: Directive | None = None
        # the figure the fold decides on: the view's estimate plus what the backend's last reported
        # count stood above the view beyond its floor for this run, history the record never saw.
        # The floor itself, the backend's fixed context, is never counted: a fold
        # cannot take it off, and counting it would fold every turn past a budget it exceeds.
        excess = 0
        if run.anchor is not None and run.floor is not None:
            excess = max(0, run.anchor[0] - run.anchor[1] - run.floor)
        measured = used + excess
        keep = used
        if measured > run.request.view_budget:
            # one fold event, to about half the budget, oldest entries first (results; under
            # fold_inputs the inputs and replies of earlier exchanges too, the latest input stays); the
            # results of the turn just run are new to the model and stay, and so does what that turn
            # brought back with context.show. It rides this notification
            # as a directive, so it happens once and the view is append-only again until the next one,
            # and a session-keeping backend starts its session over from the folded view on it.
            latest = r.latest(Kind.SYSTEM)
            if latest is not None and is_head(latest):
                latest = None
            newest_input = r.latest(Kind.INPUT)
            since = 0 if latest is None else latest.seq
            back = {seq for d in directives(r) if d.op == "show" and d.at > since for seq in d.seqs}
            old = [
                v.entry
                for v in view
                if not v.hidden
                and v.summary is None
                and (latest is None or v.entry.seq < latest.seq)
                and v.entry.seq not in back
                and (
                    v.entry.kind is Kind.RESULT
                    or (
                        run.request.fold_inputs
                        and v.entry.kind in (Kind.INPUT, Kind.TEXT)
                        and (newest_input is None or v.entry.seq < newest_input.seq)
                    )
                )
            ]
            remaining, names, freed = measured, [], 0  # `keep` stays on the estimate's scale
            for e in old:
                if remaining <= run.request.view_budget // 2:
                    break
                size = _tokens([_whole(run, e)])
                remaining, keep, freed = remaining - size, keep - size, freed + size
                names.append(e.name)
            folded = Directive("hide", tuple(names), seqs=tuple(e.seq for e in old[: len(names)]))
            beyond = f" plus ~{excess} of session history beyond it" if excess else ""
            if names:
                lines.append(
                    f"folded: the view was ~{used} of {run.request.view_budget} tokens{beyond}; "
                    f"{len(names)} older entries ({names[0]} to {names[-1]}, ~{freed} tokens) are "
                    f"placeholders now; *{_reached_by(run)} reopens any"
                )
            else:
                lines.append(
                    f"folded: the view was ~{used} of {run.request.view_budget} tokens{beyond} with "
                    "nothing older to fold; the conversation starts over from this view"
                )
        # context: measures the view it will stand in (ADR-0153/C4); a fold just decided
        # changed that view, so the post-fold size is the one measured; folded: keeps the pre-fold
        # figure, where it reads as past tense. With a count the backend reported, the figure is that
        # count plus the view added since; a shrink takes off what left at the rate this run's reported
        # growth has measured per estimated token, so a backend's fixed context is never scaled with
        # the view (ADR-0153/C4).
        run.view_est = keep
        shown = keep
        if run.anchor is not None:
            reported, sent = run.anchor
            if keep >= sent:
                shown = reported + keep - sent
            else:
                rate = run.grown[0] / run.grown[1] if run.grown[1] > 0 else 1.0
                shown = max(round(reported - rate * (sent - keep)), keep)
        if run.plan is not None:
            # a backend keeping a session says what this call will stand in: its session may still hold
            # what a directive took out of the view (a restart that does not pay yet waits), or start
            # over from it, dropping more than the view shows
            post = view
            if folded is not None:
                post = self._fold(run, _consumed(run) + (dataclasses.replace(folded, at=r.seq),))
            plan = run.plan(
                _messages(run, post),
                forced=folded is not None,
                run=run.id,  # an inputless run's first view holds no message to carry it
            )
            if plan.tokens is not None:
                shown = plan.tokens
            if plan.restart:
                gone = (
                    f"; ~{plan.frees} tokens it held beyond the view are gone"
                    if plan.frees > 0
                    else ""
                )
                lines.append(f"session: starts over from this view{gone}")
                run.frees_told = 0
            elif plan.frees > 0 and plan.frees != run.frees_told:
                lines.append(
                    f"session: still holds ~{plan.frees} tokens of what you hid or summarized, counted "
                    "in context: above; they go when a restart pays for itself, at the budget fold, or "
                    "in a new session"
                )
                run.frees_told = plan.frees
        run.context_figure = shown  # what the next turn's start checks against the budget
        budget = run.bounds["context_budget"]
        lines[context_line] = f"context: ~{shown}{'' if budget is None else f' / {budget}'} tokens"
        if run.retry_error:
            again = (
                f" (the same error {run.same_errors + 1} turns running)" if run.same_errors else ""
            )
            lines.append(f"your last turn could not be read{again}: {run.retry_error}")
        if run.idle_note:
            lines.append(run.idle_note)
        if run.limited:
            lines.append(
                "your last reply was stopped at the output limit, so its end was never received and "
                "nothing after the cut ran: do less in one turn"
            )
            run.limited = False
        if run.same_turns:
            lines.append(
                f"your last turn was identical to the one before it ({run.same_turns + 1} times now); "
                "it reads the same way every time, so change it"
            )
        if run.settled:
            lines.append("settled:")
            for alias in run.settled:
                e = r.get(alias)
                assert e is not None
                res: Result = e.content
                if (
                    alias in run.intermediates
                ):  # its value stays out of the context, preview included
                    lines.append(
                        f"  {alias} ({e.name}, {res.spec}): {_typename(res.value)}, consumed"
                    )
                    continue
                lines.append(
                    f"  {alias} ({e.name}, {res.spec}): {_typename(res.value)} {res.preview()}"
                )
        for header, told in (
            ("failed after starting:", run.failed),
            ("completion unknown:", run.unknown),
        ):
            if told:  # the handler was called: what it did before it failed or was stopped stands
                lines.append(header)
                lines.extend(f"  {alias}: {why}" for alias, why in told)
        visible = _shown(view)
        gone = [r.by_seq(seq) for seq in sorted(run.viewed - visible)]
        if gone:
            names = ", ".join(f"{e.alias} ({e.name})" for e in gone)
            lines.append(f"out of view now, still addressable by {_reached_by(run)}: {names}")
        if run.refused:
            lines.append("not executed:")
            for alias, why in run.refused:
                lines.append(f"  {alias}: {why}")
        if run.hook_errors:
            lines.append("hooks failed (the commands ran; their results stand):")
            for alias, what in run.hook_errors:
                lines.append(f"  {alias}: {what}")
        # this run's own only: a replayed entry keeps the turn it came in, a number this run reaches again
        inbound = [
            e
            for e in r.entries[run.carried :]
            if e.kind is Kind.INPUT and e.turn == run.turn and e.meta.get("inbound")
        ]
        if inbound:
            lines.append("inbound:")
            for e in inbound:
                kind = "answer" if e.meta.get("reply") else "request"
                lines.append(
                    f"  {e.name}: {kind} from {e.meta['origin']} (handle {e.meta['inbound']})"
                )
        for section in self.sections:
            try:
                text = section(run)
                if inspect.isawaitable(text):
                    text = await text
            except (
                Exception
            ) as e:  # a section reads the world; its failure is a line, not the run's end
                text = f"section failed: {_hook_name(section)}: {type(e).__name__}: {e}"
            if text:
                lines.append(text)
        lines.append("</system>")
        for told in (run.settled, run.refused, run.failed, run.unknown, run.hook_errors):
            told.clear()
        return "\n".join(lines), folded

    def _render(
        self, run: Run, subset: Operable, view: list[ViewEntry] | None = None
    ) -> list[Message]:
        if run.profile.language == "plain":
            head = _system(run)
            shown = _messages(run, self._fold(run) if view is None else view)
            return [Message("system", head, run=run.id), *shown] if head else shown
        if run.guidance is None:
            outputs = tuple(spec_name(s) for s in run.request.emits)
            brief = run.request.read is not None and run.profile.language == "core" and outputs
            if brief:
                told = lndl.form_guidance(outputs[0], commands=bool(subset))
            elif run.request.answer:
                told = lndl.guidance(outputs, commands=subset, answer=True)
            else:
                language = lndl.guidance if run.profile.language == "core" else program_guidance
                told = language(outputs, commands=subset)
            parts = [_system(run).strip(), told]
            if subset or not brief:
                parts.append("COMMANDS\n" + subset.guidance())
            if run.request.emits:
                parts.append(_output_guidance(run.request.emits, brief=bool(brief)))
            run.guidance = Message("system", "\n\n".join(p for p in parts if p), run=run.id)
        if view is None:
            view = self._fold(run)
        run.viewed = _shown(view)
        return [run.guidance, *_messages(run, view)]

    def _fold(self, run: Run, consumed: tuple[Directive, ...] = ()) -> list[ViewEntry]:
        if run.profile.language == "plain":
            # no notice of an earlier run, and nothing that one hid or summarized: this model has no
            # command that could bring it back
            return [ViewEntry(e) for e in run.record if e.kind is not Kind.SYSTEM]
        return fold(run.record, protect_input=not run.request.fold_inputs, consumed=consumed)


def _unread(run: Run, stray: list[str], commands: Operable) -> str:
    """What a model is told of a turn with nothing in it to run, from the second in a row on with a call as an
    example."""
    request, program = run.request, run.profile.language == "program"
    call = "r1 = {}(...)" if program else "<lact a1>{}(...)</lact>"
    if request.read is not None and request.emits and not stray:
        output = spec_name(request.emits[0])
        note = f"your last turn gave no answer: write it as OUT{{{output}: {{field: value, ...}}}}"
    else:
        held = "held no program" if program else "contained no LNDL"
        note = f"your last turn {held}, so nothing was executed"
    if stray:
        note += f"; <{stray[0]}> is not a command call, write {call.format(stray[0])}"
    if run.idle_turns >= 2 and commands:
        # the last one is a tool, if there is any: the runtime's own are registered first
        example = call.format([*commands][-1])
        note += "; there is no tool-call API in this conversation, " + (
            f"a program is text in your reply, in one fenced block, for example\n```\n{example}\n```"
            if program
            else f"the tags are literal text in your reply, for example {example}"
        )
    return note


def _unanswered(stray: list[str], doubted: bool) -> str:
    """What a model whose text would have ended its run is told when it did not."""
    if not doubted:
        return (
            "your last turn held no command and no text; a turn with text and no command is your answer "
            "and ends the run"
        )
    tag = (
        f"<{stray[0]}> is not a command call, write <lact a1>{stray[0]}(...)</lact>; "
        if stray
        else ""
    )
    return (
        f"your last turn was not taken as your answer: {tag}if it was your answer, write it again"
    )


def _model(backend: Any) -> str:
    """What the call row names: the backend's model when it says, else the backend by its name,
    or that of its class."""
    model = getattr(backend, "model", None)
    return model if isinstance(model, str) and model else _hook_name(backend)


def _counted(run: Run) -> str:
    """The header's word on the bounds beside turns and time (ADR-0150/C3): the cost against its budget
    when the run has one, and the idle turns and the refusals once one is counted, or from the start
    where the first ends the run."""
    told = ""
    if run.bounds["cost_budget"] is not None:
        told += f" cost={_figure(run.cost)}/{_figure(run.bounds['cost_budget'])}"
    for name, count, bound in (
        ("idle", run.idle_turns, "max_idle"),
        ("refusals", run.refusals, "max_refusals"),
    ):
        if count or run.bounds[bound] <= 1:
            told += f" {name}={count}/{run.bounds[bound]}"
    return told


def _carried(run: Run) -> dict[str, Any]:
    """What a program left for a replay to read, told once: on the next notification, or on the closure
    when no turn follows (ADR-0155/D3, D4)."""
    carried: dict[str, Any] = {}
    if run.intermediates:  # the hide of what it consumed, dated at each consumption
        carried["consumed"] = _consumed(run)
        run.intermediates.clear()
    if run.computed:  # the values it computed, so a replayed record binds them again
        carried["values"] = tuple((a, *run.values[a]) for a in run.computed)
        run.computed.clear()
    if run.bound:  # the values it bound and nothing read yet: their expressions
        carried["bound"] = tuple(
            (a, seq, expr.lineno, ast.unparse(expr))
            for a in run.bound
            if a in run.unread
            for seq, expr in (run.unread[a],)
        )
        run.bound.clear()
    return carried


def _consumed(run: Run) -> tuple[Directive, ...]:
    """The hides of what a program consumed since the last notification, dated at each consumption
    (ADR-0155/D3), so a show the program made after one stands over it."""
    by_at: dict[int, list[str]] = {}
    for alias, at in run.intermediates.items():
        by_at.setdefault(at, []).append(alias)
    return tuple(
        Directive("hide", tuple(refs), at=at, seqs=tuple(run.record.get(a).seq for a in refs))
        for at, refs in sorted(by_at.items())
    )


# --- helpers -----------------------------------------------------------------------------------


def _clock(seconds: float) -> str:
    """Wall clock the way a person says it: 42s, 3m10s, 1h05m."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def _figure(cost: float) -> str:
    """A cost to six places, without the zeros that end it: 0.0123, 5."""
    return f"{cost:.6f}".rstrip("0").rstrip(".")


def _spent(run: Run) -> Spent | None:
    """The bound spent at a turn's start, in the order the record names them (ADR-0150/C2): time,
    cost, turns, idle turns, and the context figure the last notification told; a deadline that
    falls on the last turn reads time."""
    if over := _over(run):
        return over
    if run.turn >= run.bounds["max_turns"]:
        return "turns"
    if run.idle_turns >= run.bounds["max_idle"]:
        return "idle"
    return "context" if _crowded(run) else None


def _crowded(run: Run) -> bool:
    """Whether the request the last notification told of is over the context the run is given."""
    budget = run.bounds["context_budget"]
    return budget is not None and run.context_figure > budget


def _over(run: Run) -> Spent | None:
    """Time or cost spent: read at a turn's start and again before each handler starts."""
    if run.bounds["time_budget"] is not None and run.elapsed >= run.bounds["time_budget"]:
        return "time"
    # written as "not under" so a cost that is not a number (nan) reads as spent, never as room
    if run.bounds["cost_budget"] is not None and not run.cost < run.bounds["cost_budget"]:
        return "cost"
    return None


_OWN = "alias {alias!r} starts with _, which the record keeps for its own names (_r41, _m12); pick another"
_TAKEN = "alias {alias!r} already names {where}; aliases are unique for the whole run"


def _read(text: str, language: str = "core") -> Program | Script:
    """A turn as the loop reads it, live or resumed; LNDLError is what the model is told."""
    seen = "".join(
        c for c in text if unicodedata.category(c) != "Cf"
    )  # zero-width characters hide nothing
    if frame := _SYSTEM_FRAME.search(seen):
        # a model that writes the loop's own frame goes on as if the results in it were real, so none
        # of it runs (ADR-0151/C4). A mention is refused too: every rule that spared the tag in
        # backticks also spared a frame made to look like one
        line = len(_BREAK.findall(seen, 0, frame.start())) + 1
        shown = _BREAK.split(seen[frame.start() :], 1)[0].strip()
        shown = shown if len(shown) <= 80 else shown[:77] + "..."
        raise lndl.LNDLError(
            f"the turn carries a <system turn=...> frame, at line {line}: {shown}; only the loop "
            "writes those and the results inside it were never observed, so nothing in the turn was "
            "executed: write one program, end the turn, and read the real results in the next "
            "notification. To speak of it, call it the notice; never write its tag"
        )
    return lndl.parse(text) if language == "core" else read_script(text)


def _admit(run: Run, program: Program, seq: int) -> list[tuple[Lvar, str | None]]:
    """The turn's values admitted into `run.values` and `run.fields` against the record so far, each
    with why it was refused or None: the live loop and a resumed history both fold turns through it."""
    out: list[tuple[Lvar, str | None]] = []
    for lv in program.lvars:
        if lv.alias.startswith("_"):
            out.append((lv, _OWN.format(alias=lv.alias)))
            continue
        if run.record.has_alias(lv.alias) or lv.alias in run.pending:
            where = (
                run.record.get(lv.alias).name
                if run.record.has_alias(lv.alias)
                else "a call still running"
            )
            out.append((lv, _TAKEN.format(alias=lv.alias, where=where)))
            continue
        run.values[lv.alias] = (seq, lv.value)
        if lv.field is not None:
            run.fields[lv.alias] = lv.field
        else:  # a plain declaration of a bound alias: the binding went with the value it named
            run.fields.pop(lv.alias, None)
        out.append((lv, None))
    return out


class _Failed(Exception):  # noqa: N818 -- control-flow signal, not an error
    """A block finished Failed: nothing after it runs, in it or around it (ADR-0155/C7)."""


class _Limit(asyncio.Timeout):
    """A walk's or a settlement's time limit and the time budget its deadline comes from: a grant of
    time that moves the deadline moves the budget with it, and one that lands after the limit fired
    moves neither."""

    def __init__(self, run: Run):
        super().__init__(_deadline(run))
        self.run, self.budget = run, run.bounds["time_budget"]

    def reschedule(self, when: float | None) -> None:
        super().reschedule(when)
        self.budget = self.run.bounds["time_budget"]

    def fire(self) -> None:
        """What the loop's timer does at the deadline, done now: a deadline that passed while a
        synchronous call held the loop has not fired yet, and a walk that leaves its limit before the
        loop turns would never be cut."""
        self._timeout_handler.cancel()  # the timer, which would fire a second time
        self._on_timeout()


class _Walk:
    """One program over the dispatcher (ADR-0155/D1, D3): a command runs as its own task when its block
    reaches it, a value is computed when first read, and a branch's control result gates the rest of
    its block. The results a reader that settled ok read are consumed: the next notification hides
    them."""

    def __init__(self, actor: Actor, run: Run, subset: Operable, seq: int):
        self.actor, self.run, self.subset, self.seq = actor, run, subset, seq
        self.tasks: list[asyncio.Task] = []
        self.lacts: list[Lact] = []
        # an earlier turn's values nothing read yet are in reach, computed when first read
        self.values: dict[str, tuple[int, ast.expr]] = dict(run.unread)
        self.computed: dict[str, asyncio.Future] = {}
        self.value_reads: dict[
            str, set[str]
        ] = {}  # a value's reads, charged to whoever reads the value
        self.reads: dict[
            str, set[str]
        ] = {}  # this program's command -> the results its arguments read
        # results read by a reader that settled ok: the seq each was first consumed at
        self.used: dict[str, int] = {}
        self.named: set[str] = set()  # what OUT{} points at: never consumed
        self.told = False  # the turn's refusal for a spent time budget is on the run's list
        self.settling: _Limit | None = (
            None  # the settlement's limit, once the walk's commands are settled
        )
        # the walk launched a command, from any node or value, or reached OUT{}: the turn acted
        self.acted = False

    def out_of_time(self, budget: float) -> None:
        """The turn's refusal for a spent time budget, told once: the walk's deadline is the one way
        it finds the budget spent. `budget` is the one that deadline came from; a grant that landed
        after the deadline is named beside it, never folded into it. Kept on the run's list: the spent
        budget ends the run before a notification tells it."""
        self.told = True
        raised = self.run.bounds["time_budget"] - budget
        late = f", and a grant of {raised:g} landed after the deadline" if raised > 0 else ""
        spent = f"the time_budget of {budget:g} is spent{late}"
        self.run.refused.append(("turn", f"{spent}; nothing after it ran"))

    def expired(self) -> bool:
        """Whether the walk's own limit or its settlement's has fired, whatever a later grant raised;
        a refusal on this alone tells nothing of the turn."""
        return any(t is not None and t.expired() for t in (self.limit, self.settling))

    async def execute(self, script: Script) -> dict[str, Any] | None:
        # what the walk computes itself, a branch's test and OUT{}'s fields, the time budget bounds
        # as it bounds a command's arguments: one still computing at the deadline stops there
        limit = self.limit = _Limit(self.run)
        found: dict[str, Any] | None = None
        try:
            async with limit:
                self.run.timeouts.add(
                    limit
                )  # while the walk runs, a grant of time moves its deadline
                try:
                    found = await self.block(script.body)
                finally:
                    self.run.timeouts.discard(limit)
        except _Failed:
            return None
        except TimeoutError:
            if not limit.expired():  # raised by what the walk read, not by this deadline
                raise
            self.out_of_time(limit.budget)
            return None
        except (
            asyncio.CancelledError
        ):  # the run is cancelled: its commands with it, each settling as cancelled
            for task in self.tasks:
                task.cancel()
            raise
        finally:
            try:
                # the time budget bounds it as any turn's
                self.settling = _Limit(self.run)
                await _settle(self.run, self.tasks, limit=self.settling)
                # a turn told spent commits nothing the walk held: the output goes too, whatever bound a
                # late grant raised
                if self.told:
                    found = None
            finally:
                # a value still computing now has no reader left (each was cancelled): it stops with
                # them, whether the settle returned or raised
                for c in self.computed.values():
                    c.cancel()
                # every value is seen through: one that failed after its readers were cut told no one
                await asyncio.gather(*self.computed.values(), return_exceptions=True)
            for alias, reads in self.reads.items():
                entry = self.run.record.get(alias)
                if entry.content.ok:
                    self.consume(reads, entry.seq)  # at the reader's settle
            consumed = sorted(
                self.used.keys() - self.named, key=lambda a: self.run.record.get(a).seq
            )
            self.run.intermediates.update((a, self.used[a]) for a in consumed)
        return found

    def consume(self, reads: set[str], at: int) -> None:
        for alias in reads:
            self.used[alias] = min(at, self.used.get(alias, at))

    async def block(self, nodes: tuple) -> dict[str, Any] | None:
        for node in nodes:
            if isinstance(node, Branch):
                reader = _Reader(self)
                try:
                    taken = await evaluate(node.test, reader)
                except lndl.LNDLError as e:
                    self.run.refused.append((f"line {node.line}", f"if: {e}; nothing after it ran"))
                    raise _Failed from None
                self.consume(reader.reads, len(self.run.record))
                ended = await self.block(node.body if taken else node.orelse)
                if ended is not None:
                    return ended
            elif isinstance(node, ProgramOutput):
                self.acted = True
                reader = _Reader(self)
                self.named |= node.named
                fields: dict[str, Any] = {}
                sizes: dict[str, int] = {}  # what each field landed as
                size = 0  # what `_size(fields)` counts, kept as the fields land
                past = f"line {node.line}: the OUT{{}} fields together are past the size limit of {LIMIT}"
                for key, v in node.fields:
                    if (
                        key in fields
                    ):  # a key written again holds only its last value: what that one landed
                        size -= sizes[key]  # as leaves
                    fields[key] = await evaluate(v, reader)
                    sizes[key] = 1 + len(key) + _size(fields[key])
                    size += sizes[key]
                    # counted as a dict literal is: no field after the one that takes it past the limit runs
                    if size > LIMIT:
                        raise EvalError(past)
                # what is emitted is a copy: a hook or `accept` that changes the output leaves the record
                try:
                    fields = captured(fields)
                except (
                    Exception
                ) as e:  # a model's copy raised, or a nesting past the interpreter's depth
                    raise EvalError(
                        f"line {node.line}: the OUT{{}} fields cannot be copied, {type(e).__name__}: {e}"
                    ) from e
                self.consume(reader.reads, len(self.run.record))
                return fields
            elif isinstance(node, Command):
                self.command(node)
            else:  # a Value, the last of the four kinds of node
                self.values[node.alias] = self.run.unread[node.alias] = (self.seq, node.expr)
                self.run.bound.append(node.alias)
        return None

    def auto(self) -> str:
        n, taken = len(self.lacts), self.run.pending
        while self.run.record.has_alias(f"r{self.seq}.{n}") or f"r{self.seq}.{n}" in taken:
            n += 1  # a resumed record may hold the name already (its rows are renumbered on load)
        return f"r{self.seq}.{n}"

    def launch(self, la: Lact, args: Callable[[], Awaitable[dict[str, Any]]]) -> asyncio.Task:
        run = self.run
        self.acted = True
        admitted: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        run.thunks[la.alias] = args
        run.halts[la.alias] = [self.expired]
        task = asyncio.create_task(self.actor._perform(run, la, self.subset, admitted))
        task.add_done_callback(functools.partial(self.actor._never_started, run, la))
        run.pending[la.alias] = task
        run.tasks.add(task)
        admitted.set_result(None)  # registered before it runs, under any task factory
        self.reads.setdefault(la.alias, set())
        self.tasks.append(task)
        self.lacts.append(la)
        return task

    def command(self, node: Command) -> str:
        alias = node.alias or self.auto()
        reader = _Reader(self)

        async def args() -> dict[str, Any]:
            return {key: await evaluate(v, reader) for key, v in node.args}

        self.reads[alias] = reader.reads
        self.launch(Lact(alias, node.name, {}), args)
        return alias

    async def value(self, name: str) -> Any:
        if name not in self.computed:
            seq, expr = self.values[name]
            self.computed[name] = asyncio.ensure_future(
                self._compute(name, seq, expr, _Reader(self))
            )
        return await _waited(self.computed[name])

    async def _compute(self, name: str, seq: int, expr: ast.expr, reader: _Reader) -> Any:
        try:
            value = await evaluate(expr, reader)
        except lndl.LNDLError as e:
            # a failed computation is the value's failure for the run: whatever it ran, ran once; a
            # later read finds the failure, never the expression again
            value = Result("value", False, error=str(e), reason="invalid")
        self.run.values[name] = (seq, value)
        self.run.unread.pop(name, None)
        self.run.computed.append(name)
        if isinstance(value, Result):
            raise EvalError(f"*{name}: {value.error}")
        self.value_reads[name] = reader.reads  # consumed only once a reader of the value settles ok
        return value


class _Reader:
    """One node's reads while its expressions are computed: the program's results it read."""

    def __init__(self, walk: _Walk):
        self.walk = walk
        self.reads: set[str] = set()

    async def point(self, name: str) -> Any:
        walk = self.walk
        if name in walk.values:
            value = await walk.value(name)
            self.reads |= walk.value_reads.get(name, set())
            return value
        task = walk.run.pending.get(name)
        if task is not None:
            await _waited(task)
        value = walk.run.resolve(name)
        if isinstance(value, Result):  # a failed command resolves to its Result
            raise EvalError(f"*{name} did not settle ok: {value.error}")
        if name in walk.reads:
            self.reads.add(name)
        return value

    async def do(self, name: str, args: dict[str, Any], line: int) -> Any:
        alias = self.walk.auto()

        async def given() -> dict[str, Any]:
            return args

        await _waited(self.walk.launch(Lact(alias, name, {}), given))
        return await self.point(alias)


def _nearest(name: str, names: Iterable[str]) -> tuple[str, str | None, int | None]:
    """An unknown command name, the nearest name in the subset and their edit distance."""
    distance, best = min(((levenshtein_distance(name, n), n) for n in names), default=(None, None))
    return name, best, distance


def _referenced(program: Program) -> set[str]:
    """What OUT{} waits for: the aliases it names, and the pointers inside its literals. A literal
    list is data, never a list of names."""
    if program.out is None:
        return {a.alias for a in program.lacts}
    refs: set[str] = set()
    for v in program.out.fields.values():
        if isinstance(v, lndl.Aliases):
            refs.update(v)
        else:
            refs.update(p.name for p in lndl.pointers_in(v))
    return refs


def _reaches(run: Run, start: str, target: str) -> bool:
    """Whether following pointers and effect waits from the pending command `start` comes back to
    `target`."""
    seen, stack = set(), [start]
    while stack:
        a = stack.pop()
        if a == target:
            return True
        if a in seen:
            continue
        seen.add(a)
        stack.extend(
            n for n in run.pointing.get(a, set()) | run.waits.get(a, set()) if n in run.pending
        )
    return False


def _output(run: Run, key: str, spec: Spec | None, value: Any) -> Any:
    """What `OUT{key: value}` gives: the Spec filled, or the value itself where the run declares no output."""
    try:
        if isinstance(value, lndl.Aliases):
            return _named(run, key, spec, value)
        value = _deref(run, key, spec, value)
        if spec is None or isinstance(value, spec):
            return value
        if issubclass(spec, RootModel):
            return _of_root(spec, value)
        if isinstance(value, dict):  # a pointed-at lvar is text; the field decides
            return _filled(spec, value)
        required = [n for n, f in spec.model_fields.items() if f.is_required()]
        if len(spec.model_fields) != 1 and len(required) != 1:
            raise lndl.LNDLError(
                f"OUT{{{key}: ...}}: {key} has several fields; give a dict literal or aliases"
            )
        return spec.model_validate(_keyed(spec, {(required or list(spec.model_fields))[0]: value}))
    except ValidationError as e:
        run.unfit = e
        raise lndl.LNDLError(f"OUT{{{key}: ...}}: {_validation_text(e)}") from None


def _named(run: Run, key: str, spec: Spec | None, aliases: lndl.Aliases) -> Any:
    """What the values under `aliases` give. Each has a place in it or is told to the model, but for a command beside
    fields: a list names one also to have it waited for (ADR-0149/C1)."""
    fields: dict[str, Any] = {}
    by: dict[str, str] = {}
    whole: dict[str, Any] = {}
    for alias in aliases:
        value, fld = _value(run, key, spec, alias), run.fields.get(alias)
        if fld is None:
            whole[alias] = value
        elif by.setdefault(fld, alias) != alias:
            raise lndl.LNDLError(
                f"OUT{{{key}: ...}}: {by[fld]!r} and {alias!r} are both for {fld}. Name the one it is"
            )
        else:
            fields[fld] = value
    said = [run.resolve(alias) for alias in aliases]
    if spec is None:
        if fields and whole:
            raise lndl.LNDLError(_placeless(key, next(iter(whole))))
        return fields or (said[0] if len(said) == 1 else said)
    if fields:
        root = issubclass(spec, RootModel)
        out = _of_root(spec, fields) if root else _filled(spec, fields)
        for alias in whole:
            if alias in run.values or spec.model_fields.keys() - out.model_fields_set:
                raise lndl.LNDLError(_placeless(key, alias))
        return out
    if issubclass(spec, RootModel):
        return _of_root(spec, *(said if len(said) == 1 else ()), said)
    if len(said) == 1:
        return _validate_whole(spec, said[0])
    names = list(spec.model_fields)
    if len(said) != len(names):
        raise lndl.LNDLError(
            f"OUT{{{key}: ...}}: give one alias holding the whole value, or one per field as "
            f"<lvar {key}.field alias>"
        )
    given = {n: _coerce(spec, n, v) for n, v in zip(names, said, strict=True)}
    return spec.model_validate(_keyed(spec, given))


def _placeless(key: str, alias: str) -> str:
    return (
        f"OUT{{{key}: ...}}: {alias!r} is for no field, and stands beside aliases that are. Write "
        f"OUT{{{key}: {{field: *{alias}, ...}}}} if it fills one, or leave it out"
    )


def _left_out(spec: Spec, written: list[str], out: Any) -> str | None:
    """The key of the first field that is among the `written` ones and that `out` was given no value for."""
    given = out.model_fields_set if isinstance(out, BaseModel) else set()
    if given >= spec.model_fields.keys():
        return None
    said = {words(fld) for fld in written}
    return next(
        (
            str(key[0])
            for name, key in field_keys(spec).items()
            if name not in given and said & {words(str(key[0])), words(name)}
        ),
        None,
    )


def _validate_whole(spec: Spec, value: Any) -> BaseModel:
    """One alias holding the whole output: a Spec instance, a JSON object, or, for a Spec with one
    field, the field's value itself (text, a number, a list: `OUT{count: [a]}` with `a` a bare 3)."""
    if isinstance(value, spec):
        return value
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (
            json.JSONDecodeError,
            RecursionError,
            MemoryError,
        ):  # the last two: nested past reading
            pass
    if not isinstance(value, dict):
        fields = list(spec.model_fields)
        if len(fields) != 1:
            name = spec_name(spec)
            raise lndl.LNDLError(
                f"{name} has fields {fields}: give one <lvar {name}.<field> alias> per field and "
                f"OUT{{{name}: [the aliases]}}, or one alias holding a JSON object"
            )
        value = _keyed(spec, {fields[0]: _coerce(spec, fields[0], value)})
    else:
        value = _by_key(spec, value)
    return spec.model_validate(value)


def _of_root(spec: Spec, *said: Any) -> Any:
    """The first of `said` that is a value of a `RootModel`. It may stand under `root`, the one field the class has."""
    why = None
    for value in said:
        under = isinstance(value, dict) and value.keys() == {"root"}
        for one in (value, value["root"]) if under else (value,):
            try:
                return spec.model_validate(_coerce(spec, "root", one))
            except ValidationError as e:
                why = e if under or why is None else why
    raise why


def _request(spec: Spec, args: dict[str, Any]) -> BaseModel:
    """The request of a command, from its arguments. One that the Spec does not read is refused: the command would run
    as if it had not been written."""
    if stray := unread(spec, args):
        takes = ", ".join(str(key[0]) for key in field_keys(spec).values()) or "none"
        raise lndl.LNDLError(
            f"invalid arguments: {spec_name(spec)} has no {', '.join(map(repr, stray))}. It takes {takes}"
        )
    return spec.model_validate(args)


def _by_key(spec: Spec, fields: dict[Any, Any]) -> dict[Any, Any]:
    """`fields`, as the model wrote their keys, under the keys the Spec reads (`read_keys`)."""
    try:
        keys = read_keys(spec, fields)
    except ValueError as e:
        raise lndl.LNDLError(f"{spec_name(spec)}: {e}") from None
    return {keys[key]: value for key, value in fields.items()}


def _filled(spec: Spec, fields: dict[Any, Any]) -> Any:
    """The Spec filled from `fields`, as the model wrote their keys. A key fills the field whose key
    (`field_keys`) it is, else the field of that name. Text under a key that fields are read from
    inside of is read as a literal."""
    keys = field_keys(spec)
    named = {key[0]: name for name, key in keys.items() if len(key) == 1}
    around = {key[0] for key in keys.values() if len(key) > 1} - named.keys()
    return spec.model_validate(
        {
            k: _literal(v) if k in around else _coerce(spec, named.get(k, k), v)
            for k, v in _by_key(spec, fields).items()
        }
    )


def _coerce(spec: Spec, fld: str, value: Any) -> Any:
    """Text arriving for a field. Kept as written wherever the field takes text (`str`, `str | int`,
    a Literal of strings): a quoted value in a dict literal means the string. Read as a JSON or
    Python literal only for a field that cannot take text at all (a list, a number, a bool: what a
    namespaced lvar holds when its field is not text). The Spec stays the validator (ADR-0148/C1)."""
    info = spec.model_fields.get(fld)
    if info is None or not isinstance(value, str):
        return value
    if info.annotation is not Any:
        try:
            # built per call, never cached by Spec: a rebuilt Spec keeps its class and changes its fields
            TypeAdapter(info.annotation).validate_python(value, strict=True)
        except ValidationError:
            pass
        else:
            return value
    return _literal(value)


def _literal(value: Any) -> Any:
    """Text that is a JSON or a Python literal as what it says, anything else as it is."""
    if not isinstance(value, str):
        return value
    for reader in (json.loads, ast.literal_eval):
        try:
            return reader(value)
        # TypeError: a literal with an unhashable key; RecursionError, MemoryError: one nested past
        # what the reader walks, which the model is told of as any other value the field refuses
        except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError):
            continue
    return value


def _output_guidance(emits: tuple[Spec, ...], *, brief: bool = False) -> str:
    lines = [
        "OUTPUT",
        "Give every field. One that shows a default may be left out when you have nothing to say in it."
        if brief
        else "Finish by filling these with OUT{}. For each output, one <lvar name.field alias> per "
        "field (a list or number field takes a JSON literal), or one <lact name.field alias> whose "
        "result fills the field, then OUT{name: [the aliases]}; or give the whole output as a dict "
        "literal, OUT{name: {field: value, ...}}. An output with one field also takes the value "
        'directly: OUT{name: 3} or OUT{name: ["a", "b"]}. A field is required unless it shows a '
        "default.",
    ]
    for spec in emits:
        lines.append(render_guidance(spec))
    return "\n".join(lines)


async def _settle(
    run: Run, tasks: list[asyncio.Task], by_deadline: bool = True, limit: _Limit | None = None
) -> tuple[list[asyncio.Task], float | None]:
    """Wait for the turn's commands, under the run's deadline unless `by_deadline` is False: one still
    running when it passes is cancelled, and a grant of time while it waits moves it, as it moves a
    walk's. A cancelled command has settled itself as a RESULT; any other way out of a command task
    is the runtime's own defect and is raised, never dropped, and a turn does not wait for its other
    commands first: the reap of the run it aborts cancels them. Each task is seen through once: what a
    settle did not wait for (a command `OUT{}` did not name) is seen through by the reap. The tasks its
    own deadline cancelled are returned, with the time budget that deadline came from. A walk hands in
    the `_Limit` it settles under, so its writes can ask whether that deadline fired, and its own list
    of tasks, which grows while it settles: a value a command's argument reads may launch a command.
    One launched before the deadline is waited for and cut as the rest are; one launched after it is
    refused where it starts."""
    cut: list[asyncio.Task] = []
    budget = defect = None
    until = asyncio.FIRST_EXCEPTION if by_deadline else asyncio.ALL_COMPLETED
    if tasks:
        if limit is None:
            limit = _Limit(run) if by_deadline else asyncio.timeout_at(None)
        try:
            async with limit:
                if by_deadline:
                    run.timeouts.add(limit)
                try:
                    # only tasks still running are waited on, so each pass yields to the loop
                    while waited := [task for task in tasks if not task.done()]:
                        if by_deadline and (defect := _defect(tasks)) is not None:
                            break
                        await asyncio.wait(waited, return_when=until)
                finally:
                    run.timeouts.discard(limit)
        except TimeoutError:  # only this limit raises it: the wait itself never does
            budget = limit.budget  # the run's deadline fired, so this limit is the run's `_Limit`
            for task in list(tasks):
                if not task.done():
                    task.cancel()
                    cut.append(task)
        if defect is not None:  # the tasks still running are left to the reap of the aborted run
            run.tasks.difference_update([task for task in tasks if task.done()])
            raise defect
        seen = 0
        while seen < len(
            tasks
        ):  # a task the cut let start is refused there, and is seen through too
            seen = len(tasks)
            results = await asyncio.gather(*tasks, return_exceptions=True)
        run.tasks.difference_update(tasks)
        for r in results:
            if isinstance(r, BaseException) and not isinstance(r, asyncio.CancelledError):
                raise r
    return cut, budget


def _defect(tasks: list[asyncio.Task]) -> BaseException | None:
    """What the first of the ended tasks to end by an error raised; a cancelled one has settled itself."""
    ended = (task for task in tasks if task.done() and not task.cancelled())
    return next((e for task in ended if (e := task.exception()) is not None), None)


def _left(run: Run) -> float | None:
    """What the time budget leaves: the deadline beside a settle (ADR-0150/C2); None without one."""
    if run.bounds["time_budget"] is None:
        return None
    return max(0.0, run.bounds["time_budget"] - run.elapsed)


def _deadline(run: Run) -> float | None:
    """Where the time budget ends on the event loop's clock; None without one."""
    left = _left(run)
    return None if left is None else asyncio.get_running_loop().time() + left


async def _waited(task: asyncio.Future) -> Any:
    """`task`'s result once it ends, with nothing cancelled: a waiter cut here leaves the task running,
    as under a shield. A shield would also have the loop report the task's later failure as nobody's
    (CPython 3.14.7), when the task's owner is still there to read it."""
    if not task.done():
        await asyncio.wait((task,))
    return task.result()


def _unasked(run: Run) -> None:
    """No answer another actor still owes this run is waited for past its end."""
    for _alias, answer in run.asked.values():
        if not answer.done():
            answer.cancel()


async def _reap(run: Run) -> None:
    """At the run's end, whatever is still pending is cancelled and waited for, so its cancelled
    RESULT is on the record when `run` returns and no command task outlives it (ADR-0149/C4); every
    task no settle saw through is seen through here, so a defect in one `OUT{}` did not name is raised
    before the run returns (ADR-0149/C4)."""
    for task in run.pending.values():
        task.cancel()
    await _settle(run, list(run.tasks), by_deadline=False)
    if (
        run.calls
    ):  # each in a task of its caller, which goes on after the call and is not waited for
        await asyncio.wait(run.calls)


async def _reaped(run: Run) -> asyncio.CancelledError | None:
    """The abort's reap, seen through whatever else cancels the run meanwhile: a second cancel is held
    until the reap is done, so no command task outlives the run and its cancelled RESULT is on the
    record. It is returned when one arrived."""
    return await seen_through(_reap(run))


def _closure(run: Run) -> str:
    """The SYSTEM entry a run that ends by an outcome appends after the reap (ADR-0153/C1): the outcome
    and the commands cancelled since the last notification, which no notification told."""
    last = run.record.latest(Kind.SYSTEM)
    since = last.seq if last is not None else -1
    cancelled = [
        e.alias
        for e in run.record
        if e.kind is Kind.RESULT
        and e.seq > since
        and getattr(e.content, "reason", None) == "cancelled"
    ]
    outcome = "Success" if isinstance(run.outcome, Success) else repr(run.outcome)
    lines = [f"<system closure seq={run.record.seq}>", f"outcome: {outcome}"]
    if cancelled:
        lines.append("cancelled: " + ", ".join(cancelled))
    lines.append("</system>")
    return "\n".join(lines)


def _hook_name(fn: Any) -> str:
    return getattr(fn, "__name__", None) or type(fn).__name__


def _hook_failed(provenance: dict[str, Any], hook: Any, e: Exception) -> None:
    """What a hook raised, in full, for the entry of its command. Nobody planned the text and it can hold a
    path, an argument or a key, so the model is told the class (ADR-0161 D1)."""
    said = f"{_hook_name(hook)}: {type(e).__name__}: {e}"
    provenance.setdefault("hook_failures", []).append(said)


def _hooks_failed(run: Run) -> dict[str, Any]:
    """What hooks raised about an `out`, which has no entry of its own, for the entry about to land."""
    said, run.hook_failures = run.hook_failures, []
    return {"hook_failures": said} if said else {}


def _validation_text(e: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}" for err in e.errors()
    )


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, BaseModel):
        # ValueError: pydantic's serialization error, of a field JSON cannot hold
        with contextlib.suppress(ValueError):
            return value.model_dump_json()
    return row_json(value, ensure_ascii=False)


def _value(run: Run, key: str, spec: Spec | None, name: str) -> Any:
    """What `name` stands for in `OUT{key: ...}`. A command that failed has nothing to give a Spec."""
    try:
        value = run.resolve(name)
    except KeyError:
        raise lndl.LNDLError(f"OUT{{{key}: ...}}: {name!r} was never declared") from None
    if spec is not None and isinstance(value, Result) and not value.ok:
        raise lndl.LNDLError(f"OUT{{{key}: ...}}: {name!r} did not succeed: {value.error}")
    return value


def _deref(run: Run, key: str, spec: Spec | None, value: Any) -> Any:
    """Pointers inside an OUT literal resolve to what they name; one that names nothing is an error."""
    if isinstance(value, Pointer):
        return _value(run, key, spec, value.name)
    if isinstance(value, dict):
        return {k: _deref(run, key, spec, v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_deref(run, key, spec, v) for v in value]
    return value


def captured(value: Any, memo: dict[int, Any] | None = None) -> Any:
    """A value as a capture holds it (ADR-0154/C1): a scalar shared, a list, dict, set or tuple copied,
    a Spec instance or a Result rebuilt on captured fields and extras; a value reached twice, or a list
    or dict holding itself, is copied once."""
    memo = {} if memo is None else memo
    if id(value) in memo:
        return memo[id(value)]
    if isinstance(value, dict):
        memo[id(value)] = out = {}
        out.update((k, captured(v, memo)) for k, v in value.items())
        return out
    if isinstance(value, list):
        memo[id(value)] = out = []
        out.extend(captured(v, memo) for v in value)
        return out
    if isinstance(value, tuple):
        memo[id(value)] = out = tuple(captured(v, memo) for v in value)
        return out
    if isinstance(value, set):
        memo[id(value)] = out = {captured(v, memo) for v in value}
        return out
    if isinstance(value, BaseModel):
        update = {k: captured(getattr(value, k), memo) for k in type(value).model_fields}
        update.update((k, captured(v, memo)) for k, v in (value.model_extra or {}).items())
        memo[id(value)] = out = value.model_copy(update=update)
        return out
    if isinstance(value, Result):
        memo[id(value)] = out = dataclasses.replace(value, value=captured(value.value, memo))
        return out
    return value


def _fields(spec: BaseModel) -> dict[Any, Any]:
    # the declared fields only: a computed field is no input, and a spec that forbids extras refuses it.
    # Each sits where validation reads it, at the key `field_key` names, and the extras a spec keeps
    # come along; an alias path reads an int key from a dict as from a list
    cls = type(spec)
    return _keyed(
        cls, {name: getattr(spec, name) for name in cls.model_fields}, dict(spec.model_extra or {})
    )


def _keyed(spec: Spec, values: dict[str, Any], out: dict[Any, Any] | None = None) -> dict[Any, Any]:
    """Field values by field name, each set in `out` where validation reads it (`field_key`)."""
    out = {} if out is None else out
    keys = field_keys(spec)
    for name, value in values.items():
        *walk, last = keys[name]
        node = out
        for key in walk:
            node = node.setdefault(key, {})
        node[last] = value
    return out


def _plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def _typename(value: Any) -> str:
    if isinstance(value, str):
        return f"str[{len(value)}]"
    if isinstance(value, list | tuple | dict):
        return f"{type(value).__name__}[{len(value)}]"
    return type(value).__name__


def _tokens(messages: list[Message]) -> int:
    images = sum(isinstance(p, Image) for m in messages for p in m.parts)
    return sum(len(m.content) for m in messages) // 4 + images * IMAGE_TOKENS


def _shown(view: list[ViewEntry]) -> set[int]:
    """The results the model can read in this view: not hidden, not standing under a summary."""
    return {
        v.entry.seq
        for v in view
        if v.entry.kind is Kind.RESULT and not v.hidden and v.summary is None
    }


def _system(run: Run) -> str:
    """The system text of the profile, then that of the conversation; one that stands alone is as it was written."""
    texts = [run.profile.system]
    texts += [e.content for e in run.record.entries[:1] if is_head(e)]
    texts = [text for text in texts if text.strip()]
    return texts[0] if len(texts) == 1 else "\n\n".join(text.strip() for text in texts)


def _messages(run: Run, view: list[ViewEntry]) -> list[Message]:
    """The view as messages, after the system message, which has the head of the conversation; a run of hidden
    results is one placeholder line."""
    messages: list[Message] = []
    i = 1 if view and is_head(view[0].entry) and view[0].summary is None else 0
    while i < len(view):
        if view[i].hidden:
            j = i
            while j < len(view) and view[j].hidden:
                j += 1
            messages.append(_placeholder(run, [v.entry for v in view[i:j]]))
            i = j
            continue
        e, summary = view[i].entry, view[i].summary
        if summary is None:
            messages.append(_whole(run, e))
        else:
            text = f"[summary before {e.name}] {summary}"
            messages.append(Message("user", text, name=e.name, run=run.id, folded=True))
        i += 1
    return messages


def _reached_by(run: Run) -> str:
    """How the model of the run gets at an entry that is out of its view."""
    specs = run.profile.specs
    return "name or context.show" if specs is None or "context.show" in specs else "name"


def _placeholder(run: Run, entries: list[Entry]) -> Message:
    """Hidden entries, named with their size, so the model knows what it can reopen."""
    parts = []
    for e in entries:
        part = run.parts.get(e.seq)
        if part is None:
            size = _tokens([_whole(run, e)])
            what = e.kind.name.lower()
            if e.kind is Kind.RESULT:
                # that of an earlier run has its call's arguments with the name, of any length
                of = e.content.spec
                what = f"{e.alias} {of if len(of) <= 80 else of[:79] + '…'}"
            part = run.parts[e.seq] = f"{e.name} {what} ~{size} tokens"
        run.rendered.pop(e.seq, None)  # its text is not kept while it is out of view
        parts.append(part)
    return Message(
        "user",
        f"[hidden; *{_reached_by(run)} reopens: " + ", ".join(parts) + "]",
        name=entries[0].name,
        run=run.id,
        folded=True,
    )


def _whole(run: Run, e: Entry) -> Message:
    """An entry as the view shows it whole, rendered the first time it is asked for."""
    message = run.rendered.get(e.seq)
    if message is None:
        message = run.rendered[e.seq] = _message(run, e)
    return message


def _message(run: Run, e: Entry) -> Message:
    if e.kind is Kind.INPUT:
        return _asked(run, e)
    if e.kind is Kind.SYSTEM:
        # the runtime's own fold rides a notification; a session-keeping backend reads the mark
        fold_mark = "fold" if isinstance(e.meta.get("directive"), Directive) else None
        return Message("system", e.content, name=e.name, spec=fold_mark, run=run.id)
    if e.kind is Kind.TEXT:
        return Message("assistant", e.content, name=e.name, run=run.id)
    res: Result = e.content
    body = _text(res.value) if res.ok else f"error: {res.error}"
    # the command that landed; a failed one left the view as it was. A session-keeping backend reads
    # what a directive changed off the view itself, never off this mark
    spec = res.spec if res.ok else None
    label = "" if run.profile.language == "plain" else f"{e.name} {e.alias} "
    text = f"[{label}{res.spec}] {body}"
    return Message("user", text, name=e.name, spec=spec, run=run.id)


def _asked(run: Run, e: Entry) -> Message:
    """An input as the model is sent it: as written in a plain chat, and under its name in a run that
    acts. Its images stay in their places among its texts."""
    label = ""
    if run.profile.language != "plain":
        sender = f" from {e.meta['origin']}" if e.meta.get("inbound") else ""
        label = f"[{e.name}{sender}] "
    parts = parts_of(e.content)
    if parts is None:
        return Message("user", label + _text(e.content), name=e.name, run=run.id)
    parts = tuple(p for p in parts if isinstance(p, Image) or p.strip())  # blank text is refused
    if label and isinstance(parts[0], str):
        parts = (label + parts[0], *parts[1:])
    elif label:
        parts = (label.rstrip(), *parts)
    return Message("user", parts_text(parts), name=e.name, run=run.id, parts=parts)
