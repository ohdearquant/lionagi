"""The record and the view (ADR-0154).

The record is append-only and has four kinds. Every entry has a monotonic sequence number and a
short name derived from it; names are pointers and live as long as the record. What the model
sees is a view folded from context directives plus the defaults.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, get_args

from pydantic import BaseModel

__all__ = (
    "whole_text",
    "Kind",
    "Detail",
    "IMAGE_TOKENS",
    "Image",
    "parts_of",
    "parts_text",
    "jsonable",
    "row_json",
    "Entry",
    "is_head",
    "Op",
    "Directive",
    "Record",
    "ViewEntry",
    "directives",
    "fold",
)


def whole_text(text: str) -> str:
    """`text` as UTF-8 can hold it, which is what a request and a file take. JSON writes a character such as an
    emoji as two halves, and a text cut between them holds one: two halves that stand together are joined, and a
    half that stands alone is U+FFFD, the sign for a character that could not be read."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


class Kind(Enum):
    INPUT = "input"
    SYSTEM = "system"
    TEXT = "text"
    RESULT = "result"


# A leading underscore: the record's names and the model's aliases never collide (an alias starting
# with `_` is refused), so `_r6` is entry 6 whatever the model called its sixth command.
_PREFIX = {Kind.INPUT: "_in", Kind.SYSTEM: "_sys", Kind.TEXT: "_m", Kind.RESULT: "_r"}


Detail = Literal["auto", "low", "high"]
_DETAILS = get_args(Detail)
# what one image adds to a size measured in tokens. A provider charges by the picture's own size, which its
# address does not tell: Anthropic's most is 1,568 for a picture on most models and 4,784 on the newest
IMAGE_TOKENS = 1_600
_ADDRESS = re.compile(r"https?://[^\s\x00-\x1f\x7f/?#]+[^\s\x00-\x1f\x7f]*", re.IGNORECASE)
_PICTURE = re.compile(r"data:image/(?:png|jpe?g|gif|webp);base64,[A-Za-z0-9+/]+={0,2}")


@dataclass(frozen=True, repr=False)
class Image:
    """One image of an input (ADR-0158 D7): the http(s) address it is at, which the provider fetches, or
    the picture itself as `data:image/<png, jpeg, gif or webp>;base64,...`. `detail` is how closely the
    model is asked to look, for a provider that has such a setting.

    A picture may be of any size here, as an input's text may be of any length: each provider refuses what
    is over its own limit. A program that takes pictures from other people sets its limit before it makes
    an `Image` of one."""

    url: str
    detail: Detail = "auto"

    def __post_init__(self) -> None:
        if not isinstance(self.url, str) or not (
            _PICTURE.fullmatch(self.url) or _ADDRESS.fullmatch(self.url)
        ):
            raise ValueError(
                "an image is an http(s) address or data:image/<png, jpeg, gif or webp>;base64,..., "
                f"not {repr(self.url)[:80]}"
            )
        if self.detail not in _DETAILS:
            raise ValueError(f"image detail {self.detail!r} is not one of {', '.join(_DETAILS)}")

    def __repr__(
        self,
    ) -> str:  # a picture's own data is long, and an error or a log would hold it whole
        url = self.url if len(self.url) <= 80 else self.url[:79] + "…"
        return f"Image({url!r}, detail={self.detail!r})"

    @property
    def data(self) -> tuple[str, str] | None:
        """The media type and the base64 text of a picture given itself; None for an address."""
        head, given, data = self.url.partition(";base64,")
        if not given or not head.startswith("data:"):
            return None
        media = head.removeprefix("data:")
        return "image/jpeg" if media == "image/jpg" else media, data


def parts_of(content: Any) -> tuple[str | Image, ...] | None:
    """An input's content as its parts when one of them is an image; None for text, and for any other
    value, which the model is sent as text."""
    if not isinstance(content, list | tuple) or not any(isinstance(p, Image) for p in content):
        return None
    return tuple(p if isinstance(p, str | Image) else str(p) for p in content)


def parts_text(parts: Iterable[str | Image]) -> str:
    """The text of an input's parts, its images left out."""
    return "\n\n".join(p for p in parts if isinstance(p, str) and p.strip())


# what a row holds of a value json cannot write for its depth
_DEPTH = 100
_TOO_DEEP = "<nested too deeply to write>"


def jsonable(value: Any) -> Any:
    """The `default=` of every JSON write of a value: a pydantic model as its `model_dump(mode="json")`,
    whatever that is (an object of its fields, computed ones included, a list or a scalar), so a model and
    a replay read that JSON; anything else, or a model with a field JSON cannot hold, as its str, and an
    object whose str raises as the name of its type."""
    if isinstance(value, BaseModel):
        try:
            return value.model_dump(mode="json")
        except ValueError:  # pydantic's serialization error: a field of a type it cannot write
            pass
    return _str(value)


def _str(value: Any) -> str:
    try:
        return str(value)
    except Exception:  # its own __str__ raised: the row is written all the same
        return f"<{type(value).__name__}>"


