"""LNDL: the three constructs the runtime extracts from a turn (ADR-0151/C1).

    <lvar alias>value</lvar>                    name a value
    <lvar spec.field alias>value</lvar>          name a value that fills one field of an output Spec
    <lact alias>name(field=..., x=*other)</lact> request that a thing happen; `*other` is a pointer
    OUT{spec: [alias, ...], other: literal}     finish with typed output

A call's string argument may be a heredoc, `field=<<TAG` then the lines verbatim then `TAG` alone
on a line, so a script or a code block needs no escaping. Everything else in the text is prose and
is ignored. Pointers (`*name`) are left unresolved here; the runtime dereferences them at execution
time.

The program form (ADR-0155): the message as one fenced block of statements, read whole and checked
before anything runs, its expressions evaluated by the runtime over data.

    book = lookup(title="…")
    similar = search(input=*book.title, candidates=*catalog)
    chosen = *similar if *similar != [] else DO search(input=*book.author, candidates=*catalog)
    OUT{books: (b for b in *chosen if b.score > 0.8)}

Python's parser reads the block once `*name`, `DO name(` and `OUT{` are marked; the tree is held to the
closed set below and lowered to nodes: a command, a value, a branch, the output. Nothing
in it is ever handed to `eval`.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import math
import operator
import re
import tokenize
import warnings
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import combinations, pairwise
from keyword import iskeyword
from typing import Any, Protocol

from pydantic import BaseModel

__all__ = (
    "LNDLError",
    "Pointer",
    "Lvar",
    "Lact",
    "pointers_in",
    "Aliases",
    "Out",
    "Program",
    "parse_call",
    "parse_call_noting",
    "stray_tags",
    "parse_out",
    "spans",
    "plain",
    "prose",
    "parse",
    "guidance",
    "form_guidance",
    "LIMIT",
    "Repair",
    "REPAIRS",
    "EvalError",
    "UnknownCommand",
    "Command",
    "Value",
    "Branch",
    "Output",
    "Node",
    "Script",
    "read",
    "pointers",
    "check",
    "Env",
    "evaluate",
    "program_guidance",
)


class LNDLError(ValueError):
    """The turn's LNDL could not be read. The message is what the model is told next turn."""


@dataclass(frozen=True)
class Pointer:
    """`*name`: a reference to a value on the record."""

    name: str


@dataclass(frozen=True)
class Lvar:
    alias: str
    value: str
    spec: str | None = None  # `<lvar spec.field alias>`: which output Spec this fills
    field: str | None = None


@dataclass(frozen=True)
class Lact:
    alias: str
    name: str  # the Spec being asked for
    args: dict[str, Any]  # literals, with Pointer where the model wrote `*name`
    spec: str | None = None  # `<lact spec.field alias>`: the result fills this output field
    field: str | None = None

    def pointers(self) -> list[Pointer]:
        return pointers_in(self.args)


def pointers_in(value: Any) -> list[Pointer]:
    """Every Pointer inside a literal, however nested."""
    found: list[Pointer] = []

    def walk(v: Any) -> None:
        if isinstance(v, Pointer):
            found.append(v)
        elif isinstance(v, dict | list | tuple):
            for x in v.values() if isinstance(v, dict) else v:
                walk(x)

    walk(value)
    return found


class Aliases(list[str]):
    """`[a, b]` in OUT{}: bare names, each an alias. A bracket holding anything else is a literal."""


@dataclass(frozen=True)
class Out:
    fields: dict[str, Aliases | Any]  # spec name -> aliases, or a literal


@dataclass(frozen=True)
class Program:
    lvars: list[Lvar] = field(default_factory=list)
    lacts: list[Lact] = field(default_factory=list)
    out: Out | None = None
    problems: list[str] = field(default_factory=list)  # constructs dropped from this turn, and why
    repairs: list[str] = field(
        default_factory=list
    )  # each repair a call's reading applied, by name
    declared: list[tuple[str, str]] = field(
        default_factory=list
    )  # the output and the field each tag names, that of a tag which was left out too

    @property
    def aliases(self) -> set[str]:
        return {v.alias for v in self.lvars} | {a.alias for a in self.lacts}


_NEXT = r"</?l(?:var|act)\b|\bOUT\s*\{"
_HEAD = rf"(?:(?!{_NEXT})[^>])"  # one character of a header, which ends at the latest where the next construct begins
_OPEN_TAG = re.compile(rf"<(lvar|lact)\s++(?!>)({_HEAD}++)>")
# an opener or a closer of either kind; a closer also one cut before its `>` by the next construct or the end
_ANY_TAG = re.compile(rf"<(/)?(lvar|lact)(?:\s{_HEAD}*+)?(?:>|(?(1)(?={_NEXT}|\Z)|(?!)))")
_IDENT = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
# the reader's own names for a pointer and a heredoc while Python's parser reads the call; a name the
# model wrote with the same `__` start is refused, so no string, and no name it writes, is taken for one
_PTR = "__ptr_"
_DOC = "__doc_"
_ARG = "__arg_"  # an argument's name; one the model wrote with this start is given another
_WORDS = {
    "true": True,
    "false": False,
    "null": None,
}  # JSON's spellings, where Python's were expected
_DEEP = "it is nested too deeply to read"
_CALLISH = re.compile(r"^[A-Za-z_][\w.]*\s*\(")
# `key=<<TAG` then the lines verbatim then TAG alone on a line: a string argument with no escaping.
# Shell's heredoc, which is how models already write multi-line text; `<<'TAG'` is accepted too.
# The closing line may be followed by `,` or `)`, by the next argument with the comma left out
# (repaired downstream), or by nothing (the call's closers left off, repaired likewise).


_ATTR = re.compile(r"""^(?:alias|name|id)\s*=\s*["']?([^"'\s]+)["']?$""")


def _header(raw: str, tag: str) -> tuple[str, str | None, str | None]:
    """`alias` or `spec.field alias` -> (alias, spec, field). `alias="x"` is read as `x`."""
    tokens = [(_ATTR.match(t) or [t, t])[1] for t in raw.split()]
    if len(tokens) == 1 and "." not in tokens[0]:
        alias = tokens[0]
        spec = fld = None
    elif len(tokens) == 1:  # `<lvar report.summary>`: the field name doubles as the alias
        alias = tokens[0]
        spec, fld = tokens[0].split(".", 1)
    elif len(tokens) == 2 and "." in tokens[0]:
        spec, fld = tokens[0].split(".", 1)
        alias = tokens[1]
    else:
        raise LNDLError(
            f"<{tag} {raw}>: the header is `alias` or `spec.field alias`, space separated"
        )
    if not _IDENT.match(alias):
        raise LNDLError(f"<{tag} {raw}>: {alias!r} is not a valid alias")
    if alias in ("True", "False", "None"):
        # OUT{} reads these three spellings as Python literals, never as Aliases (`parse_out` below),
        # so a declared alias here would resolve to the wrong value with no notice.
        raise LNDLError(
            f"<{tag} {raw}>: alias {alias!r} reads as a Python literal in OUT{{}}; pick another"
        )
    return alias, spec, fld


class _Literal(ast.NodeTransformer):
    """The names that stand for a value in a literal, `true` or a pointer's or a heredoc's, replaced
    by the value, so `literal_eval` reads it as a constant."""

    def __init__(self, values: dict[str, Any]):
        self.values = values

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id in self.values:
            return ast.copy_location(ast.Constant(self.values[node.id]), node)
        return node


def _marks(nodes: Iterable[ast.expr], pointers: list[str], docs: list[str] = ()) -> dict[str, Any]:
    """What the reader's own names in `nodes` stand for: each `__ptr_N` a Pointer, each `__doc_N` a
    heredoc's text. Each stands once; any other `__` name, or one standing twice, the model wrote,
    and it is refused rather than read as one of them."""
    values: dict[str, Any] = {f"{_PTR}{i}": Pointer(n) for i, n in enumerate(pointers)}
    values |= {f"{_DOC}{i}": d for i, d in enumerate(docs)}
    written = Counter(
        n.id
        for node in nodes
        for n in ast.walk(node)
        if isinstance(n, ast.Name) and n.id.startswith("__")
    )
    extra = next(iter(written - Counter(values.keys())), None)
    if extra is not None:
        raise LNDLError(f"{extra}: a name starting with __ is the reader's own, never a value")
    return values


_HEREDOC_AT = re.compile(r"=\s*<<\s*['\"]?([A-Za-z_]\w*)['\"]?[ \t]*\r?\n")
# the closing line: the tag alone, followed by `,` or `)`, by the next argument, or by nothing (`end`:
# the end of a call's text, or its closing tag in a whole turn); `PYTHONPATH=` is not the tag `PY`. The
# blanks after the tag stay in the call, so a next argument on the closing line stays its own name
_HEREDOC_END = r"^[ \t]*{tag}(?!\w)(?=\s*(?:[,)]|[A-Za-z_]\w*\s*=|{end}))"


