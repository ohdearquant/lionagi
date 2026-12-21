"""The coding tools over a tree (lionagi ADR-0157 D9 and Amendment 3): a file whole or by line
number, a directory's names, a search, and an edit that lands only where its text occurs once.

They work through a `Tree`. `LocalTree` is a directory on this machine, so an edit is a write there;
a tree held somewhere else implements the same four calls. Nothing is registered by importing this
module: `code_handlers` and `file_handlers` return handlers for the application to register.
"""

from __future__ import annotations

import asyncio
import difflib
import os
import re
import shutil
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field

from lionagi.runtime.actor import Context, Handler

__all__ = (
    "Edit",
    "ListDir",
    "LocalTree",
    "Read",
    "ReadLines",
    "Search",
    "Tree",
    "code_handlers",
    "file_handlers",
    "numbered",
    "reend",
    "replace_once",
)

_PATH = "relative to the tree's root; an absolute path must lie inside the tree"


class Read(BaseModel):
    """Read a file whole."""

    path: str = Field(description=_PATH)


class ListDir(BaseModel):
    """List a directory: its names, sorted, with / after each directory."""

    path: str = Field(default=".", description=_PATH)


class ReadLines(BaseModel):
    """A file by line number: `start` to `end` inclusive, numbered, with the file's length. For the
    span a search pointed at; a whole file is `read`."""

    path: str = Field(description=_PATH)
    start: int = Field(default=1, ge=1)
    end: int | None = Field(default=None, description="inclusive; the end of the file when omitted")


class Search(BaseModel):
    """Lines matching a regular expression under a path, as `file:line:text`, every match;
    `(no matches)` when there are none."""

    pattern: str = Field(description="a regular expression in rg / grep -E syntax")
    path: str = Field(default=".", description="a file or directory, " + _PATH)
    include: str | None = Field(
        default=None, description="a file glob to search within, e.g. `*.py`"
    )


class Edit(BaseModel):
    """Replace `old` with `new` in a file. `old` must occur exactly once, verbatim, so the edit lands
    where it was read; an `old` that occurs twice or not at all is refused and the file untouched."""

    path: str = Field(description=_PATH)
    old: str = Field(min_length=1, description="the exact text to replace, as read_lines showed it")
    new: str = Field(
        description="what replaces it, its lines ended by \\n or \\r\\n; empty deletes"
    )


class Tree(Protocol):
    """Where the code is. `search` returns `file:line:text` lines, empty for no match, and raises on
    a bad pattern; `list_dir` returns names, sorted, with `/` after a directory."""

    async def read(self, path: str) -> str: ...
    async def write(self, path: str, text: str) -> None: ...
    async def search(self, pattern: str, path: str, include: str | None) -> str: ...
    async def list_dir(self, path: str) -> list[str]: ...


class LocalTree:
    """A directory on this machine, and nothing outside it.

    Every call resolves its path, symbolic links included, and refuses with PermissionError a path
    that leaves the directory: a `..`, an absolute path elsewhere, or a link that points out,
    whenever the link was made. The check and the open are two steps, so a link swapped in between
    them by another process is not caught: the directory is trusted not to be changed under a call
    by anything but these tools.

    `search` runs `rg` where it is installed, which skips what `.gitignore` and `.ignore` files name,
    else `grep -rE`, which reads every file. Either one reads hidden files, skips `.git` and follows
    no link it meets on its walk. The pattern is given after `--`, so a pattern that starts with a
    dash is a pattern and never an option. A file is read and written as UTF-8 with its own line
    endings, so an edit changes its span and nothing else.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise NotADirectoryError(f"{root} is not a directory")
        self.rg = shutil.which("rg")

    def inside(self, path: str) -> Path:
        """`path` resolved against the root; PermissionError when it resolves outside."""
        target = (self.root / path).resolve()
        if target != self.root and self.root not in target.parents:
            raise PermissionError(f"{path} is outside the tree")
        return target

    async def read(self, path: str) -> str:
        target = self.inside(path)
        return await asyncio.to_thread(_read, target)

    async def write(self, path: str, text: str) -> None:
        target = self.inside(path)
        await asyncio.to_thread(_write, target, text)

    async def list_dir(self, path: str) -> list[str]:
        target = self.inside(path)
        return sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())

    async def search(self, pattern: str, path: str, include: str | None) -> str:
        where = self.inside(path).relative_to(self.root).as_posix()
        if self.rg:
            argv = [
                self.rg,
                "--no-config",  # a config file named by the environment adds no option
                "-n",
                "--no-heading",
                "--color",
                "never",
                "--hidden",  # hidden files are part of the tree (.github/ci.yml); .git is not
                "--no-require-git",  # ignore files count in a directory that is not a repository
                "-H",  # a single file named as the path keeps its filename column
                "-g",
                "!.git",
            ]
            if include:
                argv += ["-g", include]
        else:
            argv = ["grep", "-rnIEH", "--exclude-dir=.git"]
            if include:
                argv += [f"--include={include}"]
        argv += ["--", pattern, where]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.root,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await proc.communicate()
        except BaseException:  # a cancelled call leaves no search running
            if proc.returncode is None:
                proc.kill()
            raise
        if proc.returncode is not None and proc.returncode > 1:  # 1 is "no matches" for both
            message = err.decode("utf-8", "replace").strip()
            raise ValueError(message or f"search exited {proc.returncode}")
        lines = out.decode("utf-8", "replace").split("\n")  # `.` prints `./x`
        return "".join(line.removeprefix("./") + "\n" for line in lines if line)


def _read(target: Path) -> str:
    with target.open(encoding="utf-8", newline="") as f:
        return f.read()


def _write(target: Path, text: str) -> None:
    with target.open("w", encoding="utf-8", newline="") as f:
        f.write(text)


def physical(text: str) -> list[str]:
    """`text` as the lines an editor shows, each with its own ending. A line ends at `\\n` only, so
    U+2028 or NEL inside one is text: `str.splitlines` would break the line there, and the numbering
    and the ending each line keeps would disagree with what an edit matches against."""
    return [line for line in re.split(r"(?<=\n)", text) if line]


def unended(line: str) -> str:
    """A physical line without its ending, which is one CRLF, else one LF, else none. A CR anywhere
    else, the last line's final one included, is text: read as it is and kept by an edit."""
    return line[:-2] if line.endswith("\r\n") else line[:-1] if line.endswith("\n") else line


