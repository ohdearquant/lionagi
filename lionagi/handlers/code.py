"""The coding tools over a tree (lionagi ADR-0157 D13): a file whole or by line
number, a directory's names, a search, an edit that lands where its text occurs once or, when
asked to, everywhere it occurs, and a file written whole.

They work through a `Tree`. `LocalTree` is a directory on this machine, so an edit or a write changes it;
a tree held somewhere else implements the same four calls. Nothing is registered by importing this
module: `builtin` registers the ones an application names.

What a tool hands back is bounded whatever the tree holds: `read`, `read_lines` and `search` return
at most `SHOWN` characters and say what they left out, a `LocalTree` reads no file over `FILE_MAX`
bytes, and its search is stopped at `SEARCH_SECONDS`.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import os
import re
import secrets
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field

from lionagi.ln import _child
from lionagi.runtime.actor import Context, Handler

__all__ = (
    "FILE_MAX",
    "SEARCH_SECONDS",
    "SHOWN",
    "Edit",
    "ListDir",
    "LocalTree",
    "Read",
    "ReadLines",
    "Search",
    "Tree",
    "Write",
    "numbered",
    "reend",
    "replace_once",
)

SHOWN = 256 * 1024  # characters a read, a span or a search hands back at most
FILE_MAX = 16 * 1024 * 1024  # bytes of the largest file a LocalTree reads
SEARCH_SECONDS = 30.0  # a LocalTree's search is stopped after this
_ERR_KEPT = 64 * 1024  # bytes of a search's error stream kept for its message
_NOTE_ROOM = 1024  # past SHOWN, room for a tree's own line saying what its search cut

_PATH = "relative to the tree's root; an absolute path must lie inside the tree"


class Read(BaseModel):
    """Read a file whole, up to 262144 characters; a longer file is refused, and read_lines shows
    any span of it."""

    path: str = Field(description=_PATH)


class ListDir(BaseModel):
    """List a directory: its names, sorted, with / after each directory."""

    path: str = Field(default=".", description=_PATH)


class ReadLines(BaseModel):
    """A file by line number: `start` to `end` inclusive, numbered, with the file's length. For the
    span a search pointed at; a whole file is `read`. A span over 262144 characters is cut at its
    last whole line and says where."""

    path: str = Field(description=_PATH)
    start: int = Field(default=1, ge=1)
    end: int | None = Field(default=None, description="inclusive; the end of the file when omitted")


class Search(BaseModel):
    """Lines matching a regular expression under a path, as `file:line:text`; `(no matches)` when
    there are none. Matches past 262144 characters are cut and the result says so."""

    pattern: str = Field(description="a regular expression in rg / grep -E syntax")
    path: str = Field(default=".", description="a file or directory, " + _PATH)
    include: str | None = Field(
        default=None, description="a file glob to search within, e.g. `*.py`"
    )


class Edit(BaseModel):
    """Replace `old` with `new` in a file. `old` must occur exactly once, verbatim, so the edit lands
    where it was read; an `old` that occurs twice (overlapping counts) or not at all, or a `new` equal
    to it, is refused and the file untouched. With `replace_all` every `old` is replaced."""

    path: str = Field(description=_PATH)
    old: str = Field(min_length=1, description="the exact text to replace, as read_lines showed it")
    new: str = Field(
        description="what replaces it, its lines ended by \\n or \\r\\n; empty deletes"
    )
    replace_all: bool = Field(default=False, description="replace every `old`, not one alone")


class Write(BaseModel):
    """Write a file whole: a new one, with the directories it needs, or in place of one that is there,
    whose text is then gone. To change a part of a file use edit."""

    path: str = Field(description=_PATH)
    text: str = Field(description="all the file will hold, written as given")


class Tree(Protocol):
    """Where the code is. `write` replaces a file, or makes one that is not there, with its
    directories. `search` returns `file:line:text` lines, empty for no match, and raises on
    a bad pattern; `list_dir` returns names, sorted, with `/` after a directory."""

    async def read(self, path: str) -> str: ...
    async def write(self, path: str, text: str) -> None: ...
    async def search(self, pattern: str, path: str, include: str | None) -> str: ...
    async def list_dir(self, path: str) -> list[str]: ...


class LocalTree:
    """A directory on this machine, and nothing outside it.

    Every call resolves its path, symbolic links included, and refuses with PermissionError a path
    that leaves the directory: a `..`, an absolute path elsewhere, or a link that points out,
    whenever the link was made. A file is then opened from the root down, one directory at a time, and
    a link met there was put in after the check: it is an error and never followed. `search` names its
    path to another program, which opens it again, so for a search, and for every call on Windows, the
    directory is trusted not to be changed under it by anything but these tools. With a command tool registered on the same root, the tree is a
    convention for the file tools, not a boundary. An error names a file by the path the caller gave,
    never by where the directory sits on the host.

    `search` runs `rg` where it is installed, which skips what the tree's own `.gitignore` and
    `.ignore` files name and reads no ignore file above the tree or the user's global one, else
    `grep -rE`, which reads every file. Either one reads hidden files, skips `.git` and follows no
    link it meets on its walk. The pattern is given after `--`, so a pattern that starts with a dash
    is a pattern and never an option. A search that prints past `SHOWN` bytes is stopped there, and
    one that runs past `SEARCH_SECONDS` is stopped and fails.

    A file is read and written as UTF-8 with its own line endings, so an edit changes its span and
    nothing else. A write goes to a temporary file beside the target, which then replaces it, so a
    write that fails (text that cannot be encoded, a full disk, a kill) leaves the file as it was. A
    file that was there keeps its mode, and a new one has the mode this process gives its files.
    Only a regular file is read: a FIFO, a socket or a device is refused before anything waits on it.
    A hard link inside the tree to a file outside it is read as the tree's own file, and an edit
    replaces it in the tree without touching the file's other name.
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
        with _named(path):
            return await asyncio.to_thread(_read, self.root, target, path)

    async def write(self, path: str, text: str) -> None:
        target = self.inside(path)
        if path.endswith("/"):
            raise ValueError(f"{path} names a directory; give the file's name too")
        with _named(path):
            await asyncio.to_thread(_write, self.root, target, path, text)

    async def list_dir(self, path: str) -> list[str]:
        target = self.inside(path)
        with _named(path):
            return await asyncio.to_thread(_names, self.root, target)

    async def search(self, pattern: str, path: str, include: str | None) -> str:
        where = self.inside(path).relative_to(self.root).as_posix()
        if self.rg:
            argv = [
                self.rg,
                "--no-config",  # a config file named by the environment adds no option
                "--no-ignore-parent",  # an ignore file above the tree neither hides nor breaks it
                "--no-ignore-global",  # nor does the user's global one
                "-n",
                "--no-heading",
                "--color",
                "never",
                "--hidden",  # hidden files are part of the tree (.github/ci.yml); .git is not
                "--no-require-git",  # ignore files count in a directory that is not a repository
                "-H",  # a single file named as the path keeps its filename column
            ]
            if include:
                argv += ["-g", include]
            argv += ["-g", "!.git"]  # after the include: rg lets a later glob win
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
            env=_child.environment(),  # as a shell line is given it: none of this process's credentials
        )

        async def matches() -> tuple[bytes, bool]:
            kept, more = await _kept(proc.stdout, SHOWN, drain=False)
            if more and proc.returncode is None:
                proc.kill()  # nothing reads its output now, so it ends here
            return kept, more

        try:
            async with asyncio.timeout(SEARCH_SECONDS):
                (out, cut), (err, _) = await asyncio.gather(
                    matches(), _kept(proc.stderr, _ERR_KEPT, drain=True)
                )
                await proc.wait()
        except TimeoutError:
            if proc.returncode is None:
                proc.kill()
            raise TimeoutError(
                f"search ran past {SEARCH_SECONDS:g}s and was stopped; narrow the pattern or the path"
            ) from None
        except BaseException:  # a cancelled call leaves no search running
            if proc.returncode is None:
                proc.kill()
            raise
        # rg parses the ignore files above the tree to find its repository even under
        # --no-ignore-parent, and fails on one it cannot read: that file is not the tree's, so its
        # complaint (and the host's path in it) is dropped, and on its own it fails nothing
        complaints = err.decode("utf-8", "replace").strip().splitlines()
        kept = [line for line in complaints if not _above(line)]
        failed = proc.returncode > 1 and (bool(kept) or len(kept) == len(complaints))
        message = "\n".join(kept)
        if cut:
            out = out[: out.rfind(b"\n") + 1]  # whole lines only
        lines = out.decode("utf-8", "replace").split("\n")  # `.` prints `./x`
        found = "".join(line.removeprefix("./") + "\n" for line in lines if line)
        if cut:
            return (
                found
                + f"[search stopped at {SHOWN} bytes of matches; narrow the pattern or the path]\n"
            )
        if failed:  # 1 is "no matches" for both
            if not found:
                raise ValueError(message or f"search exited {proc.returncode}")
            # an unreadable file fails the search and leaves the matches it found
            return found + f"[search: {message or f'exited {proc.returncode}'}]\n"
        return found


