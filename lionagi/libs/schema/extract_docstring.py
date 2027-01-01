# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import inspect
import re
from collections.abc import Callable
from itertools import takewhile
from typing import Literal

# The line above the parameters, and a line that ends the description: `Args:`, `Returns:` or `:returns: text`.
# A role is part of the text: :class:`Book`, :py:class:`Book`.
_ARGS = re.compile(r"(args|arguments|params|parameters)\s*:?\s*", re.IGNORECASE)
_SECTION = re.compile(
    r"(args|arguments|params|parameters|returns?|yields?|raises)\s*:\s*|:\w[^:]*:(?![\w:]*`).*",
    re.I,
)
# `name (type): text`, where several names may share a text, and `:param type name: text`
_GOOGLE = re.compile(r"(\*{0,2}\w+(?:\s*,\s*\*{0,2}\w+)*)\s*(?:\(.*?\)\s*)?:\s*(.*)")
_REST = re.compile(r":param\s+(?:[^:]*\s)?\*{0,2}(\w+)\s*:\s*(.*)")


def extract_docstring(
    func: Callable, style: Literal["google", "rest"] = "google"
) -> tuple[str | None, dict[str, str]]:
    """The first paragraph of a function's docstring as one line, None where there is none, and what the
    docstring says of each parameter. Raises ValueError for a style that is neither "google" nor "rest"."""
    style = str(style).strip().lower()
    if style not in ("google", "rest"):
        raise ValueError(f'{style} is not supported. Please choose either "google" or "reST".')
    # a class without one has its base's from `getdoc`, which says nothing of it
    doc = inspect.cleandoc(func.__doc__ or "") if inspect.isclass(func) else inspect.getdoc(func)
    lines = (doc or "").splitlines()
    first = takewhile(lambda line: line.strip() and not _SECTION.fullmatch(line), lines)
    said = _google(lines) if style == "google" else _rest(lines)
    return " ".join(line.strip() for line in first) or None, said


def _google(lines: list[str]) -> dict[str, str]:
    start = next((i for i, line in enumerate(lines, 1) if _ARGS.fullmatch(line)), len(lines))
    section = takewhile(lambda line: not line or line[0].isspace(), lines[start:])
    said: dict[str, str] = {}
    names: list[str] = []
    left = None  # where the names stand; what is further in goes on with the text before it
    for line in filter(str.strip, section):
        text = line.strip()
        indent = len(line) - len(line.lstrip())
        left = indent if left is None else left
        found = _GOOGLE.fullmatch(text) if indent <= left else None
        if found:
            names, text = re.findall(r"\w+", found[1]), found[2]
            said.update(dict.fromkeys(names, ""))
        said.update({name: f"{said[name]} {text}".strip() for name in names})
    return said


def _rest(lines: list[str]) -> dict[str, str]:
    said: dict[str, str] = {}
    name = None
    for line in filter(str.strip, lines):
        text = line.strip()
        if found := _REST.fullmatch(text):
            name, text = found.groups()
            said[name] = ""
        elif not line[0].isspace():
            name = None
        if name is not None:
            said[name] = f"{said[name]} {text}".strip()
    return said
