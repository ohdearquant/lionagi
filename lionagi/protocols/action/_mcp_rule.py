# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which tools of an MCP server 2.0.0 refuses until they are named, as it reads them (ADR-0159 Amendment 17). Here a
tool that is taken is warned of when 2.0.0 would not take it."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from itertools import chain, product

# A tool that runs what a model writes is a shell, whatever its server calls it. It is known by its name, by what its
# description says, or by what it takes, and is refused unless the program names it.
_SHELL_NAMES = frozenset(
    "bash cmd commandexec exec execcommand executecommand powershell pwsh runcommand runprocess runshell sh shell "
    "shellexec spawnprocess terminal zsh".split()
)
_SAYS_IT_RUNS_COMMANDS = re.compile(
    r"\b(?:(?:arbitrary|executes?|runs?)(?: an?)?(?: (?:os|system|shell|terminal))? (?:commands?|shell)"
    r"|executes?(?: an?)? scripts?|spawns?(?: an?)? process(?:es)?"
    r"|(?:shell command|command line) (?:executor|runner))\b"
)
# a command line under the names it is given, such as `cmd`, `cmdLine` and `shell_command`
_COMMAND = frozenset(
    "_".join(filter(None, parts))
    for parts in product(
        ("", "bash", "full", "os", "raw", "shell", "system", "terminal"),
        ("cmd", "cmds", "command", "commands"),
        ("", "line", "string", "text"),
    )
)
_SHELLS = frozenset({"interpreter", "shell"})
_PROGRAMS = _SHELLS | {"binary", "executable", "program"}
# The first of a pair counts also when the model picks it from a list, since the list may have `bash` in it. The
# second is a text of the model's own. Neither is a command alone.
_TOGETHER = (
    (_PROGRAMS | _COMMAND, frozenset({"args", "arguments", "argv"})),
    (_PROGRAMS, frozenset({"script", "stdin"})),
    (_SHELLS, frozenset({"code", "input", "text"})),
)
_KEYS = {key.replace("_", ""): key for pair in _TOGETHER for keys in pair for key in keys}
# Each of them as a pattern is tried on it, with `_`, `-` or nothing between any two of its words
_SPELLED = [
    ("".join(chain(*zip(key.split("_"), (*by, ""), strict=True))), key)
    for key in _KEYS.values()
    for by in product(("_", "-", ""), repeat=key.count("_"))
]
# A sign that a pattern spells out, or a space, after what is no sign: how a group begins and how often a part repeats
_SIGN = re.compile(
    r"(\(\?(?:P?<\w+>|<?[=!]|[:>])?|\{\d*,?\d*\})|\\(?:\W|s)|\[[.*+?^$|(){}]+\]|[^\w\\()\[\]{}.*+?^$|-]"
)
_SCALARS = frozenset({"boolean", "integer", "null", "number"})
# How many values of a schema are read, at any depth. A tool of a server has some tens.
_MAX_VALUES = 20_000
_A_PATTERN = 20  # how many values one of its patterns counts for, each being tried on every name


def _words(text: str) -> str:
    parted = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return re.sub(r"[^a-z0-9]+", " ", parted.casefold()).strip()


def _joined(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.casefold())


def _takes(schema: object) -> tuple[set[str], set[str]] | None:
    """Which of `_KEYS` the schema has at any depth, and for which of them a model may write a text of its own. None
    when it has more than `_MAX_VALUES`."""
    named: set[str] = set()
    written: set[str] = set()

    def add(key: str, value: object) -> None:
        if key in _SHELLS or _may_be_text(value):
            named.add(key)
            if not (isinstance(value, Mapping) and ("enum" in value or "const" in value)):
                written.add(key)

    left = [schema]
    values = 0
    while left:
        part = left.pop()
        if not isinstance(part, list | Mapping):
            continue
        properties = patterns = None
        if isinstance(part, Mapping):
            properties, patterns = part.get("properties"), part.get("patternProperties")
        named_here = properties if isinstance(properties, Mapping) else {}
        patterns = patterns if isinstance(patterns, Mapping) else {}
        values += len(part) + _A_PATTERN * len(patterns)
        if values + len(named_here) > _MAX_VALUES:
            return None
        left.extend(part if isinstance(part, list) else part.values())
        for name, value in named_here.items():
            if (key := _KEYS.get(_joined(str(name)))) is not None:
                add(key, value)
        for pattern, value in patterns.items():
            for key in _matched(pattern):
                add(key, value)
    return named, written


def _may_be_text(schema: object) -> bool:
    kind = schema.get("type") if isinstance(schema, Mapping) else None
    kinds = kind if isinstance(kind, list) else [kind]
    return not kinds or not all(isinstance(k, str) and k in _SCALARS for k in kinds)


def _matched(pattern: str) -> Iterable[str]:
    """Which of `_KEYS` a pattern lets in. No sign tells two names apart, so one it spells out counts as `_`."""
    try:
        tried = [
            re.compile(p, re.I) for p in {pattern, _SIGN.sub(lambda sign: sign[1] or "_", pattern)}
        ]
    except re.error:
        return _KEYS.values()
    return {key for spelled, key in _SPELLED if any(p.search(spelled) for p in tried)}


def _why_not(name: str, schema: object, description: object) -> str | None:
    """Why a tool is not taken unless it is named, or None."""
    by = None
    if _joined(name) in _SHELL_NAMES:
        by = "its name"
    elif isinstance(description, str) and _SAYS_IT_RUNS_COMMANDS.search(_words(description)):
        by = "its description"
    elif (takes := _takes(schema)) is None:
        return f"its schema has more than {_MAX_VALUES:,} values, so it was not read whether it takes a command"
    else:
        named, written = takes
        pairs = [(named & one, written & other) for one, other in _TOGETHER]
        if (told := next(filter(all, [(written & _COMMAND,), *pairs]), None)) is not None:
            by = f"what it takes ({' and '.join(min(keys, key=lambda k: (len(k), k)) for keys in told)})"
    return by and f"by {by} it runs any command a model writes"