_IGNORE_NAMES = frozenset({".gitignore", ".ignore", ".rgignore", "exclude"})


def _above(line: str) -> bool:
    """rg's complaint about an ignore file above the tree. The search path is relative, so rg names
    every path it walks inside the tree relative too; an absolute one is a parent's."""
    path, sep, _ = line.removeprefix("rg: ").partition(": ")
    return bool(sep) and Path(path).is_absolute() and Path(path).name in _IGNORE_NAMES


@contextlib.contextmanager
def _named(path: str):
    """An OSError raised inside names `path`, the caller's, in place of the host's absolute path."""
    try:
        yield
    except OSError as e:
        if e.errno is None or e.filename is None:
            raise
        e.filename, e.filename2 = path, None  # the host's paths leave the message
        raise


async def _kept(stream: asyncio.StreamReader, limit: int, *, drain: bool) -> tuple[bytes, bool]:
    """Up to `limit` bytes of `stream` and whether more came. Past the limit a drained stream is read
    to its end and the rest dropped, so its writer never blocks; an undrained one is left."""
    kept = bytearray()
    more = False
    while chunk := await stream.read(65536):
        room = limit - len(kept)
        if len(chunk) > room:
            kept += chunk[:room]
            more = True
            if not drain:
                break
        else:
            kept += chunk
    return bytes(kept), more