def row_json(value: Any, **kw: Any) -> str:
    """`value` as JSON, for a row or for a model to read, `kw` passed to `json.dumps`: what JSON cannot
    hold, `jsonable` writes as its str (ADR-0156 D2), and a key JSON cannot hold (one that is not a string
    or a number) and a value that holds itself are written the same way, each as its str, so the run or the
    chat goes on. A replay reads that part back as the str, as it reads anything else `jsonable` wrote.
    Of a value nested too deeply to write, what lies under `_DEPTH` levels is written as `_TOO_DEEP`."""
    try:
        return json.dumps(value, default=jsonable, **kw)
    except (TypeError, ValueError, RecursionError):  # ValueError: a value that holds itself
        return json.dumps(_carried(value, frozenset()), default=jsonable, **kw)


def _carried(value: Any, path: frozenset[int]) -> Any:
    if not isinstance(value, dict | list | tuple):
        return value
    if id(value) in path:  # the value holds itself here
        return _str(value)
    if len(path) == _DEPTH:
        return _TOO_DEEP
    inner = path | {id(value)}
    if isinstance(value, dict):
        return {(k if _key(k) else str(k)): _carried(v, inner) for k, v in value.items()}
    return [_carried(v, inner) for v in value]


def _key(k: Any) -> bool:
    """Whether JSON writes `k` as an object's key."""
    return k is None or isinstance(k, str | int | float | bool)


@dataclass(frozen=True)
class Entry:
    seq: int
    kind: Kind
    content: Any
    alias: str | None = None  # the model's own name for it, when it gave one
    turn: int = 0
    meta: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(
            self.kind, Kind
        ):  # a bare "text" too: the kind is the member, never its value
            raise ValueError(
                f"entry kind {self.kind!r} is not one of {', '.join(str(k) for k in Kind)}"
            )

    @property
    def name(self) -> str:
        """The runtime's name: kind prefix plus sequence, `_in3`, `_sys12`, `_m40`, `_r41`."""
        return f"{_PREFIX[self.kind]}{self.seq}"


def is_head(entry: Entry) -> bool:
    """Whether it is the system text of the conversation a run opens with, and no notice of the run's. A model is
    sent it in the request's system message, with what its profile says there."""
    return entry.kind is Kind.SYSTEM and entry.meta.get("head") is True


Op = Literal["hide", "show", "summarize"]
_OPS = get_args(Op)


@dataclass(frozen=True)
class Directive:
    """One view directive, carried by a context command's RESULT or by a fold event's SYSTEM entry."""

    op: Op
    refs: tuple[str, ...]
    text: str = ""
    # the seq of the entry that carried it: a command's RESULT, or a fold event's SYSTEM
    at: int = 0
    # the targets, looked up once when the directive was made: the fold reads these and never `refs`
    seqs: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if self.op not in _OPS:
            raise ValueError(f"directive op {self.op!r} is not one of {', '.join(_OPS)}")


class Record:
    """Append-only. `get(name)` resolves a runtime name (`_r41`) or a model alias to its entry."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self._entries: list[Entry] = []
        self._aliases: dict[str, int] = {}
        # kept as entries land, so a view is built without reading the whole record again: each entry
        # as a view shows it whole, and the entries that carry a directive
        self._whole: list[ViewEntry] = []
        self._carriers: list[Entry] = []

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[Entry]:
        return iter(self._entries)

    @property
    def entries(self) -> tuple[Entry, ...]:
        return tuple(self._entries)

    @property
    def seq(self) -> int:
        """The sequence the next append will take; a checkpoint is this number."""
        return len(self._entries)

    def append(
        self, kind: Kind, content: Any, *, alias: str | None = None, turn: int = 0, **meta
    ) -> Entry:
        """The entry, as it lands. A directive it carries is in `meta` here: the view reads none
        written into an entry's `meta` later."""
        entry = Entry(
            seq=len(self._entries), kind=kind, content=content, alias=alias, turn=turn, meta=meta
        )
        self.keep(entry)
        return entry

    def keep(self, entry: Entry) -> None:
        """Appends an entry somebody made for this record, as it is. Its `seq` has to be the record's
        next: the caller checks that, and this does not."""
        if (alias := entry.alias) is not None:
            if alias.startswith("_"):  # the record's namespace, present and future names
                raise ValueError(
                    f"alias {alias!r} starts with _, which the record keeps for its own names"
                )
            if alias in self._aliases:
                raise ValueError(
                    f"alias {alias!r} already names {self.by_seq(self._aliases[alias]).name}"
                )
            if self.get(alias) is not None:  # not an alias, so a runtime name in use
                raise ValueError(f"alias {alias!r} is the name of an entry on the record")
            self._aliases[alias] = entry.seq
        self._entries.append(entry)
        self._whole.append(ViewEntry(entry))
        if "directive" in entry.meta or "consumed" in entry.meta:
            self._carriers.append(entry)

    def by_seq(self, seq: int) -> Entry:
        return self._entries[seq]

    def get(self, name: str) -> Entry | None:
        """A runtime name (`_r41`) or a model alias. None when nothing is called that."""
        if name in self._aliases:
            return self._entries[self._aliases[name]]
        for kind, prefix in _PREFIX.items():
            if not name.startswith(prefix):
                continue
            # ASCII digits only: `str.isdigit` also takes `²`, which `int` refuses, and `١`, which it
            # reads as 1. No seq has more significant digits than the record's length, so a longer
            # name is nothing and `int` never meets one past its digit limit.
            digits = name[len(prefix) :]
            value = digits.lstrip("0")
            if digits.isascii() and digits.isdigit() and len(value) <= len(str(len(self._entries))):
                seq = int(value or "0")
                if seq < len(self._entries) and self._entries[seq].kind is kind:
                    return self._entries[seq]
        return None

    def has_alias(self, alias: str) -> bool:
        return alias in self._aliases

    def latest(self, kind: Kind) -> Entry | None:
        for e in reversed(self._entries):
            if e.kind is kind:
                return e
        return None

    def of_kind(self, kind: Kind) -> list[Entry]:
        return [e for e in self._entries if e.kind is kind]


