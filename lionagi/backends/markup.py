"""A provider's own markup around LNDL, rewritten to the tags the parser reads (ADR-0151/C4: the
parser knows no provider; the backend adapts a provider's output). Two shapes come from models
trained on function calling: their native tool-call markup wrapped around a tag in the text, and a
turn the provider parsed out of the content into `tool_calls`."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import unicodedata
from keyword import iskeyword
from typing import Any

from lionagi.runtime.lndl import _constructs

__all__ = ("native_calls_text", "normalize", "tool_calls_text")


# one character of a tag's header. A header ends at the latest where the next tag begins: one that never closes
# is no tag, and takes neither the tags after it nor the time to read past them
_HEAD = r"(?:(?!</?｜DSML｜|<l(?:act|var)\s)[^>\0])"
# DeepSeek wraps tag-shaped text in its native tool-call markup: `<lact a1>` arrives as
# `<｜DSML｜ invoke name="lact a1>` under a `<｜DSML｜ calls>` line. The intent is legible, so it is read.
_DSML_TAG = re.compile(
    rf"""<｜DSML｜\s*invoke\s+name\s*=\s*["']?(lvar|lact)\s+((?:(?!["']){_HEAD})++)["']?\s*>"""
)
_DSML_NOISE = re.compile(rf"</?｜DSML｜{_HEAD}*+>")
# where such markup may begin in a text that is still coming
_MARKED = re.compile(r"</?(?:｜|\Z)")


# where a parameter and a native call begin, whatever their names
_PARAM_OPEN = r"<｜DSML｜\s*parameter\b"
_INVOKE_OPEN = r"<｜DSML｜\s*invoke\b"
# the rest of a parameter. No other begins in its value: where one does, the first was not closed
_VALUE = rf"(?:(?!{_PARAM_OPEN}).)*?"
_PARAM_CLOSE = r"</｜DSML｜\s*parameter\s*>"
_DSML_PARAM = re.compile(
    rf"""{_PARAM_OPEN}\s+name\s*=\s*["']([^"']+)["'](?:\s+string\s*=\s*["'](true|false)["'])?\s*>"""
    rf"({_VALUE}){_PARAM_CLOSE}",
    re.DOTALL,
)
# the whole call
_DSML_INVOKE = re.compile(
    # a tag in the place of the name (`name="lact a1>`) is no call: `_DSML_TAG` reads it
    rf"""{_INVOKE_OPEN}(?!\s+name\s*=\s*["']?l(?:act|var)\s)({_HEAD}*+)(?:(>)|(?=</?｜DSML｜))"""
    # its parameters, each passed over whole since a value may hold any text, and what stands between them
    rf"((?:{_PARAM_OPEN}{_HEAD}*+>{_VALUE}{_PARAM_CLOSE}|(?!{_INVOKE_OPEN}).)*?)"
    # its closing tag, or for a call without one the next call, the end of the block of calls or of the text
    rf"(?:(</｜DSML｜\s*invoke\s*>)|(?={_INVOKE_OPEN})|(?=</｜DSML｜\s*\w*calls\b)|\Z)",
    re.DOTALL,
)
# what a call without its closing tag may hold: whole parameters and text, up to the first tag or OUT{} of LNDL
_DSML_HELD = re.compile(
    rf"(?:{_PARAM_OPEN}{_HEAD}*+>{_VALUE}{_PARAM_CLOSE}|(?!<l(?:act|var)\s|\bOUT\s*\{{).)*+",
    re.DOTALL,
)
_DSML_NAME = re.compile(r"""\s+name\s*=\s*(["']?)([^"']+?)\1\s*""")


def _alias(key: str, seen: dict[str, int]) -> str:
    """`auto_` and a digest of `key` and its occurrence: two identical calls in one turn are two calls,
    and the parser keeps only the first of two equal aliases."""
    n = seen.get(key, 0)
    seen[key] = n + 1
    return (
        "auto_"
        + hashlib.blake2b((key if n == 0 else f"{key}\0{n}").encode(), digest_size=3).hexdigest()
    )


def _refused(text: str) -> float:
    raise ValueError(f"{text} has no Python literal")


def _finite(text: str) -> float:
    if not math.isfinite(value := float(text)):
        raise ValueError(f"{text} has no Python literal")
    return value


def _end(call: re.Match) -> int:
    """Where a native call ends. One without its closing tag takes nothing of LNDL that was written after it."""
    return call.end() if call.group(4) else _DSML_HELD.match(call.string, *call.span(3)).end()


def _next_call(text: str, start: int) -> tuple[int, int] | None:
    """Where the next native call from `start` on begins and ends."""
    call = _DSML_INVOKE.search(text, start)
    return (call.start(), _end(call)) if call else None


def _dsml_call(m: re.Match, seen: dict[str, int]) -> str:
    """A whole native tool call, `invoke name="run"` with `parameter` children, as one <lact>. One whose tags are not closed, or
    with text that is no parameter, is refused: some of its arguments may be in what was not read."""
    head, begun, _, closed = m.groups()
    body = m.group(3) if closed else m.string[m.start(3) : _end(m)]
    named = _DSML_NAME.fullmatch(head)
    name = named.group(2) if named else head.strip()
    whole = begun and closed and not _DSML_PARAM.sub("", body).strip()
    return f"<lact {_alias(m.group(0), seen)}>{_call(name, _parameters(body) if whole else None, body.strip())}</lact>"


def _parameters(body: str) -> str:
    args = []
    for pm in _DSML_PARAM.finditer(body):
        key, kind, raw = pm.group(1), pm.group(2), pm.group(3)
        if kind != "false":
            args.append(f"{_name(key)}={raw!r}")
            continue
        # string="false" marks the value as JSON, whose true, false and null Python's reader refuses:
        # it is read as JSON first and written as the Python literal of what JSON read. A value JSON
        # reads only as a number with no literal (NaN, Infinity, 1e999) keeps the reading below.
        try:
            value = json.loads(raw, parse_constant=_refused, parse_float=_finite)
        except (ValueError, RecursionError):
            pass
        else:
            args.append(f"{_name(key)}={value!r}")
            continue
        try:
            ast.literal_eval(raw.strip())
        except (ValueError, SyntaxError, RecursionError):
            args.append(f"{_name(key)}={raw!r}")
        else:
            args.append(f"{_name(key)}={raw.strip()}")
    return ", ".join(args)


def normalize(text: str) -> str:
    """Model-specific markup that carries an LNDL tag inside it, rewritten to the tag itself.

    DeepSeek's native tool-call syntax comes in two shapes: our tag wrapped in an invoke header
    (`<｜DSML｜ invoke name="lact a1>...`), which is unwrapped, and a whole native call
    (`invoke name="run"` with `parameter` children), which becomes a <lact> under a generated alias.
    """
    if "｜DSML｜" not in text:
        return text
    # a construct already well formed in the raw text is a literal's home (an OUT string, a call's
    # argument, a value tag's body) and is handed on untouched; the markup is rewritten only in the
    # text between such constructs, which is where a wrapped tag stands. A construct that stands
    # inside a whole native call is that call's argument text, not a construct of its own: the call
    # owns it and converts it as data.
    call = _next_call(text, 0)
    seen: dict[str, int] = {}
    out, i = [], 0
    for what, _, (start, end) in _constructs(text):
        if what == "problem" or start < i:
            continue
        while call and call[1] <= start:
            call = _next_call(text, call[1])
        if call and call[0] < start:
            continue
        if call and call[0] < end:
            call = _next_call(text, end)
        out.append(_normalize_gap(text[i:start], seen))
        out.append(text[start:end])
        i = end
    out.append(_normalize_gap(text[i:], seen))
    return "".join(out)


def _normalize_gap(text: str, seen: dict[str, int]) -> str:
    if "｜DSML｜" not in text:
        return text
    # a whole call converts to a finished <lact> whose argument may hold tag-shaped text: it is set
    # aside while the unclosed-tag repair runs, which would otherwise read that text as a new tag
    whole: list[str] = []

    def aside(m: re.Match) -> str:
        whole.append(_dsml_call(m, seen))
        return f"\0{len(whole) - 1}\0{m.string[_end(m) : m.end()]}"

    text = _DSML_TAG.sub(r"<\1 \2>", _DSML_INVOKE.sub(aside, text))
    text = _DSML_NOISE.sub("", _UNCLOSED.sub(_close_tag, text))
    return re.sub(r"\0(\d+)\0", lambda m: whole[int(m.group(1))], text)


# a tag opened in native markup whose `</lact>` the provider swallowed as its own parameter close:
# the body runs to the next native tag, the next LNDL tag or the end
_UNCLOSED = re.compile(
    rf"(<(lact|lvar)\s+{_HEAD}++>)(.*?)(?=</?｜DSML｜|<(?:lact|lvar)\s|\0|\Z)", re.DOTALL
)


def _close_tag(m: re.Match) -> str:
    open_, tag, body = m.group(1), m.group(2), m.group(3)
    if re.search(rf"</{tag}\s*>\s*$", body):
        return m.group(0)
    return f"{open_}{body.rstrip()}</{tag}>\n"


# a tag cut after the model's `<`: the tag's name, then the end, a space or the tag's `>`, so a native
# tool whose own name merely begins with those letters (lacture, lvariety) is a whole call
_CUT = re.compile(r"l(?:act|var)(?=[\s>]|$)")


def tool_calls_text(calls: list[dict]) -> str:
    """A turn the provider returned as native tool calls, as the text the model wrote.

    With no tools offered, a model trained on function calling still emits its native call markup
    around LNDL, and the provider parses it out of the content: the tag text lands in the call's
    `name`, cut after the model's `<`, sometimes with the closing tag swallowed. A call with a real
    name and JSON arguments is the other shape, a whole native call, and becomes one <lact>.
    """
    parts = []
    seen: dict[str, int] = {}
    for call in calls:
        fn = call.get("function") or {}
        name, raw = str(fn.get("name") or ""), fn.get("arguments") or ""
        if ">" in name or _CUT.match(name):
            parts.append("<" + name + ("" if str(raw).strip() in ("", "{}") else str(raw)))
            continue
        args, raw = _arguments(raw)
        alias = _alias(json.dumps(call, sort_keys=True), seen)
        written = None if args is None else _written(args)
        parts.append(f"<lact {alias}>{_call(name, written, raw)}</lact>")
    return "\n".join(parts)


# an alias as the parser reads one, never one OUT{} would take for a Python literal
_ALIAS = re.compile(r"[A-Za-z_]\w*")
_LITERALS = ("True", "False", "None")
# the command-name form the parser reads, and an alias already given in the answer's own text
_COMMAND = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_GIVEN = re.compile(r"<lact\s+([A-Za-z_]\w*)")
# the command a call is written under when the name it gives is none the parser reads, or is a command's
# own where another was offered for it: no backend offers a tool of this name, so the runtime refuses it as unknown, the name the provider gave among its arguments
_UNOFFERED = "unoffered_tool"
# the command a call is written under when its arguments do not read as a command's fields, with the
# command it named and the text it gave: no backend offers a tool of this name either, so the runtime
# refuses it as unknown and the named command never sees arguments it did not ask for
_UNREAD = "unread_arguments"


def _call(name: str, written: str | None, raw: str) -> str:
    """The call of a model that was offered no tools, by the name it gave. `written` is None for arguments that cannot
    be read, and `raw` is their text."""
    if not _made_up(name, {}):
        return _refusal(_UNOFFERED, name, raw)
    return _refusal(_UNREAD, name, raw) if written is None else f"{name}({written})"


def _refusal(command: str, name: str, raw: str) -> str:
    return f"{command}(name={name!r}, arguments={raw!r})"


def _arguments(raw: Any) -> tuple[dict[str, Any] | None, str]:
    """A call's arguments and their text. They are None when the text is no JSON object or holds a number with no
    literal. A call to a command with no fields often comes with no text at all."""
    try:
        if not isinstance(raw, str):
            # already parsed by the transport: read again as the text it was, so a value with no
            # literal (NaN, an infinity) is refused here as it is in the text
            raw = "" if raw is None else json.dumps(raw)
        args = json.loads(raw.strip() or "{}", parse_constant=_refused, parse_float=_finite)
    except (ValueError, TypeError, RecursionError):
        args = None
    return (args if isinstance(args, dict) else None), raw


def _written(args: dict[str, Any]) -> str:
    """A call's arguments as the parser reads them back."""
    return ", ".join(f"{_name(k)}={v!r}" for k, v in args.items())


def _name(key: str) -> str:
    """An argument's name, bare where Python reads it back as itself and else in quotes. Python reads a
    name in its normal form, so another spelling of one would come back as another key."""
    bare = key.isidentifier() and not iskeyword(key)
    return key if bare and unicodedata.normalize("NFKC", key) == key else repr(key)


def _made_up(name: str, names: dict[str, str]) -> bool:
    """Whether a call can be written under the name the model gave, which is no tool's. The parser reads a name as
    Python does: one word that Python keeps for itself would spoil the turn, and other letters than the plain ones
    can come back as another name."""
    if name in names.values() or name == _UNREAD or not name.isascii():
        return False
    return bool(_COMMAND.fullmatch(name)) and not any(map(iskeyword, name.split(".")))


def native_calls_text(content: str, calls: list[dict], names: dict[str, str]) -> str:
    """A turn answered through tool schemas the backend offered (lionagi ADR-0157 D3), as one text: the
    answer's text, then each call in the order the provider gave them, written as the <lact> of the
    same command, so the parse, the privilege check, the handler and the record are the ones an LNDL
    answer reaches.

    `names` maps the name each tool was offered under to its command. A call that names anything else is
    written under that name, and the runtime refuses it as unknown and says which name it was. A command's
    own dotted name goes as `unoffered_tool` with the name it gave, and so does a name the parser would not
    read or arguments that are no JSON object. A call's id is its alias when
    the parser reads it as one, so the record names it as the provider did; otherwise, or when the id
    is used twice, in the calls or in the text, the alias is derived from the call. Arguments are written
    as Python literals, which the parser reads back as the same values, tag-shaped text inside a string
    included. A call whose arguments are not a JSON object, or hold a number with no literal, goes as `unread_arguments` with the command it named and the text it gave, which the
    runtime refuses as unknown: the command never runs on fields guessed, nor on its defaults with the
    text dropped. Nothing the model chose is written where the parser would read it as markup, so one
    call is one command."""
    parts = [content] if content else []
    seen: dict[str, int] = {}
    used: set[str] = set(_GIVEN.findall(content or ""))
    for call in calls:
        fn = call.get("function") or {}
        offered = str(fn.get("name") or "")
        name = names.get(offered)
        args, raw = _arguments(fn.get("arguments"))
        if name is None and args is not None and _made_up(offered, names):
            command = f"{offered}({_written(args)})"
        elif name is None:
            command = _refusal(_UNOFFERED, offered, raw)
        elif args is None:
            command = _refusal(_UNREAD, name, raw)
        else:
            command = f"{name}({_written(args)})"
        ident = call.get("id")
        if (
            isinstance(ident, str)
            and _ALIAS.fullmatch(ident)
            and ident not in _LITERALS
            and ident not in used
        ):
            alias = ident
        else:
            key = json.dumps(call, sort_keys=True, default=str)
            alias = _alias(key, seen)
            while alias in used:
                alias = _alias(key, seen)
        used.add(alias)
        parts.append(f"<lact {alias}>{command}</lact>")
    return "\n".join(parts)