_NO_LINK = getattr(os, "O_NOFOLLOW", 0)
_BY_DESCRIPTOR = os.open in os.supports_dir_fd and bool(_NO_LINK)  # not on Windows
# opens a directory to reach what is in it, which takes no permission to list it: Linux's flag, then macOS's
_REACHED = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))


@contextlib.contextmanager
def _directory(root: Path, target: Path, *, make: bool = False) -> Iterator[tuple[str, int | None]]:
    """The directory `target`, resolved and inside `root`, held open: what to put before a name in it, and
    the descriptor to open the name from. Each directory on the way is opened from the one above and no
    link is followed, so what is opened is what was checked. With `make` the missing ones are made."""
    if not _BY_DESCRIPTOR:
        if make:
            target.mkdir(parents=True, exist_ok=True)
        yield f"{target}{os.sep}", None
        return
    flags = _REACHED | os.O_DIRECTORY | _NO_LINK
    at = os.open(root, flags)  # no link either: it was resolved when the tree was made
    try:
        for name in target.relative_to(root).parts:
            try:
                below = os.open(name, flags, dir_fd=at)
            except FileNotFoundError:
                if not make:
                    raise
                with contextlib.suppress(FileExistsError):  # another call made it meanwhile
                    os.mkdir(name, dir_fd=at)
                below = os.open(name, flags, dir_fd=at)
            os.close(at)
            at = below
        yield "", at
    finally:
        os.close(at)


def _read(root: Path, target: Path, path: str) -> str:
    if target == root:
        raise ValueError(f"{path} is not a regular file; the tools read files")
    with _directory(root, target.parent) as (before, at):
        # opened without waiting, so a FIFO with no writer answers at once and is refused below
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | _NO_LINK
        with os.fdopen(os.open(before + target.name, flags, dir_fd=at), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError(f"{path} is not a regular file; the tools read files")
            data = f.read(FILE_MAX + 1)
    if len(data) > FILE_MAX:
        raise ValueError(f"{path} is over {FILE_MAX} bytes; the tools read files up to that size")
    return data.decode("utf-8")  # newline untranslated, as the file has it


def _write(root: Path, target: Path, path: str, text: str) -> None:
    # text that cannot be encoded fails here, before any file is touched
    data = text.encode("utf-8")
    if target == root:
        raise ValueError(f"{path} is not a regular file; the tools write files")
    with _directory(root, target.parent, make=True) as (before, at):
        name = before + target.name
        try:
            found = os.stat(name, dir_fd=at, follow_symlinks=False).st_mode
        except FileNotFoundError:
            found = None
        if found is not None and not stat.S_ISREG(found):
            raise ValueError(f"{path} is not a regular file; the tools write files")
        mode = 0o666 if found is None else stat.S_IMODE(found)
        temp = f"{before}.{target.name}.{secrets.token_hex(4)}.tmp"
        # opened with the mode it will have, less the umask, so its text is never open to more readers
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode & 0o666, dir_fd=at)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
                if found is not None and hasattr(os, "fchmod"):
                    os.fchmod(f.fileno(), mode)
            os.replace(temp, name, src_dir_fd=at, dst_dir_fd=at)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=at)
            raise