@dataclass(frozen=True)
class ViewEntry:
    entry: Entry
    summary: str | None = None  # when this entry stands in front of a hidden span
    hidden: bool = False  # a hidden entry: rendered as a placeholder that names it, never its value


def directives(record: Record, consumed: Iterable[Directive] = ()) -> list[Directive]:
    """Directives in the order of their `at`, off the RESULT of a context command or a notification's
    SYSTEM entry: the hides of what a program consumed, each dated at its consumption and so earlier
    than the notification carrying it, then the fold event. A consumption dated `at` happened before
    the entry at that seq landed (a reader settles before its RESULT, a branch reads before the next
    entry), so among equals the consumed hides come first: a show carried by that
    entry stands over them (ADR-0155/D3); record order settles the rest. `consumed`: hides not on the
    record yet, the ones the notification being written will carry, folded as they will be."""
    out: list[tuple[int, int, Directive]] = [(d.at, 0, d) for d in consumed]
    for e in record._carriers:
        if e.kind in (Kind.RESULT, Kind.SYSTEM):
            out += [(d.at, 0, d) for d in e.meta.get("consumed") or () if isinstance(d, Directive)]
            d = e.meta.get("directive")
            if isinstance(d, Directive):
                out.append((d.at, 1, d))
    return [d for _, _, d in sorted(out, key=lambda t: t[:2])]


def fold(
    record: Record, *, protect_input: bool = True, consumed: Iterable[Directive] = ()
) -> list[ViewEntry]:
    """The view: the record after the directives.

    Nothing leaves the view on its own: every entry stays where it landed, so one render differs from
    the last only by what was appended and the provider's prefix cache holds. Directives then apply
    by date (`at`, record order among equal dates), wherever they ride: `hide` removes, `show` brings
    back, `summarize` removes and puts its text in front of where the span began. A hidden entry
    keeps a placeholder (`hidden=True`) so the model knows what it can reopen; one under a summary
    does not, the summary names it. A directive reaches only entries earlier than its date; INPUT is
    never hidden unless `protect_input` is False. A target that is no entry of the record is skipped. The
    runtime's own fold event (the view past its budget, ADR-0154/C2) is a `hide` directive on the notification
    that announces it, so it happens once and replays like any other.
    """
    found = directives(record, consumed)
    if not found:
        return list(record._whole)
    entries = record.entries
    hidden: set[int] = set()
    spans: list[tuple[str, set[int]]] = []  # each summary's text and the entries it still replaces

    for d in found:
        # earlier than its date and on the record: a row read back from a log may pin a seq past both
        targets = [s for s in d.seqs if 0 <= s < min(d.at, len(entries))]
        if protect_input:
            targets = [s for s in targets if entries[s].kind is not Kind.INPUT]
        if d.op == "hide":
            hidden.update(targets)
        elif d.op == "show":
            hidden.difference_update(targets)
            # A shown entry is back as itself (ADR-0154/C3) and leaves every span it was under; the
            # rest of a span stays summarized, so its summary still stands.
            for _, members in spans:
                members.difference_update(targets)
        elif d.op == "summarize" and targets:
            hidden.update(targets)
            spans.append((d.text, set(targets)))

    # A summary stands where what it still replaces begins, in the order the summaries were made.
    summarized: set[int] = set()
    summaries: dict[int, list[str]] = {}
    for text, members in spans:
        if members:
            summarized.update(members)
            summaries.setdefault(min(members), []).append(text)

    view: list[ViewEntry] = []
    for e, whole in zip(entries, record._whole, strict=True):
        for text in summaries.get(e.seq, ()):
            view.append(ViewEntry(entry=e, summary=text))
        if e.seq not in hidden:
            view.append(whole)
        elif e.seq not in summarized:
            view.append(ViewEntry(entry=e, hidden=True))
    return view