def _lift_heredocs(source: str) -> tuple[str, list[str]]:
    """Each heredoc argument replaced by the reader's name for it, `__doc_N`; the texts, verbatim, beside.
    One walk over the call: a string literal is stepped over whole (a triple-quoted `x=<<EOF` is
    text, not an opening), a heredoc's body is taken to its closing line without being read, and
    one opened and never closed runs to the end of the call, its closers supplied downstream. A
    closing line right after the opening is an empty body."""
    docs: list[str] = []
    out: list[str] = []
    i, quote = 0, None
    while i < len(source):
        ch = source[i]
        if quote:
            if ch == "\\":
                out.append(source[i : i + 2])
                i += 2
                continue
            if source.startswith(quote, i):
                out.append(quote)
                i += len(quote)
                quote = None
                continue
            out.append(ch)
            i += 1
            continue
        if ch in "\"'":
            quote = ch * 3 if source.startswith(ch * 3, i) else ch
            out.append(quote)
            i += len(quote)
            continue
        m = _HEREDOC_AT.match(source, i) if ch == "=" else None
        if m is None:
            out.append(ch)
            i += 1
            continue
        end = re.compile(_HEREDOC_END.format(tag=m.group(1), end=r"\Z"), re.MULTILINE).search(
            source, m.end()
        )
        if end is None:
            docs.append(
                source[m.end() :].replace("\r\n", "\n").rstrip()
            )  # the lines, here too (C2)
            i = len(source)
        else:
            body = source[m.end() : end.start()]
            # "the lines verbatim" means the lines, not their transport line endings
            # (ADR-0151/C2); a CRLF body otherwise keeps a stray `\r` on every line.
            body = body.replace("\r\n", "\n")
            docs.append(body[:-1] if body.endswith("\n") else body)
            i = end.end()
        out.append(f"={_DOC}{len(docs) - 1}")
    return "".join(out), docs


def _splice(source: str, spans: Iterable[tuple[int, int, str]]) -> str:
    """`source` with each span (start, end, replacement) replaced. The spans come in order and
    do not overlap, their positions those of the text as given."""
    parts, at = [], 0
    for start, end, text in spans:
        parts += (source[at:start], text)
        at = end
    parts.append(source[at:])
    return "".join(parts)


def _line_offsets(source: str) -> list[int]:
    """Where each line starts, lines as `readline` splits them: at `\\n` only. `str.splitlines` also
    breaks at U+2028, U+2029, a lone `\\r` and the other separators, so a string argument holding one
    would shift every position the tokenizer reports on the lines after it."""
    return [0, *(m.end() for m in re.finditer("\n", source))]


def _mark_pointers(source: str) -> tuple[str, list[str]]:
    """Rewrite each `*name` that stands as a value into the reader's name for it, `__ptr_N`, the Nth
    of the names beside the text. Token level, so a `*` inside a string literal is left alone. A
    `*name` where a key or a set member stands is refused: a pointer stands where a value stands, and
    the resolver walks values."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (
        tokenize.TokenError,
        SyntaxError,
        ValueError,
    ):  # ValueError: 3.12+'s tokenizer, a lone surrogate
        return source, []
    offsets = _line_offsets(source)

    def at(pos: tuple[int, int]) -> int:
        return offsets[pos[0] - 1] + pos[1]

    spans: list[tuple[int, int, str]] = []
    names: list[str] = []
    opened: list[str] = []  # the brackets around the token: `,` inside `{` starts a key or a member
    for i, tok in enumerate(tokens):
        if tok.type == tokenize.OP and tok.string in ("(", "[", "{"):
            opened.append(tok.string)
        elif tok.type == tokenize.OP and tok.string in (")", "]", "}") and opened:
            opened.pop()
        if tok.type == tokenize.OP and tok.string == "*" and i + 1 < len(tokens):
            nxt = tokens[i + 1]
            if nxt.type != tokenize.NAME or at(nxt.start) != at(tok.end):
                continue
            k = i - 1
            while k >= 0 and tokens[k].type in (
                tokenize.NL,
                tokenize.COMMENT,
            ):  # a pointer starting a line
                k -= 1
            prev = tokens[k] if k >= 0 else None
            if prev is not None and not (prev.type == tokenize.OP and prev.string in "=,([{:"):
                continue
            end = i + 1
            while (
                end + 2 < len(tokens)
                and tokens[end + 1].string == "."
                and tokens[end + 2].type == tokenize.NAME
            ):
                end += 2
            name = "".join(t.string for t in tokens[i + 1 : end + 1])
            if prev is not None and (
                prev.string == "{" or (prev.string == "," and opened[-1:] == ["{"])
            ):
                raise LNDLError(
                    f"*{name}: a pointer stands where a value stands, not as a key or a set member"
                )
            spans.append((at(tok.start), at(tokens[end].end), f"{_PTR}{len(names)}"))
            names.append(name)
    return _splice(source, spans), names


def _escape_newlines_in_strings(source: str) -> str:
    """A real line break inside a '...' or "..." literal becomes \\n. Models write code blocks that way;
    Python's grammar does not allow it, and the value they meant is the one with the newline. A
    triple-quoted literal allows them and is copied through untouched."""
    out, i, quote = [], 0, None
    while i < len(source):
        ch = source[i]
        if quote is None:
            if source.startswith(('"""', "'''"), i):
                end = _triple_end(source, i + 3, source[i : i + 3])
                out.append(source[i:end])
                i = end
                continue
            if ch in "'\"":
                quote = ch
            out.append(ch)
        elif ch == "\\" and i + 1 < len(source):
            out.append(source[i : i + 2])
            i += 1
        elif ch == quote:
            quote = None
            out.append(ch)
        elif ch == "\n":
            out.append("\\n")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _triple_end(source: str, i: int, quote: str) -> int:
    """The index just past the closing triple quote, or the end of the text when there is none."""
    while i < len(source):
        if source[i] == "\\":
            i += 2
            continue
        if source.startswith(quote, i):
            return i + 3
        i += 1
    return len(source)