def _names(root: Path, target: Path) -> list[str]:
    with _directory(root, target) as (before, at):
        listed = before if at is None else os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=at)
        try:
            with os.scandir(listed) as found:
                return sorted(entry.name + ("/" if entry.is_dir() else "") for entry in found)
        finally:
            if at is not None:
                os.close(listed)


def _physical(text: str) -> list[str]:
    """`text` as the lines an editor shows, each with its own ending. A line ends at `\\n` only, so
    U+2028 or NEL inside one is text: `str.splitlines` would break the line there, and the numbering
    and the ending each line keeps would disagree with what an edit matches against."""
    return [line for line in re.split(r"(?<=\n)", text) if line]


def _unended(line: str) -> str:
    """A physical line without its ending, which is one CRLF, else one LF, else none. A CR anywhere
    else, the last line's final one included, is text: read as it is and kept by an edit."""
    return line[:-2] if line.endswith("\r\n") else line[:-1] if line.endswith("\n") else line


def numbered(text: str, start: int = 1, end: int | None = None) -> tuple[str, int, int, int]:
    """(body, start, end, total): lines `start..end` as `n: line`, clipped to the file."""
    lines = [_unended(line) for line in _physical(text)]
    total = len(lines)
    start = max(start, 1)
    end = min(end, total) if end is not None else total
    body = "\n".join(f"{i}: {line}" for i, line in enumerate(lines[start - 1 : end], start))
    return body, start, end, total


def reend(before: str, after: str, above: str = "") -> str:
    """`after`, matched and edited with `\\n` endings, with each line's ending as `before` had it.

    An unchanged line keeps its own ending, a changed line the ending of the line it replaced, and
    a new line the ending of the line before it. A new first line takes `above`, the ending of the
    line over the text, or with none given the text's first ending. A file with mixed endings stays
    mixed. Lines are paired by a diff, whose time can grow with the square of their number and which
    may pair a line with an equal one that ends otherwise: an edit passes only the lines it touches.
    """
    old = _physical(before)
    bodies = [_unended(line) for line in old]
    ends = [line[len(body) :] for line, body in zip(old, bodies, strict=True)]
    new = after.split("\n")
    final = new[-1] == ""  # the text ends with a newline
    if final:
        new.pop()
    default = above or (ends[0] if ends and ends[0] else "\n")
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
    """`text` with its one occurrence of `old` replaced; ValueError names the count otherwise.
    Occurrences are counted where they overlap too: `}\\n}` starts twice in `}\\n}\\n}`."""
    starts = []
    at = text.find(old)
    while at >= 0:
        starts.append(at)
        at = text.find(old, at + 1)
    if len(starts) != 1:
        raise ValueError(
            f"`old` occurs {len(starts)} times; it must occur exactly once (widen it with a line around"
            ", or set replace_all to replace each)"
        )
    return text[: starts[0]] + new + text[starts[0] + len(old) :]


def _edited(before: str, old: str, new: str) -> str:
    """`before` with its one occurrence of `old`, matched as `read_lines` shows the file, replaced.
    Only the lines the occurrence touches are given endings anew; every other line is kept as is."""
    flat = before.replace("\r\n", "\n")
    after = replace_once(flat, old, new)
    if flat == before:
        return after
    at = flat.index(old)
    first, stop = flat.count("\n", 0, at), flat.count("\n", 0, at + len(old))
    end = at + len(new)  # where the replacement ends, in `after`
    # Whole lines replaced by whole lines, or by nothing, leave the line under them as it was.
    # Anything else changes the line the occurrence ends in, so that line is rewritten too.
    if not (old.endswith("\n") and (end == 0 or after[end - 1] == "\n")):
        stop += 1  # the occurrence ends inside this line, or the replacement joins it
    lines = _physical(before)
    head, touched, tail = lines[:first], lines[first:stop], lines[stop:]
    start = flat.rfind("\n", 0, at) + 1  # where the touched lines start, in `flat` and in `after`
    rest = sum(len(_unended(line)) + line.endswith("\n") for line in tail)
    above = head[-1][len(_unended(head[-1])) :] if head else ""
    middle = reend("".join(touched), after[start : len(after) - rest], above)
    return "".join([*head, middle, *tail])