def numbered(text: str, start: int = 1, end: int | None = None) -> tuple[str, int, int, int]:
    """(body, start, end, total): lines `start..end` as `n: line`, clipped to the file."""
    lines = [unended(line) for line in physical(text)]
    total = len(lines)
    start = max(start, 1)
    end = min(end, total) if end is not None else total
    body = "\n".join(f"{i}: {line}" for i, line in enumerate(lines[start - 1 : end], start))
    return body, start, end, total


def reend(before: str, after: str) -> str:
    """`after`, matched and edited with `\\n` endings, with each line's ending as `before` had it.

    An unchanged line keeps its own ending, a changed line the ending of the line it replaced, and
    a new line the ending of the line before it (the file's first line's, for a new first line). A
    file with mixed endings stays mixed.
    """
    old = physical(before)
    bodies = [unended(line) for line in old]
    ends = [line[len(body) :] for line, body in zip(old, bodies, strict=True)]
    new = after.split("\n")
    final = new[-1] == ""  # the text ends with a newline
    if final:
        new.pop()
    default = ends[0] if ends and ends[0] else "\n"
    out: list[str] = []
    last = default
    matcher = difflib.SequenceMatcher(None, bodies, new, autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            for k in range(i1, i2):
                last = ends[k] or last
                out.append(bodies[k] + (ends[k] or last))
        elif op == "replace":
            for n, k in enumerate(range(j1, j2)):
                last = ends[i1 + min(n, i2 - i1 - 1)] or last
                out.append(new[k] + last)
        elif op == "insert":
            for k in range(j1, j2):
                out.append(new[k] + last)
    if (
        not final
    ):  # its last line has no ending, so it drops the one given it, never a CR of its own
        out[-1] = new[-1]
    return "".join(out)


def replace_once(text: str, old: str, new: str) -> str:
    """`text` with its one occurrence of `old` replaced; ValueError names the count otherwise."""
    n = text.count(old)
    if n != 1:
        raise ValueError(
            f"`old` occurs {n} times; it must occur exactly once (widen it with a line around)"
        )
    return text.replace(old, new, 1)


def _as_tree(tree: Tree | str | os.PathLike[str]) -> Tree:
    return LocalTree(tree) if isinstance(tree, (str, os.PathLike)) else tree


def file_handlers(tree: Tree | str | os.PathLike[str]) -> tuple[Handler, Handler]:
    """`read` and `list_dir` over `tree`, for an actor to register: a directory on this machine (a
    `LocalTree` of it, nothing outside it) or any `Tree`. Both only read."""
    files = _as_tree(tree)

    async def read(req: Read, ctx: Context) -> str:
        return await files.read(req.path)

    async def list_dir(req: ListDir, ctx: Context) -> list[str]:
        return await files.list_dir(req.path)

    return Handler(Read, read, effect="read"), Handler(ListDir, list_dir, effect="read")


def code_handlers(tree: Tree | str | os.PathLike[str]) -> tuple[Handler, Handler, Handler]:
    """`read_lines`, `search` and `edit` over `tree`, for an actor to register: a directory on this
    machine (a `LocalTree` of it, nothing outside it) or any `Tree`.

    `read_lines` and `search` only read; `edit` writes. An edit reads the file, replaces its text
    and writes it back, so two edits through the same handlers run one after the other.
    """
    code = _as_tree(tree)
    edits = asyncio.Lock()

    async def read_lines(req: ReadLines, ctx: Context) -> str:
        body, start, end, total = numbered(await code.read(req.path), req.start, req.end)
        if total == 0:  # numbered's (1, 0, 0) names no line; say what the file is instead
            return f"{req.path} is empty"
        return f"{req.path} lines {start}-{end} of {total}\n{body}"

    async def search(req: Search, ctx: Context) -> str:
        out = await code.search(req.pattern, req.path, req.include)
        return out if out.strip() else "(no matches)"

    async def edit(req: Edit, ctx: Context) -> str:
        new = req.new.replace("\r\n", "\n")  # a CRLF here is a line end, written as the file's own
        async with edits:
            before = await code.read(req.path)
            crlf = (
                "\r\n" in before
            )  # matched as read_lines shows it, written with each line's ending
            after = replace_once(before.replace("\r\n", "\n") if crlf else before, req.old, new)
            await code.write(req.path, reend(before, after) if crlf else after)
        return f"edited {req.path}: {before.count(chr(10))} -> {after.count(chr(10))} lines"

    return (
        Handler(ReadLines, read_lines, effect="read"),
        Handler(Search, search, effect="read"),
        Handler(Edit, edit, effect="write"),
    )