def _close_dangling(source: str) -> str | None:
    """A string or bracket left open at the end: `edit(path="a", old="x", new="y` written with the
    closing tag standing in for `")`. The closers, in order; None when nothing is open."""
    quote: str | None = None
    stack: list[str] = []
    i = 0
    while i < len(source):
        ch = source[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if source.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
        elif source.startswith(('"""', "'''"), i):
            quote = source[i : i + 3]
            i += 3
            continue
        elif ch in "'\"":
            quote = ch
        elif ch in "([{":
            stack.append(ch)
        elif ch in ")]}" and stack:
            stack.pop()
        i += 1
    if quote is None and not stack:
        return None
    closers = {"(": ")", "[": "]", "{": "}"}
    return source + (quote or "") + "".join(closers[c] for c in reversed(stack))


def _insert_commas(source: str) -> str | None:
    """`run(cmd="ls" timeout=1)`: the comma between two arguments left out. None when none is missing
    or the text does not tokenize. Only inside brackets: `a = f(x=1)` then `b = ...` is two statements."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (
        tokenize.TokenError,
        SyntaxError,
        ValueError,
    ):  # ValueError: 3.12+'s tokenizer, a lone surrogate
        return None
    offsets = _line_offsets(source)
    spots = []
    skip = (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT)
    depth = 0
    # the last token that is none of `skip`: an argument may end on an earlier line
    prev = tokens[0]
    for tok, nxt in pairwise(tokens):
        value_end = (
            prev.type in (tokenize.STRING, tokenize.NUMBER)
            or (prev.type == tokenize.OP and prev.string in ")]}")
            # a name ends a value too, `*a`, `true` or `None`, but `lambda`, `else` or `in` does not
            or (
                prev.type == tokenize.NAME
                and (prev.string in ("True", "False", "None") or not iskeyword(prev.string))
            )
        )
        keyword = tok.type == tokenize.NAME and nxt.type == tokenize.OP and nxt.string == "="
        if depth and keyword and value_end:
            spots.append(offsets[tok.start[0] - 1] + tok.start[1])
        if tok.type == tokenize.OP and tok.string in ("(", "[", "{"):
            depth += 1
        elif tok.type == tokenize.OP and tok.string in (")", "]", "}"):
            depth -= 1
        if tok.type not in skip:
            prev = tok
    if not spots:
        return None
    return _splice(source, ((at, at, ", ") for at in spots))


_CLOSERS = "the call's closers were missing at its end and were supplied"
_COMMA = "a comma between arguments was missing and was supplied"
# a repair's name -> what the model is told of it; a line break escaped inside a string changes nothing
# the model would rewrite, so it is counted and not told (ADR-0151/C3)
_TOLD = {"closers": _CLOSERS, "comma": _COMMA}


def _readings(source: str) -> Iterator[tuple[str, tuple[str, ...]]]:
    """The text as written, then each repair a model's slip calls for, with the repairs it applied.
    Each is made when the one before it did not read: a call that reads as written costs no repair."""
    out: list[tuple[str, tuple[str, ...]]] = [(source, ())]
    yield out[0]
    if "\n" in source:
        out.append((_escape_newlines_in_strings(source), ("newline",)))
        yield out[-1]
    closed = _close_dangling(source)
    if closed is not None:
        out.append((closed, ("closers",)))
        yield out[-1]
        if "\n" in closed:
            out.append((_escape_newlines_in_strings(closed), ("closers", "newline")))
            yield out[-1]
    for text, names in out:
        with_commas = _insert_commas(text)
        if with_commas is not None:
            yield with_commas, (*names, "comma")


# an argument's name and its `=`: in quotes, or bare, where a keyword and `page-url` are names too
_ARG_NAME = re.compile(r"""\s*("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|[^\W\d][\w-]*)\s*=(?!=)""")


def _lift_names(source: str) -> tuple[str, list[str]]:
    """Each argument name Python's grammar takes none of, `class=` or `"page-url"=`, replaced by the
    reader's name for it, `__arg_N`; the names beside. A name written `__arg_N` is replaced too, so it
    is never taken for the reader's."""
    names: list[str] = []
    spans: list[tuple[int, int, str]] = []
    opened: list[str] = []
    for i, ch in _outside(source):
        if ch in "([{":
            opened.append(ch)
        elif ch in ")]}" and opened:
            opened.pop()
        if ch not in "(," or opened[-1:] != ["("]:
            continue
        m = _ARG_NAME.match(source, i + 1)
        if m is None:
            continue
        if m[1].isidentifier() and not iskeyword(m[1]) and not m[1].startswith(_ARG):
            continue
        spans.append((m.start(1), m.end(1), f"{_ARG}{len(names)}"))
        names.append(ast.literal_eval(m[1]) if m[1][0] in "\"'" else m[1])
    return _splice(source, spans), names


def _python(text: str, mode: str) -> Any:
    """`text` as Python's parser reads it, and when it does not, with the argument names its grammar
    does not take read too: a tool's schema names its arguments as it likes."""
    with warnings.catch_warnings():
        # a `\s` in a regex argument is the model's: SyntaxWarning from 3.12, DeprecationWarning before
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        names: list[str] = []
        try:
            tree = ast.parse(text, mode=mode)
        except SyntaxError:
            lifted, names = _lift_names(text)
            if not names:
                raise
            tree = ast.parse(lifted, mode=mode)
    given = {f"{_ARG}{i}": name for i, name in enumerate(names)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        seen = set()
        for kw in node.keywords:
            if kw.arg is None:
                continue
            kw.arg = given.get(kw.arg, kw.arg)
            if kw.arg in seen:  # Python's compiler refuses it, and its parser alone does not
                raise SyntaxError(
                    f"keyword argument repeated: {kw.arg}", (None, node.lineno, None, None)
                )
            seen.add(kw.arg)
    return tree


def _parse_expr(text: str) -> ast.expr:
    return _python(text, "eval").body


def parse_call(body: str) -> tuple[str, dict[str, Any]]:
    """`name(k=literal, x=*alias, y=<<TAG ... TAG)` -> (name, args). Arguments are Python literals,
    pointers, or heredocs (the text between the `<<TAG` line and the `TAG` line, verbatim)."""
    name, args, _ = parse_call_noting(body)
    return name, args


def parse_call_noting(body: str) -> tuple[str, dict[str, Any], tuple[str, ...]]:
    """`parse_call`, plus the repairs that read it, by name (`closers`, `newline`, `comma`); empty when
    it read as written."""
    # stripped at the start only: a string left open at the closing tag keeps the space it ends
    # with (`sep=", `); a heredoc left open is the one body that loses its trailing whitespace
    source, docs = _lift_heredocs(body.lstrip())
    node = first = None
    repairs: tuple[str, ...] = ()
    for text, names in _readings(source):
        try:
            marked, pointers = _mark_pointers(text)
            node = _parse_expr(marked)
        except (SyntaxError, ValueError) as e:  # ValueError: a lone surrogate or a NUL byte
            first = first or e
            continue
        except (RecursionError, MemoryError):  # the parser's own limits, the same for every reading
            raise LNDLError(f"cannot read the call {body.strip()[:160]!r}: {_DEEP}") from None
        repairs = names
        break
    if node is None:
        assert first is not None
        hint = ""
        msg = getattr(first, "msg", str(first))
        if "\n" in source or "unterminated" in msg or "EOL" in msg or "never closed" in msg:
            hint = (
                ". A multi-line value, or one with quotes in it, is written as a heredoc argument: "
                "cmd=<<EOF, then the lines verbatim, then EOF alone on a line, nothing escaped"
            )
        raise LNDLError(f"cannot read the call {body.strip()[:160]!r}: {msg}{hint}") from first
    try:
        return (*_call_of(node, body, docs, pointers), repairs)
    except (
        LNDLError
    ) as e:  # read by a repair and refused after: the repair was applied, and is counted
        e.repairs = repairs
        raise
    except (RecursionError, MemoryError):  # a literal nested past what the reading walks
        raise LNDLError(f"cannot read the call {body.strip()[:160]!r}: {_DEEP}") from None


def _call_of(
    node: ast.expr, body: str, docs: list[str], pointers: list[str]
) -> tuple[str, dict[str, Any]]:
    if not isinstance(node, ast.Call):
        raise LNDLError(f"{body.strip()!r} is not a call: write name(field=value, ...)")
    name = _dotted(node.func)
    if name is None or name.startswith(
        (_PTR, _DOC)
    ):  # `*f(x=1)`: a pointer is a value, not a callee
        raise LNDLError(f"{body.strip()!r}: the callee must be a name")
    if node.args:
        raise LNDLError(f"{name}(...): arguments are keyword only, write field=value")
    values = _WORDS | _marks([kw.value for kw in node.keywords], pointers, docs)
    args: dict[str, Any] = {}
    for kw in node.keywords:
        if kw.arg is None:
            raise LNDLError(f"{name}(...): ** unpacking is not allowed")
        try:
            args[kw.arg] = ast.literal_eval(_Literal(values).visit(kw.value))
        except (
            ValueError,
            TypeError,
            SyntaxError,
        ):  # `{[]: 1}` raises TypeError; the model retries
            raise LNDLError(
                f"{name}(...): {kw.arg}= must be a literal (string, number, list, dict) or a *pointer"
            ) from None
    return name, args


def _dotted(node: ast.AST) -> str | None:
    """`a.b.c` as the name it spells; None for anything else. A loop, so a long chain costs no depth."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


def _outside(text: str, start: int = 0):
    """Every (index, character) of `text` from `start` on that is not inside a string literal, quotes included: what a
    scanner may read as syntax. A string's commas, braces and colons are its own; a triple-quoted
    string is one literal, the quotes inside it included."""
    quote, i = None, start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif text.startswith(quote, i):
                i += len(quote) - 1
                quote = None
        elif ch in "\"'":
            quote = ch * 3 if text.startswith(ch * 3, i) else ch
            i += len(quote) - 1
        else:
            yield i, ch
        i += 1


def _split_top(text: str, sep: str = ",") -> list[str]:
    parts, depth, start = [], 0, 0
    for i, ch in _outside(text):
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    if text[start:].strip():
        parts.append(text[start:])
    return parts


_BARE_KEY = re.compile(r"([{,]\s*)([A-Za-z_]\w*)(\s*:)")


def _quote_bare_keys(value: str) -> str:
    """`{summary: "x"}` is how models write a dict; Python wants the key quoted. Only outside string
    literals: `"first, foo: bar"` is a value and stays as written."""
    out, start, prev = [], 0, -1
    for i, _ch in _outside(value):
        if i != prev + 1:  # a string literal sits between prev and i: keep it verbatim
            out.append(_BARE_KEY.sub(r'\1"\2"\3', value[start : prev + 1]))
            out.append(value[prev + 1 : i])
            start = i
        prev = i
    out.append(_BARE_KEY.sub(r'\1"\2"\3', value[start : prev + 1]))
    out.append(value[prev + 1 :])
    return "".join(out)


def stray_tags(text: str, names: set[str]) -> list[str]:
    """`<edit>...</edit>` written where `<lact a1>edit(...)</lact>` was meant: tag names that are commands."""
    found = []
    for m in re.finditer(r"<([A-Za-z_][\w.]*)\s*>", text):
        if m.group(1) in names and m.group(1) not in ("lvar", "lact"):
            found.append(m.group(1))
    return sorted(set(found))


def parse_out(body: str) -> Out:
    fields: dict[str, Any] = {}
    for part in _split_top(body):
        if ":" not in part:
            raise LNDLError(f"OUT{{...}}: {part.strip()!r} needs the form key: value")
        key, value = part.split(":", 1)
        key, value = key.strip(), value.strip()
        if not _IDENT.match(key):
            raise LNDLError(f"OUT{{...}}: {key!r} is not a spec name")
        if value.startswith("[") and value.endswith("]"):
            items = [a.strip() for a in _split_top(value[1:-1]) if a.strip()]
            if items and all(_IDENT.match(a) and a not in ("True", "False", "None") for a in items):
                fields[key] = Aliases(items)
                continue
        elif _IDENT.match(value) and value not in ("True", "False", "None"):
            fields[key] = Aliases([value])
            continue
        try:  # a literal, in which `*alias` stands for the value it names, as in a call's arguments
            marked, pointers = _mark_pointers(value)
            node = _parse_expr(_quote_bare_keys(marked))
            named = _WORDS | _marks([node], pointers)
            fields[key] = ast.literal_eval(_Literal(named).visit(node))
        except LNDLError:
            raise  # a pointer where a key or a set member stands: the message names the position
        except (RecursionError, MemoryError):
            raise LNDLError(f"OUT{{{key}: ...}}: {_DEEP}") from None
        except (ValueError, TypeError, SyntaxError):
            raise LNDLError(
                f"OUT{{{key}: ...}}: {value!r} is neither aliases like [a, b] nor a literal like 3, "
                f'["x", "y"] or {{field: *alias}}'
            ) from None
    return Out(fields=fields)


# an opener, also one cut before its `>` by the next construct or the end of the text
_OPEN = re.compile(rf"<(lvar|lact)(?:\s{_HEAD}*+)?(?:>|(?={_NEXT}|\Z))|\bOUT\s*\{{")
_FIRST = re.compile(
    r"<(lvar|lact)\s+([^\s<>]+)"
)  # its first word, which names the field if it is for one
# where one may begin in a text that is still coming: an opener, or an end that more may make one
_BEGINS = re.compile(
    r"<(?:\Z|l(?:\Z|v(?:\Z|a(?:\Z|r(?:\Z|\s)))|a(?:\Z|c(?:\Z|t(?:\Z|\s)))))"
    r"|\bO(?:\Z|U(?:\Z|T\s*(?:\Z|\{)))"
)


_CODE_SPAN = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_STOPS = re.compile(r"[\"'=`<]")  # what `_closer` reads; a heredoc argument starts at its `=`
# a string as `_outside` reads one, to the end of the text when nothing closes it
_STRING = "|".join(
    rf"{q * 3}(?:[^{q}\\]++|\\.|{q}(?!{q * 2}))*+(?:{q * 3}|\\?\Z)|{q}(?:[^{q}\\]++|\\.)*+(?:{q}|\\?\Z)"
    for q in "\"'"
)
# the next brace that is in no string
_BRACE = re.compile(rf"(?:[^\"'{{}}]++|{_STRING})*+([{{}}])", re.DOTALL)


def _closer(
    text: str,
    pos: int,
    kind: str,
    missing: dict[tuple[str, str], int],
    call: bool = False,
    skip: Iterable[tuple[int, int]] = (),
) -> tuple[re.Match | None, list[tuple[int, int]]]:
    """The closer of the `kind` opener just before `pos`, and the heredoc arguments met on the way,
    opening line to closing line, from one walk left to right. Same-kind tags nest, so a value
    holding a complete tag keeps it whole; when the tags do not balance (a bare opener quoted inside
    the value) the first closer ends it, as it always did; the other kind is text. Markdown code
    keeps the tags in it quoted (`<lvar q>` or `</lvar>` in backticks inside a value), except code
    that runs from one construct into the next, a closer then an opener of the kind: its backticks
    are two constructs' text, and its closer ends this one.

    A `call` is walked as one: a string literal is stepped over whole, so a tag in it is text, and a
    heredoc argument's body is verbatim, so a tag, a quote or a fence in it (a span copied out of a
    file that shows one) is text: the first legal closing line ends it, whatever comes before, and
    one with no closing line at all runs to the call's first closing tag, which ends the call. When a
    string runs to the end of the text, one was left open at a closing tag, which stands in for the
    call's closers: the call ends at the first closing tag outside its heredocs, strings or not
    (ADR-0151/C1, C2, C3). The `skip` spans are stepped over unread, and `missing` says
    for a heredoc's tag and `kind` from where on an earlier walk of this text found no closing line. None when there is no closer."""
    skip = dict(skip)
    depth, first, docs, i = 1, None, [], pos
    strings: list[tuple[int, int]] = []  # the string literals read so far
    held: list[
        tuple[int, int]
    ] = []  # those before a heredoc: finding it outside them vouches for them
    while (stop := _STOPS.search(text, i)) is not None:
        i = stop.start()
        ch = text[i]
        if i in skip:
            i = skip[i]
        elif call and ch in "\"'":
            quote = ch * 3 if text.startswith(ch * 3, i) else ch
            j = i + len(quote)
            while j < len(text) and not text.startswith(quote, j):
                j += 2 if text[j] == "\\" else 1
            if j >= len(text):  # never closed: it runs to the end, so nothing after it is read
                break
            strings.append((i, j + len(quote)))
            i = j + len(quote)
        elif call and ch == "=" and (m := _HEREDOC_AT.match(text, i)):
            held += strings
            strings = []
            end = re.compile(
                _HEREDOC_END.format(tag=m.group(1), end=rf"</{kind}\s*>"), re.MULTILINE
            )
            doc = (m.group(1), kind)
            known = m.end() >= missing.get(doc, len(text) + 1)
            closing = None if known else end.search(text, m.end())
            if closing is None:
                missing[doc] = min(m.end(), missing.get(doc, m.end()))
                t = next(
                    (
                        t
                        for t in _ANY_TAG.finditer(text, m.end())
                        if t.group(1) and t.group(2) == kind
                    ),
                    None,
                )
                if t is not None:
                    docs.append((m.start(), t.start()))
                return t or first, docs
            docs.append((m.start(), closing.end()))
            i = closing.end()
        elif (ch == "`" and (code := _CODE_SPAN.match(text, i))) and "<" not in "".join(
            "/" if t.group(1) else "<"
            for t in _ANY_TAG.finditer(code.group())
            if t.group(2) == kind
        ).partition("/")[2]:
            i = code.end()
        elif ch == "<" and (t := _ANY_TAG.match(text, i)):
            if t.group(2) != kind:  # the other kind is text, the whole tag
                pass
            elif t.group(1):
                first = first or t
                depth -= 1
                if depth == 0:
                    return t, docs
            else:
                depth += 1
            i = t.end()
        else:
            i += 1
    if call and first is None:  # every closing tag is in a string: one was left open at the first
        first = _closer(text, pos, kind, missing, skip=docs + held)[0]
    return first, docs


def _constructs(text: str):
    """Every tag and every `OUT{...}` in the text, in order, from one walk: whichever opens first owns
    its span, so a tag's body is never read for OUT{} and an OUT literal's strings are never read
    for tags (`OUT{answer: "<lact a>x()</lact>"}` is a string, and so is `"OUT{x: 1}"` inside one).
    An OUT{} is taken with its braces balanced, so a dict literal inside is not the end of it. An
    opener that is not a tag (a bad alias, no closer) is yielded as a "problem" with its text, and
    the scan goes on right after it, so tag-shaped prose costs a notice, never the turn. Markdown
    code opens only in the prose between constructs, and an opener inside it is quoted text that
    costs nothing; backticks inside a construct are that construct's (`_closer`), so they never pair
    with backticks in another. A heredoc is read only in a call's arguments, as the call is read."""
    i, m = 0, None
    last = {kind: text.rfind(f"</{kind}") for kind in ("lvar", "lact")}
    # what a walk to the end of the text did not find, so that no later one looks for it again
    unclosed: set[int] = set()  # the braces left open
    missing: dict[tuple[str, str], int] = {}  # a heredoc's closing line, from there on
    while True:
        if m is None or m.start() < i:
            m = _OPEN.search(text, i)
        if m is None:
            return
        tick = text.find("`", i, m.start())
        if tick != -1:  # quoted: `<lvar x>` or `OUT{}` in a sentence about them
            code = _CODE_SPAN.match(text, tick)
            i = code.end() if code else tick + 1
            continue
        if m.group(1):
            opener = _OPEN_TAG.match(text, m.start())
            if opener is None and not m.group().endswith(">"):
                yield (
                    "problem",
                    f"{m.group().strip().partition(chr(10))[0]} has no `>`, so it was read as prose",
                    (m.start(), m.end()),
                )
                i = m.end()
                continue
            if opener is None:  # `<lact>`: with no closing tag after it, a word about the tag
                kind, i = m.group(1), m.end()
                if last[kind] >= i:
                    yield (
                        "problem",
                        f"<{kind}> has no alias, so it was read as prose: write <{kind} a1>",
                        (m.start(), i),
                    )
                continue
            kind, header = opener.group(1), opener.group(2).strip()
            try:
                _header(header, kind)
            except LNDLError as e:  # tag-shaped prose (`<lact …>` in a sentence): not a tag
                yield "problem", f"{e}; it was read as prose", (m.start(), m.end())
                i = m.end()
                continue
            closer, docs = None, []
            if last[kind] >= opener.end():
                closer, docs = _closer(text, opener.end(), kind, missing, call=kind == "lact")
            if kind == "lact" and closer is not None:
                body = text[opener.end() : closer.start()]
                readable = bool(_CALLISH.match(body.strip()))
                if readable:
                    try:
                        parse_call_noting(body)
                    except LNDLError as e:
                        readable = not isinstance(e.__cause__, SyntaxError)
                if not readable:
                    # strings are opaque to the closing tag only to keep one inside a call's string:
                    # a body that is not a call, or a call that then cannot be read (a quote left open
                    # at a closing tag, paired with a later one), is bounded again as before, its
                    # heredocs still verbatim (ADR-0151/C3)
                    closer = _closer(text, opener.end(), kind, missing, skip=docs)[0] or closer
            if closer is None:  # an opener without any closer: prose
                yield (
                    "problem",
                    f"<{kind} {header}> has no closing tag, so it was read as prose",
                    (m.start(), m.end()),
                )
                i = m.end()
                continue
            yield (
                "tag",
                (kind, header, text[opener.end() : closer.start()]),
                (m.start(), closer.end()),
            )
            i = closer.end()
            continue
        braces, end = [m.end() - 1], m.end()
        if braces[0] not in unclosed:
            while braces and (brace := _BRACE.match(text, end)):
                end = brace.end()
                if brace.group(1) == "{":
                    braces.append(end - 1)
                else:
                    braces.pop()
        if braces:  # never closed: prose
            unclosed.update(braces)
            i = m.end()
            continue
        yield "out", text[m.end() : end - 1], (m.start(), end)
        i = end


def spans(text: str) -> list[tuple[int, int]]:
    """Where the constructs stand in `text`, in order: what a reader cuts out to show the
    prose between them, by the same scan the parser uses, so what it shows as prose is what ran as
    prose."""
    return [span for what, _, span in _constructs(text) if what != "problem"]


def plain(text: str) -> str:
    """The reply without its LNDL: what the model said beside its commands, its lines kept. The
    constructs are cut where `spans` finds them, so the prose is the prose the parser left."""
    prose = _splice(text, ((start, end, " ") for start, end in spans(text)))
    lines = (" ".join(ln.split()) for ln in prose.splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def prose(text: str) -> str:
    """The reply without its LNDL, otherwise as it was written: code in it keeps its indentation. A reply
    with no construct is returned whole."""
    cuts = spans(text)
    return _splice(text, ((start, end, "") for start, end in cuts)).strip() if cuts else text


def parse(text: str) -> Program:
    """Every construct in the text, in order. Raises `LNDLError` on the first one that cannot be read;
    the error carries the repairs the readings before it applied, so they are counted (ADR-0155/D2)."""
    repairs: list[str] = []
    try:
        return _parse_constructs(text, repairs)
    except LNDLError as e:  # the readings before it, and the one that read the refused call
        e.repairs = (*repairs, *getattr(e, "repairs", ()))
        raise


def _parse_constructs(text: str, repairs: list[str]) -> Program:
    lvars: list[Lvar] = []
    lacts: list[Lact] = []
    problems: list[str] = []
    declared: list[tuple[str, str]] = []
    seen: set[str] = set()

    outs: list[str] = []
    for what, m, (start, _) in _constructs(text):
        if what == "problem":
            problems.append(m)
            if opener := _FIRST.match(
                text, start
            ):  # a tag that was left out, whatever is wrong with it
                with contextlib.suppress(LNDLError):
                    _, spec, fld = _header(opener.group(2), opener.group(1))
                    declared += [(spec, fld)] if fld else []
            continue
        if what == "out":
            if m.strip():
                outs.append(m)
            continue
        tag, header, body = m
        alias, spec, fld = _header(header, tag)
        declared += [(spec, fld)] if fld else []
        if alias in seen:  # the first one stands; the rest of the turn is not lost over it
            problems.append(
                f"alias {alias!r} is used twice in one turn; the second <{tag}> was dropped"
            )
            continue
        seen.add(alias)
        if tag == "lvar":
            lvars.append(Lvar(alias=alias, value=body.strip(), spec=spec, field=fld))
        elif not _CALLISH.match(body.strip()):
            # a shell line, a script, a paragraph of prose, written in <lact>: it is a value, not a request,
            # kept under the alias rather than lost to a wasted turn, so a later turn can point at the
            # alias it used (ADR-0151/C3)
            lvars.append(Lvar(alias=alias, value=body.strip(), spec=spec, field=fld))
            problems.append(
                f"<lact {alias}> held a value, not a call, so it was kept as <lvar {alias}>; to act on "
                f"it, point at it from a command: name(field=*{alias})"
            )
        else:
            name, args, repaired = parse_call_noting(body)
            repairs += repaired
            told = "; ".join(_TOLD[r] for r in repaired if r in _TOLD)
            if told:
                problems.append(
                    f"<lact {alias}>: {told}; if that is not the call you meant, write it again"
                )
            lacts.append(Lact(alias=alias, name=name, args=args, spec=spec, field=fld))

    if (
        len(outs) > 1
    ):  # a second finish refuses the message whole, as the loop's own frame does (ADR-0149/C1)
        raise LNDLError(
            f"one OUT{{...}} per turn and this turn carries {len(outs)}, so nothing in it was executed: "
            "write it again with one OUT{...}"
        )
    out = None
    if outs:
        # an unreadable finish does not lose the turn's commands: they run, and the model is told
        # why it has not finished, with its results in view for the next attempt
        try:
            out = parse_out(outs[0])
        except LNDLError as e:
            problems.append(f"OUT{{...}} could not be read, so this turn ran without it: {e}")
    return Program(
        lvars=lvars, lacts=lacts, out=out, problems=problems, repairs=repairs, declared=declared
    )


def guidance(
    outputs: tuple[str, ...] = (), commands: Iterable[str] | None = None, *, answer: bool = False
) -> str:
    """The LNDL section of the system prompt; `outputs` names what OUT{} may fill, for the example.
    `commands` is the profile's subset: the context commands are described only when it has them (a
    profile is told nothing about a command it cannot run, ADR-0148/C5); None means all. With `answer`
    the run ends with a turn of plain text, so OUT{} is not described."""
    o = outputs[0] if outputs else "name"
    has = (lambda name: True) if commands is None else set(commands).__contains__
    curating = (
        ' Hide in one batch when a phase ends (context.hide(refs=["_r41", "_r42"])), replace a finished '
        "span with a few lines (context.summarize), and bring an entry back when you need it again "
        "(context.show)."
        if has("context.hide") and has("context.summarize") and has("context.show")
        else ""
    )
    return (
        # The opening claims nothing false: the parser reads a tag wherever it stands.
        f"You act by writing LNDL in your reply. {'Two' if answer else 'Three'} constructs, where `a1` stands for "
        "an alias you pick (a bare word, written right after the tag name):\n"
        "  <lvar a1>value</lvar>                       name a value so you can point at it later\n"
        "  <lact a1>name(field=value, ...)</lact>      ask for something to happen; `name` is one of the "
        "commands listed below; arguments are literals or pointers like *a1\n"
        + (
            ""
            if answer
            else f"  OUT{{{o}: [a1, ...]}}"
            + " " * max(1, 28 - len(o))
            + "finish: the aliases fill the "
            f"named output (this run's outputs: {', '.join(outputs) if outputs else 'listed below'}); a "
            f"single-field output also takes a literal, OUT{{{o}: 3}}, and any output takes a dict "
            f"literal of its fields, OUT{{{o}: {{field: value, ...}}}}\n"
        )
        # the concrete example names commands only when the profile has them (ADR-0148/C5: a command
        # outside the subset is never presented); otherwise the shape is shown with placeholder names
        + (
            'Example: <lact f1>read_file(path="src/x.py")</lact> then, next turn, '
            '<lact g1>grep(pattern="def ", text=*f1)</lact>. '
            if has("read_file") and has("grep")
            else 'Example: <lact f1>first(field="value")</lact> then, next turn, '
            "<lact g1>second(text=*f1)</lact>, `first` and `second` standing for commands listed below. "
        )
        + "A multi-line value, or one with quotes in it "
        "(a script, a code block, a shell line), is written as a heredoc argument, nothing escaped:\n"
        f"  <lact r1>{'run(cmd' if has('run') else 'name(field'}=<<EOF\n"
        "  ...the lines, verbatim...\n  EOF)</lact>\n"
        "or goes in its own <lvar s1>...</lvar> and is passed as a pointer, "
        f"{'run(cmd' if has('run') else 'name(field'}=*s1).\n"
        "A pointer *alias refers to anything you named, to any entry by its record name (_r41, _m12; "
        "names starting with _ are the record's). Values are never repeated for you; point at them.\n"
        "Your view is the record: everything stays in it where it landed, addressable by name, until "
        "you hide it or the view outgrows its budget, when the runtime folds the oldest results to "
        f"placeholders once.{curating}\n"
        + (
            "A turn with a <lact> runs every one in it and continues; their results arrive in the next "
            "system notification under their aliases. A turn with text and no <lact> is your answer: it "
            "ends the run.\n"
            if answer
            else "A turn without OUT{} runs every <lact> and continues; their results arrive in the next "
            "system notification under their aliases. A turn with OUT{} runs every <lact> too, but OUT{} "
            "waits only for what it names or points at: once it is accepted the run ends and any <lact> not "
            "finished is cancelled.\n"
        )
        + "A command's alias is unique for the whole run; a value declared again under its alias rebinds it. "
        "Tags are siblings; a complete tag quoted inside a value stays text."
    )


def form_guidance(output: str, *, commands: bool) -> str:
    """What a model is told of the language when all that is wanted of it is one output, `output`, and perhaps a few
    calls before it (ADR-0163 D5)."""
    calls = (
        "You may call the commands listed below before you answer. A call is written so, where `a1` is an alias you "
        "pick, another one for each call:\n"
        "  <lact a1>name(argument=value, ...)</lact>\n"
        "A value is a literal, the result of an earlier call by its alias, *a1, or a text of several lines, which is "
        "written as it is:\n"
        "  <lact a2>name(argument=<<EOF\n"
        "  the lines\n"
        "  EOF)</lact>\n"
        "The results are in the next message, under the aliases, and you go on from there. Calls that do not need each "
        "other's results go in one turn. When your answer needs a result, end your turn after the call and answer in a "
        "later one: an answer is final, and one in the turn of a call is taken before you have seen the result.\n\n"
    )
    return (
        f"{calls if commands else ''}"
        "A program takes your answer from your reply. Write it as a literal of its fields, with text in quotes:\n"
        f"  OUT{{{output}: {{field: value, ...}}}}\n"
        "Or write each field before it, as it is and without quotes, which is easier for a long text:\n"
        f"  <lvar {output}.field b1>value</lvar>\n"
        f"  OUT{{{output}: [b1, ...]}}\n"
        "What you write outside of these is not part of the answer."
    )


# --- the program form (ADR-0155) ---------------------------------------------------------

LIMIT = 100_000  # characters and items, counted through nesting: the most one built value may hold

# the items a task's comprehensions examined since they last let other tasks run, kept or rejected:
# one count per task, so neither nesting nor a node's next expression starts it over
_WORK: ContextVar[int] = ContextVar("_WORK", default=0)


@dataclass(frozen=True)
class Repair:
    """One entry of the catalogue (ADR-0155/D2): a rewrite of the block, None when it does not apply."""

    name: str
    rewrite: Callable[[str], str | None]


REPAIRS: tuple[
    Repair, ...
] = (  # the readings of ADR-0151/C3, in the order a combination applies them
    Repair("closers", _close_dangling),
    Repair("newline", _escape_newlines_in_strings),
    Repair("comma", _insert_commas),
)


class EvalError(LNDLError):
    """An expression that cannot be computed: the node it belongs to settles `invalid`."""


class UnknownCommand(LNDLError):  # noqa: N818 -- the name the runtime's exports give it
    """A command outside the profile's subset; `names` carries it for the run's count."""

    def __init__(self, message: str, names: tuple[str, ...]):
        super().__init__(message)
        self.names = names


@dataclass(frozen=True)
class Command:
    """`x = name(...)` or a bare `name(...)`; `alias` None: the runtime names it."""

    line: int
    name: str
    args: tuple[tuple[str, ast.expr], ...]
    alias: str | None = None


@dataclass(frozen=True)
class Value:
    """`x = expression`: computed when first read."""

    line: int
    alias: str
    expr: ast.expr


@dataclass(frozen=True)
class Branch:
    """`if`/`elif`/`else`: its control result gates every later node of its block."""

    line: int
    test: ast.expr
    body: tuple[Node, ...]
    orelse: tuple[Node, ...]


@dataclass(frozen=True)
class Output:
    """`OUT{...}` or `return {...}`: the candidate for the run's output; `named`, the pointers in it."""

    line: int
    fields: tuple[tuple[str, ast.expr], ...]
    named: frozenset[str]


Node = Command | Value | Branch | Output


@dataclass(frozen=True)
class Script:
    body: tuple[Node, ...] = ()
    problems: tuple[str, ...] = ()  # each repair the reading applied, as the model is told it
    repairs: tuple[str, ...] = ()  # the same repairs by catalogue name, for the run's count


# a block opens at a fence wherever it stands (after a list bullet or a sentence too) and closes at
# the first fence that starts a line, blanks before it allowed, so a ``` inside a string argument is
# the string's text; with no such line, the first fence after the opener closes it
_OPEN_FENCE = re.compile(r"```[^\n`]*\n")
_CLOSE_FENCE = re.compile(r"^[ \t]*```", re.MULTILINE)
_ANY_FENCE = re.compile(r"```")
_DO = "__do_"
_TOO_DEEP = "the program is nested too deeply to read; the program was not run"
_OUT = "__out__"
_NAME = re.compile(r"[A-Za-z]\w*")
_RESERVED = ("DO", "OUT", "false", "null", "true")
_PREFIX_OPS = {"=", "(", "[", "{", ",", ":", "+", "-", "*", "/", "==", "!=", "<", "<=", ">", ">="}
_PREFIX_WORDS = {"and", "or", "not", "if", "elif", "else", "in", "return"}
_ARITH = {
    ast.Add: ("+", operator.add),
    ast.Sub: ("-", operator.sub),
    ast.Mult: ("*", operator.mul),
    ast.Div: ("/", operator.truediv),
}
_CMP = {
    ast.Eq: ("==", operator.eq),
    ast.NotEq: ("!=", operator.ne),
    ast.Lt: ("<", operator.lt),
    ast.LtE: ("<=", operator.le),
    ast.Gt: (">", operator.gt),
    ast.GtE: (">=", operator.ge),
}


def read(text: str) -> Script:
    """The turn's program: its one fenced block read and lowered to nodes, the catalogue tried in order
    when it does not read as written. LNDLError, naming the line, when no reading reads."""
    blocks, i = [], 0
    while (opener := _OPEN_FENCE.search(text, i)) is not None:
        closer = _CLOSE_FENCE.search(text, opener.end()) or _ANY_FENCE.search(text, opener.end())
        if closer is None:
            break
        blocks.append(text[opener.end() : closer.start()])
        i = closer.end()
    if len(blocks) > 1:
        raise LNDLError(f"{len(blocks)} fenced blocks: a turn is one program in one block")
    if not blocks:
        return Script()
    source = blocks[0].rstrip("\n")  # a closer supplied at the end lands on the last line
    try:
        return Script(_parse(source))
    except LNDLError as e:
        first = e
    for applied in (
        c for k in range(1, len(REPAIRS) + 1) for c in combinations(REPAIRS, k)
    ):  # fewest first
        fixed = source
        for r in applied:
            fixed = r.rewrite(fixed) or fixed
        if fixed == source:
            continue
        try:
            body = _parse(fixed)
        except LNDLError:
            continue
        old, new = source.split("\n"), fixed.split("\n")
        n = next(i for i, (a, b) in enumerate(zip(old, new, strict=False)) if a != b)
        told = f"line {n + 1}: read as {new[n]!r}; if that is not what you meant, write it again"
        return Script(body, (told,), tuple(r.name for r in applied))
    raise first


def _parse(source: str) -> tuple[Node, ...]:
    try:
        tree = _python(_mark(source), "exec")
    except SyntaxError as e:
        raise LNDLError(f"line {e.lineno}: {e.msg}; the program was not run") from None
    except ValueError as e:  # a NUL byte
        raise LNDLError(f"{e}; the program was not run") from None
    except (RecursionError, MemoryError):  # the parser's own limits on nested text
        raise LNDLError(_TOO_DEEP) from None
    try:
        return _block(tree.body)
    except RecursionError:  # the checker walks the tree by recursion
        raise LNDLError(_TOO_DEEP) from None


def _mark(source: str) -> str:
    """`*name` where a value starts, `DO name(` and `OUT{` rewritten into names Python's parser reads;
    token level, so a `*` in a string or between two operands is left alone. A block that does not
    tokenize is handed on as written, for the parser to name its line."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError, ValueError):
        return source
    offsets = _line_offsets(source)

    def at(pos: tuple[int, int]) -> int:
        return offsets[pos[0] - 1] + pos[1]

    spans: list[tuple[int, int, str]] = []
    prev = None
    for tok, nxt in zip(tokens, tokens[1:], strict=False):
        if tok.type == tokenize.NAME and tok.string.startswith("__"):
            raise LNDLError(
                f"line {tok.start[0]}: {tok.string}: names starting with __ are the runtime's"
            )
        if tok.type == tokenize.NAME and tok.string == "DO" and nxt.type == tokenize.NAME:
            spans.append((at(tok.start), at(nxt.start), _DO))
        elif tok.type == tokenize.NAME and tok.string == "OUT" and nxt.string == "{":
            spans.append((at(tok.start), at(tok.end), _OUT + " ="))
        elif (
            tok.string == "*"
            and nxt.type == tokenize.NAME
            and at(nxt.start) == at(tok.end)
            and _prefix(prev)
        ):
            spans.append((at(tok.start), at(tok.end), _PTR))
        if tok.type not in (tokenize.NL, tokenize.COMMENT):
            prev = tok
    return _splice(source, spans)


def _prefix(prev: tokenize.TokenInfo | None) -> bool:
    """Whether a `*` after `prev` stands where a value starts, so it is a pointer and not a product."""
    if prev is None or prev.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
        return True
    return prev.string in (_PREFIX_OPS if prev.type == tokenize.OP else _PREFIX_WORDS)


def _refuse(node: ast.AST, why: str) -> LNDLError:
    return LNDLError(f"line {node.lineno}: {why}; the program was not run")


def _block(stmts: list[ast.stmt]) -> tuple[Node, ...]:
    nodes: list[Node] = []
    for st in stmts:
        match st:
            case ast.Assign(targets=[ast.Name(id=name)], value=ast.Dict() as value) if name == _OUT:
                nodes.append(_output(st, value))
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                _bindable(st, name)
                nodes.append(_rhs(value, name))
            case ast.Expr(value=ast.Call() as call):
                nodes.append(_rhs(call, None))
            case ast.If(test=test, body=body, orelse=orelse):
                _expr(test, frozenset())
                nodes.append(Branch(st.lineno, test, _block(body), _block(orelse)))
            case ast.Return(value=ast.Dict() as value):
                nodes.append(_output(st, value))
            case _:
                raise _refuse(
                    st,
                    "a statement binds a name (x = ...), runs a command, or is if/elif/else, "
                    "return {...} or OUT{...}",
                )
    return tuple(nodes)


def _bindable(node: ast.AST, name: str) -> None:
    if not _NAME.fullmatch(name) or name in _RESERVED:
        raise _refuse(
            node,
            f"{name!r} cannot be bound: a name starts with a letter and is none of {_RESERVED}",
        )


def _rhs(value: ast.expr, alias: str | None, bound: frozenset[str] = frozenset()) -> Any:
    """A statement's right side: a call is the command node itself, `DO` or not; else an expression,
    a value node when it binds a name. `bound`: the comprehension names in reach of a `DO` inside one."""
    if isinstance(value, ast.Call):
        name = _command(value).removeprefix(_DO)
        if value.args:
            raise _refuse(value, f"{name}(...): arguments are keyword only, write field=value")
        for kw in value.keywords:
            if kw.arg is None:
                raise _refuse(value, f"{name}(...): ** unpacking is not allowed")
            _expr(kw.value, bound)
        return Command(
            value.lineno, name, tuple((kw.arg, kw.value) for kw in value.keywords), alias
        )
    _expr(value, frozenset())
    return value if alias is None else Value(value.lineno, alias, value)


def _output(st: ast.stmt, value: ast.Dict) -> Output:
    _expr(value, frozenset())
    return Output(
        st.lineno,
        tuple((_key(value, k), v) for k, v in zip(value.keys, value.values, strict=True)),
        pointers(value),
    )


def pointers(*exprs: ast.expr) -> frozenset[str]:
    """The names the expressions point at, `*x` as `x`."""
    return frozenset(
        n.id.removeprefix(_PTR)
        for e in exprs
        for n in ast.walk(e)
        if isinstance(n, ast.Name) and n.id.startswith(_PTR)
    )


def _command(call: ast.Call) -> str:
    name = _dotted(call.func)
    if name is None:
        raise _refuse(call, "the command must be a name: name(field=value, ...)")
    return name


def _expr(node: ast.expr, bound: frozenset[str]) -> None:
    """The closed set of C3; anything else refuses the message, naming its line."""
    match node:
        case ast.Constant(value=v):
            if not (v is None or isinstance(v, str | int | float)):
                raise _refuse(
                    node, f"{v!r} is not a value: strings, numbers, true, false and null are"
                )
            if isinstance(v, float) and not math.isfinite(v):  # 1e999 parses as infinity
                raise _refuse(node, f"{v!r} is not a value: a number is finite")
        case ast.Name(id=name):
            if name.startswith(_DO):
                raise _refuse(node, "DO names a command call: DO name(field=value, ...)")
            if not (name.startswith(_PTR) or name in bound or name in _WORDS):
                raise _refuse(node, f"{name}: a name is read by pointing at it, *{name}")
        case ast.Attribute(value=value) | ast.UnaryOp(op=ast.Not() | ast.USub(), operand=value):
            _expr(value, bound)
        case ast.Subscript(value=value, slice=index):
            _expr(value, bound)
            _expr(index, bound)
        case ast.BinOp(left=left, op=op, right=right) if type(op) in _ARITH:
            _expr(left, bound)
            _expr(right, bound)
        case ast.BoolOp(values=values) | ast.List(elts=values):
            for v in values:
                _expr(v, bound)
        case ast.Compare(left=left, ops=ops, comparators=rights) if all(
            type(o) in _CMP for o in ops
        ):
            for v in (left, *rights):
                _expr(v, bound)
        case ast.IfExp(test=test, body=body, orelse=orelse):
            for v in (test, body, orelse):
                _expr(v, bound)
        case ast.Dict(keys=keys, values=values):
            for k, v in zip(keys, values, strict=True):
                _key(node, k)
                _expr(v, bound)
        case ast.GeneratorExp(
            elt=elt,
            generators=[ast.comprehension(target=ast.Name(id=var), iter=seq, ifs=ifs, is_async=0)],
        ):
            _bindable(node, var)
            _expr(seq, bound)
            for v in (*ifs, elt):
                _expr(v, bound | {var})
        case ast.Call() if _command(node).startswith(_DO):
            _rhs(node, None, bound)
        case ast.Call():
            raise _refuse(
                node, "inside an expression a command is written DO name(field=value, ...)"
            )
        case _:
            raise _refuse(node, f"{type(node).__name__} is not part of the program form")


def _key(node: ast.Dict, key: ast.expr | None) -> str:
    """A dict display's key: a bare word or a string. A pointer stands where a value stands."""
    if isinstance(key, ast.Name) and not key.id.startswith("__"):
        return key.id
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value
    raise _refuse(node, "a key is a bare word or a string; a pointer stands where a value stands")


def check(script: Script, commands: Iterable[str], known: Callable[[str], bool]) -> None:
    """ADR-0155/C1 over the read program, before anything runs: every command in the subset, every
    pointer at a name bound on an earlier line of an enclosing block or on the record, every name bound
    once. A pointer reaches only backwards, so no cycle over reference and control edges can form."""
    names = set(commands)
    taken: set[str] = set()
    unknown: list[tuple[int, str]] = []  # every unknown command, so the refusal names them all (D2)
    first: list[
        LNDLError
    ] = []  # the first pointer or alias refusal, said once the commands are measured

    def expr(node: ast.expr, visible: set[str]) -> None:
        for n in ast.walk(node):
            if isinstance(n, ast.Call):
                command(n.lineno, _command(n).removeprefix(_DO))
            elif isinstance(n, ast.Name) and n.id.startswith(_PTR):
                name = n.id.removeprefix(_PTR)
                if name not in visible and not known(name):
                    # the first, kept: every unknown command is measured before it is said (D2)
                    first.append(
                        _refuse(
                            n, f"*{name} names nothing bound on an earlier line or on the record"
                        )
                    )

    def command(line: int, name: str) -> None:
        if name not in names:
            unknown.append((line, name))

    def block(nodes: Iterable[Node], visible: set[str]) -> None:
        visible = set(visible)
        for node in nodes:
            match node:
                case Branch(test=test, body=body, orelse=orelse):
                    expr(test, visible)
                    block(body, visible)
                    block(orelse, visible)
                case Output(fields=fields):
                    for _, v in fields:
                        expr(v, visible)
                case Command() as value:
                    command(value.line, value.name)
                    for _, v in value.args:
                        expr(v, visible)
                case _:
                    expr(node.expr, visible)
            alias = getattr(node, "alias", None)
            if alias is not None:
                if alias in taken or known(alias):
                    first.append(
                        LNDLError(
                            f"line {node.line}: {alias} is bound already: a name is bound once for the "
                            "whole run; the program was not run"
                        )
                    )
                taken.add(alias)
                visible.add(alias)

    block(script.body, set())
    if unknown:  # the unknown commands come first, all of them; then the first of the rest
        lines = "; ".join(f"line {line}: unknown command {name!r}" for line, name in unknown)
        raise UnknownCommand(
            f"{lines}; the program was not run", tuple(name for _, name in unknown)
        )
    if first:
        raise first[0]


class Env(Protocol):
    """What the evaluator asks of the run: a pointer's value, a command's result."""

    def point(self, name: str) -> Awaitable[Any]: ...
    def do(self, name: str, args: dict[str, Any], line: int) -> Awaitable[Any]: ...


async def evaluate(node: ast.expr, env: Env, bound: dict[str, Any] | None = None) -> Any:
    """ADR-0155/C3: the value of a checked expression. Access and indexing read and never call; the one
    call is `DO`, a command node. EvalError names what could not be computed."""
    bound = bound or {}
    match node:
        case ast.Constant(value=v):
            return v
        case ast.Name(id=name) if name in bound:
            return bound[name]
        case ast.Name(id=name) if name in _WORDS:
            return _WORDS[name]
        case ast.Name(id=name):
            return await env.point(name.removeprefix(_PTR))
        case ast.Attribute(value=value, attr=attr):
            return _index(node, await evaluate(value, env, bound), attr)
        case ast.Subscript(value=value, slice=index):
            return _index(
                node, await evaluate(value, env, bound), await evaluate(index, env, bound)
            )
        case ast.BinOp(left=left, op=op, right=right):
            a, b = await evaluate(left, env, bound), await evaluate(right, env, bound)
            return _arith(node, _ARITH[type(op)], a, b)
        case ast.UnaryOp(op=op, operand=operand):
            v = await evaluate(operand, env, bound)
            if isinstance(op, ast.Not):
                return not v
            try:
                return -v
            except TypeError:
                raise EvalError(f"line {node.lineno}: - needs a number, not {_kind(v)}") from None
        case ast.BoolOp(op=op, values=values):
            for v in values:
                last = await evaluate(v, env, bound)
                if bool(last) is isinstance(op, ast.Or):
                    return last
            return last
        case ast.Compare(left=left, ops=ops, comparators=rights):
            a = await evaluate(left, env, bound)
            for op, right in zip(ops, rights, strict=True):
                b = await evaluate(right, env, bound)
                sign, fn = _CMP[type(op)]
                try:
                    ok = fn(a, b)
                except TypeError:
                    raise EvalError(
                        f"line {node.lineno}: cannot compare {_kind(a)} {sign} {_kind(b)}"
                    ) from None
                if not ok:
                    return False
                a = b
            return True
        case ast.IfExp(test=test, body=body, orelse=orelse):
            return await evaluate(body if await evaluate(test, env, bound) else orelse, env, bound)
        case ast.List(elts=elts):
            items, size = [], 0
            for v in elts:  # counted as built: no part after the one past the limit is computed
                items.append(await evaluate(v, env, bound))
                size += 1 + _size(items[-1])
                if size > LIMIT:
                    raise _past(node)
            return items
        case ast.Dict(keys=keys, values=values):
            fields, sizes, size = {}, {}, 0
            for k, v in zip(keys, values, strict=True):
                key = _key(node, k)
                if (
                    key in fields
                ):  # a key written again holds only its last value: what that one landed as
                    size -= sizes[key]  # leaves
                fields[key] = await evaluate(v, env, bound)
                sizes[key] = 1 + len(key) + _size(fields[key])
                size += sizes[key]
                if size > LIMIT:
                    raise _past(node)
            return fields
        case ast.Call(keywords=keywords):
            args = {kw.arg: await evaluate(kw.value, env, bound) for kw in keywords}
            return await env.do(_command(node).removeprefix(_DO), args, node.lineno)
        case _:  # the comprehension, the only loop
            (gen,) = node.generators
            seq = await evaluate(gen.iter, env, bound)
            if not isinstance(seq, list | tuple | dict | str):
                raise EvalError(
                    f"line {node.lineno}: a comprehension runs over a list, not {_kind(seq)}"
                )
            out, size = [], 0
            for item in seq:
                work = _WORK.get() + 1
                if work >= LIMIT:  # a turn for other tasks, so a cancel or the run's deadline lands
                    await asyncio.sleep(0)
                    work = 0
                _WORK.set(work)
                inner = bound | {gen.target.id: item}
                for c in gen.ifs:
                    if not await evaluate(c, env, inner):
                        break
                else:
                    out.append(await evaluate(node.elt, env, inner))
                    size += 1 + _size(out[-1])  # the item and what it holds
                    if size > LIMIT:
                        raise _past(node)
            return out


def _index(node: ast.expr, value: Any, key: Any) -> Any:
    """`.field` or `[i]`: a dict's key, a list's or a string's position, a Spec's field; read, never
    called."""
    if isinstance(value, BaseModel) and isinstance(key, str) and key in type(value).model_fields:
        return getattr(value, key)
    if isinstance(value, dict):  # any key the dict holds: `.field` for a string, `[i]` for the rest
        try:
            missing = key not in value
        except TypeError:  # a list or a dict as the key: nothing a dict can hold
            raise EvalError(f"line {node.lineno}: {_kind(key)} cannot name a field") from None
        if missing:
            # the keys as the dict holds them: a mixed set has no order to sort by
            raise EvalError(
                f"line {node.lineno}: no field {key!r} in the dict (it has {list(value)[:10]})"
            )
        return value[key]
    if isinstance(value, list | tuple | str) and isinstance(key, int) and not isinstance(key, bool):
        if not -len(value) <= key < len(value):
            raise EvalError(
                f"line {node.lineno}: index {key} is past the end of {_kind(value)}[{len(value)}]"
            )
        return value[key]
    raise EvalError(f"line {node.lineno}: {_kind(value)} cannot be read at {key!r}")


def _arith(node: ast.expr, op: tuple[str, Callable[[Any, Any], Any]], a: Any, b: Any) -> Any:
    sign, fn = op
    seq, times = (b, a) if isinstance(a, int) else (a, b)
    if (
        sign == "*"
        and isinstance(seq, list | tuple | str)
        and isinstance(times, int)
        and _size(seq) * times > LIMIT
    ):
        raise _past(node)  # refused before it is built, not after
    if (
        sign == "*"
        and isinstance(a, int)
        and isinstance(b, int)
        and (a.bit_length() + b.bit_length() - 1) // 3 > LIMIT
    ):
        raise _past(node)  # the product of two long numbers holds the loop while it is built
    try:
        value = fn(a, b)
    except TypeError:
        raise EvalError(
            f"line {node.lineno}: cannot apply {sign} to {_kind(a)} and {_kind(b)}"
        ) from None
    except ZeroDivisionError:
        raise EvalError(f"line {node.lineno}: division by zero") from None
    except OverflowError:
        raise EvalError(
            f"line {node.lineno}: the result of {sign} is too large for a number"
        ) from None
    if isinstance(value, float) and not math.isfinite(
        value
    ):  # a float past its range is infinity, not an error
        raise EvalError(f"line {node.lineno}: the result of {sign} is too large for a number")
    return _built(node, value)


def _built(node: ast.expr, value: Any) -> Any:
    if _size(value) > LIMIT:
        raise _past(node)
    return value


def _past(node: ast.expr) -> EvalError:
    return EvalError(f"line {node.lineno}: the value built here is past the size limit of {LIMIT}")


def _size(value: Any) -> int:
    """Characters and items through nesting, counted until past LIMIT and no further. A whole
    number is one item until it is past 64 bits, then its digits."""
    n, stack = 0, [value]
    while stack and n <= LIMIT:
        v = stack.pop()
        if isinstance(v, str):
            n += len(v)
        elif isinstance(v, dict):
            n += len(v) + sum(
                len(k) if isinstance(k, str) else 1 for k in v
            )  # a key is characters too
            if n <= LIMIT:  # past the limit already: what it holds is not walked
                stack.extend(v.values())
        elif isinstance(v, list | tuple):
            n += len(v)
            if n <= LIMIT:
                stack.extend(v)
        elif isinstance(v, int) and v.bit_length() > 64:
            n += v.bit_length() // 3  # a long number is its digits, near enough: three bits to one
        else:
            n += 1
    return n


def _kind(value: Any) -> str:
    return "null" if value is None else type(value).__name__


def program_guidance(outputs: tuple[str, ...] = (), commands: Iterable[str] | None = None) -> str:
    """The program section of the system prompt, in place of the three constructs' (ADR-0155/C6)."""
    o = outputs[0] if outputs else "name"
    show = (
        "*name or context.show" if commands is None or "context.show" in set(commands) else "*name"
    )
    return (
        "You act by writing one program in your reply, in one fenced block (```). Prose outside the "
        "block is yours and runs nothing; inside it, one statement per line, blocks by indent, # starts "
        "a comment:\n"
        "  r1 = name(field=value, ...)        run one of the commands listed below; its result is *r1\n"
        '  t1 = *r1[0].title + " "            a value computed from results; it costs nothing until read\n'
        '  if *t1 != "":                      a branch, with elif and else; a name bound in it stays there\n'
        f"      return {{{o}: *t1}}           finish from inside a branch\n"
        f"  OUT{{{o}: (x for x in *r1 if x.score > 0.8)}}   finish: each output an expression "
        f"(this run's outputs: {', '.join(outputs) if outputs else 'listed below'})\n"
        "An expression is data: *name, .field, [i], + - * /, comparisons, and, or, not, literals "
        "({key: value} and [a, b]), a if c else b, and one comprehension (x for x in *r if ...). A command "
        "inside an expression is DO name(field=value), run only when that part is reached. A name is bound "
        "once and read by pointing at it; *_r41 reaches any entry by its record name.\n"
        "The whole block is read before any of it runs: a block that cannot be read runs nothing, and you "
        f"are told the line. A result another line read is shown as a placeholder ({show} "
        "brings it back); a result nothing read, and what OUT{} names, is shown whole."
    )