def _edited_everywhere(before: str, old: str, new: str) -> tuple[str, int]:
    """`before` with each `old` replaced, from the first on, and how many there were. `old` is matched as
    `read_lines` shows the file. A new line ends as the text it is part of did, or as the line it is in."""

    def put(found: re.Match[str]) -> str:
        end = before.find("\n", found.start())
        if end < 0:  # on the last line, which has no ending: as the line above it
            end = before.rfind("\n")
        return new.replace("\n", "\r\n") if end > 0 and before[end - 1] == "\r" else new

    pattern = re.escape(old).replace("\\\n", "\r?\n")
    if old.endswith("\r"):  # a CR that is text, not half of a line's ending
        pattern += "(?!\n)"
    after, count = re.subn(pattern, put, before)
    if not count:
        raise ValueError("`old` occurs 0 times")
    return after, count


def _shown(text: str, what: str) -> str:
    """`text` when it fits in `SHOWN` characters, else refused naming `what` to use instead."""
    if len(text) > SHOWN:
        raise ValueError(f"{what} is {len(text)} characters, over {SHOWN}; read_lines shows a span")
    return text


def _as_tree(tree: Tree | str | os.PathLike[str]) -> Tree:
    return LocalTree(tree) if isinstance(tree, (str, os.PathLike)) else tree


def _handlers(code: Tree) -> dict[str, Handler]:
    """Each tool over `code`, by name. `edit` and `write` write and every other one only reads. An edit
    reads the file, replaces its text and writes it back, so what is written here is written one call
    after the other."""
    edits = asyncio.Lock()

    async def read(req: Read, ctx: Context) -> str:
        return _shown(await code.read(req.path), req.path)

    async def list_dir(req: ListDir, ctx: Context) -> list[str]:
        return await code.list_dir(req.path)

    async def read_lines(req: ReadLines, ctx: Context) -> str:
        if req.end is not None and req.end < req.start:
            raise ValueError(
                f"the span ends at line {req.end}, before its start at line {req.start}"
            )
        text = await code.read(req.path)
        body, start, end, total = await asyncio.to_thread(numbered, text, req.start, req.end)
        if total == 0:  # numbered's (1, 0, 0) names no line; say what the file is instead
            return f"{req.path} is empty"
        if start > total:
            return f"{req.path} has {total} lines; there is no line {start}"
        if len(body) > SHOWN:
            at = body.rfind("\n", 0, SHOWN)
            if at < 0:  # its first line alone is over the bound
                return (
                    f"{req.path} lines {start}-{start} of {total}\n{body[:SHOWN]}\n"
                    f"[line {start} cut at {SHOWN} characters]"
                )
            body = body[:at]  # the last whole line inside the bound
            last = start + body.count("\n")
            return (
                f"{req.path} lines {start}-{last} of {total}\n{body}\n"
                f"[cut after line {last}: the span is over {SHOWN} characters]"
            )
        return f"{req.path} lines {start}-{end} of {total}\n{body}"

    async def search(req: Search, ctx: Context) -> str:
        out = await code.search(req.pattern, req.path, req.include)
        if len(out) > SHOWN + _NOTE_ROOM:  # a tree of another make may return more
            out = out[: out.rfind("\n", 0, SHOWN) + 1] + f"[search cut at {SHOWN} characters]\n"
        return out if out.strip() else "(no matches)"

    async def edit(req: Edit, ctx: Context) -> str:
        new = req.new.replace("\r\n", "\n")  # a CRLF here is a line end, written as the file's own
        if new == req.old.replace("\r\n", "\n"):  # as they are matched and written
            raise ValueError("`old` and `new` are the same text; the edit would change nothing")
        async with edits:
            before = await code.read(req.path)
            where = ""
            if req.replace_all:
                after, count = await asyncio.to_thread(_edited_everywhere, before, req.old, new)
                where = f" in {count} place{'s' * (count > 1)}"
            else:
                after = await asyncio.to_thread(_edited, before, req.old, new)
            await code.write(req.path, after)
        lines = f"{before.count(chr(10))} -> {after.count(chr(10))} lines"
        return f"edited {req.path}{where}: {lines}"

    async def write(req: Write, ctx: Context) -> str:
        async with edits:
            await code.write(req.path, req.text)
        return f"wrote {req.path}: {len(_physical(req.text))} lines"

    made = (
        Handler(Read, read, effect="read"),
        Handler(ListDir, list_dir, effect="read"),
        Handler(ReadLines, read_lines, effect="read"),
        Handler(Search, search, effect="read"),
        Handler(Edit, edit, effect="write"),
        Handler(Write, write, effect="write"),
    )
    return {h.name: h for h in made}
