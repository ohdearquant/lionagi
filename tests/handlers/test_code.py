"""The coding tools over a local tree: numbered spans, a search that reports no match and never reads
its pattern as an option, an edit that lands only where `old` is unique, and a tree that nothing
reaches out of, a link made after it included."""

import asyncio
import importlib
import itertools
import os
import shutil
import stat
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from lionagi.handlers import BUILTIN, LocalTree, builtin
from lionagi.handlers.code import Edit, numbered, reend, replace_once
from lionagi.runtime import Actor, InMemoryRunStore, Kind, Message, Profile, RunRequest
from lionagi.runtime.actor import DEFAULT_HANDLERS, Handler

c = importlib.import_module("lionagi.handlers.code")

CODE = BUILTIN  # the tools over the tree


@pytest.fixture(params=["rg", "grep"])
def engine(request) -> str:
    """Which search program a test's tree runs: rg where it is installed, and grep always."""
    if request.param == "rg" and shutil.which("rg") is None:
        pytest.skip("rg is not installed")
    return request.param


def scripted(*turns: str):
    it = iter(turns)

    async def backend(messages: list[Message]) -> str:
        return next(it)

    return backend


def local(root: Path, engine: str = "grep") -> LocalTree:
    t = LocalTree(root)
    if engine == "grep":
        t.rg = None
    return t


def sample(root: Path) -> None:
    (root / "pkg").mkdir()
    (root / "pkg" / "m.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return f() + 1\n")
    (root / "notes.txt").write_text("f is one\n")


def results(store, tree, *turns: str) -> dict:
    """The results of a scripted run with every tool over `tree`, by alias."""
    actor = Actor("c", store=store)
    names = builtin(actor, tree, enable=CODE) | {h.name for h in DEFAULT_HANDLERS}
    profile = Profile(name="c", specs=frozenset(names), system="x")
    run = asyncio.run(
        actor.run(profile, RunRequest(inputs=("go",), max_turns=len(turns)), scripted(*turns))
    )
    return {e.alias: e.content for e in run.record if e.kind is Kind.RESULT}


def test_every_tool_is_named_for_its_spec_and_only_edit_and_write_write(tmp_path, store):
    actor = Actor("c", store=store)
    assert builtin(actor, tmp_path, enable=CODE) == frozenset(CODE)
    assert {name: actor.handlers[name].effect for name in CODE} == {
        "read_lines": "read",
        "search": "read",
        "edit": "write",
        "write": "write",
        "read": "read",
        "list_dir": "read",
    }


def test_numbered_and_replace_once_are_exact():
    body, start, end, total = numbered("a\nb\nc\nd\n", 2, 9)
    assert (body, start, end, total) == ("2: b\n3: c\n4: d", 2, 4, 4)
    assert replace_once("x = 1\ny = 1\n", "y = 1", "y = 2") == "x = 1\ny = 2\n"
    with pytest.raises(ValueError, match="occurs 2 times"):
        replace_once("x = 1\ny = 1\n", "= 1", "= 2")
    with pytest.raises(ValueError, match="occurs 0 times"):
        replace_once("x = 1\n", "z", "")
    # `}\n}` starts at two places in three closing braces: counted apart, they would read as one
    with pytest.raises(ValueError, match="occurs 2 times"):
        replace_once("}\n}\n}", "}\n}", "X")


def test_read_lines_search_and_edit_over_a_tree(tmp_path, store, engine):
    sample(tmp_path)
    r = results(
        store,
        local(tmp_path, engine),
        '<lact r1>read_lines(path="pkg/m.py", start=5, end=99)</lact>'
        '<lact s1>search(pattern="return f", path=".")</lact>'
        '<lact s2>search(pattern="def f", include="*.txt")</lact>'
        '<lact s3>search(pattern="[unclosed", path=".")</lact>',
        '<lact e1>edit(path="pkg/m.py", old="return 1\\n", new="return 2\\n")</lact>'
        '<lact e2>edit(path="pkg/m.py", old="return f() + 1", new="return f() + 2")</lact>'
        '<lact e3>edit(path="pkg/m.py", old="return", new="yield")</lact>',
        "done",
    )
    assert r["r1"].value == "pkg/m.py lines 5-6 of 6\n5: def g():\n6:     return f() + 1"
    assert r["s1"].value.splitlines() == ["pkg/m.py:6:    return f() + 1"]
    assert r["s2"].value == "(no matches)"
    # rg says "unclosed character class", GNU grep "Unmatched [", BSD grep "brackets ([ ]) not balanced"
    assert r["s3"].ok is False and any(
        w in r["s3"].error.lower() for w in ("unclosed", "unmatched", "balanced")
    )
    assert r["e1"].ok and r["e2"].ok  # two edits of one file in one turn: both land
    assert r["e3"].ok is False and "occurs 2 times" in r["e3"].error
    assert (tmp_path / "pkg" / "m.py").read_text() == (
        "def f():\n    return 2\n\n\ndef g():\n    return f() + 2\n"
    )


def test_read_and_list_dir_over_a_tree(tmp_path, store):
    sample(tmp_path)
    (tmp_path / ".hidden").write_text("h\n")
    r = results(
        store,
        tmp_path,
        '<lact r>read(path="notes.txt")</lact><lact l1>list_dir()</lact>'
        '<lact l2>list_dir(path="pkg")</lact><lact l3>list_dir(path="..")</lact>',
        "done",
    )
    assert r["r"].value == "f is one\n"
    assert r["l1"].value == [".hidden", "notes.txt", "pkg/"]
    assert r["l2"].value == ["m.py"]
    assert r["l3"].ok is False and "outside the tree" in r["l3"].error


def test_a_pattern_that_starts_with_a_dash_is_searched_for_and_never_read_as_an_option(
    tmp_path, store, engine
):
    (tmp_path / "cli.py").write_text('flags = ["--verbose", "-x"]\n')
    r = results(
        store,
        local(tmp_path, engine),
        '<lact a>search(pattern="--verbose")</lact>'
        '<lact b>search(pattern="-x")</lact>'
        '<lact c>search(pattern="--version")</lact>'
        '<lact d>search(pattern="--files", path="cli.py")</lact>',
        "done",
    )
    assert r["a"].value.splitlines() == ['cli.py:1:flags = ["--verbose", "-x"]']
    assert r["b"].value.splitlines() == ['cli.py:1:flags = ["--verbose", "-x"]']
    # as options these would print the program's version and its file list, and exit 0
    assert r["c"].value == "(no matches)"
    assert r["d"].value == "(no matches)"


def test_search_over_a_single_file_still_prints_the_filename(tmp_path, store, engine):
    sample(tmp_path)
    r = results(
        store,
        local(tmp_path, engine),
        '<lact s>search(pattern="return f", path="pkg/m.py")</lact>',
        "done",
    )
    assert r["s"].value.splitlines() == ["pkg/m.py:6:    return f() + 1"]


def test_search_reaches_hidden_files_but_never_the_git_directory(tmp_path, store, engine):
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "ci.yml").write_text("needle: 1\n")
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "HEAD").write_text("needle\n")
    r = results(
        store, local(tmp_path, engine), '<lact s>search(pattern="needle", path=".")</lact>', "done"
    )
    assert r["s"].value.splitlines() == [".github/ci.yml:1:needle: 1"]


def test_rg_skips_what_an_ignore_file_names_in_a_tree_that_is_not_a_repository(tmp_path, store):
    if shutil.which("rg") is None:
        pytest.skip("rg is not installed")
    (tmp_path / ".gitignore").write_text("build/\n")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "m.py").write_text("needle = 1\n")
    (tmp_path / "m.py").write_text("needle = 2\n")
    r = results(store, local(tmp_path, "rg"), '<lact s>search(pattern="needle")</lact>', "done")
    assert r["s"].value.splitlines() == ["m.py:1:needle = 2"]


def test_read_lines_on_an_empty_file_says_so(tmp_path, store):
    (tmp_path / "empty.py").write_text("")
    r = results(store, tmp_path, '<lact r>read_lines(path="empty.py")</lact>', "done")
    assert r["r"].ok and r["r"].value == "empty.py is empty"


def test_an_edit_keeps_a_crlf_files_other_bytes(tmp_path, store):
    (tmp_path / "win.txt").write_bytes(b"a = 1\r\nb = 1\r\nc = 1\r\n")
    r = results(
        store, tmp_path, '<lact e>edit(path="win.txt", old="b = 1", new="b = 2")</lact>', "done"
    )
    assert r["e"].ok, r["e"].error
    assert (tmp_path / "win.txt").read_bytes() == b"a = 1\r\nb = 2\r\nc = 1\r\n"


def test_an_edit_keeps_each_line_of_a_mixed_endings_file(tmp_path, store):
    (tmp_path / "mixed.txt").write_bytes(b"a = 1\r\nb = 1\nc = 1\r\nd = 1")
    r = results(
        store,
        tmp_path,
        '<lact e>edit(path="mixed.txt", old="c = 1", new="c = 2\\nc2 = 3")</lact>',
        "done",
    )
    assert r["e"].ok, r["e"].error
    assert (tmp_path / "mixed.txt").read_bytes() == b"a = 1\r\nb = 1\nc = 2\r\nc2 = 3\r\nd = 1"
    assert reend("x\r\ny\n", "x\ny\nz\n") == "x\r\ny\nz\n"
    assert reend("x\r\n", "w\nx\n") == "w\r\nx\r\n"


def test_an_edit_leaves_a_bare_carriage_return_where_it_was(tmp_path, store):
    (tmp_path / "one.txt").write_bytes(b"a\r\nb\r")
    (tmp_path / "two.txt").write_bytes(b"x\r\r\ny\r\n")
    r = results(
        store,
        tmp_path,
        '<lact e1>edit(path="one.txt", old="a", new="A")</lact>'
        '<lact e2>edit(path="two.txt", old="y", new="Y")</lact>',
        "done",
    )
    assert r["e1"].ok and r["e2"].ok, (r["e1"].error, r["e2"].error)
    written = ((tmp_path / "one.txt").read_bytes(), (tmp_path / "two.txt").read_bytes())
    assert written == (b"A\r\nb\r", b"x\r\r\nY\r\n")


def test_read_lines_shows_a_bare_carriage_return_as_text(tmp_path, store):
    (tmp_path / "one.txt").write_bytes(b"a\r\nb\r")
    (tmp_path / "two.txt").write_bytes(b"x\r\r\ny\r\n")
    r = results(
        store,
        tmp_path,
        '<lact r1>read_lines(path="one.txt")</lact><lact r2>read_lines(path="two.txt")</lact>',
        "done",
    )
    assert r["r1"].value == "one.txt lines 1-2 of 2\n1: a\n2: b\r"
    assert r["r2"].value == "two.txt lines 1-2 of 2\n1: x\r\n2: y"


def _edit(root: Path):
    actor = Actor("e", store=InMemoryRunStore())
    builtin(actor, root, enable=["edit"])
    return actor.handlers["edit"].fn


@pytest.mark.parametrize(
    ("file", "new", "want"),
    [
        (b"a\r\nb\r\n", "B\r\nC", b"a\r\nB\r\nC\r\n"),
        (b"a\r\nb\r\n", "B\nC", b"a\r\nB\r\nC\r\n"),
        (b"a\r\nb\r\n", "B\rC", b"a\r\nB\rC\r\n"),
        (b"a\r\nb\r\n", "B\r\r\nC", b"a\r\nB\r\r\nC\r\n"),
        (b"a\nb\n", "B\r\nC", b"a\nB\nC\n"),
        (b"a\nb\n", "B\nC", b"a\nB\nC\n"),
        (b"a\nb\n", "B\rC", b"a\nB\rC\n"),
        (b"a\r\nb\nc\r\n", "B\r\nC", b"a\r\nB\nC\nc\r\n"),
        (b"a\r\nb", "B\r\nC", b"a\r\nB\r\nC"),
    ],
    ids=[
        "crlf-file-crlf-new",
        "crlf-file-lf-new",
        "crlf-file-bare-cr-new",
        "crlf-file-bare-cr-then-crlf-new",
        "lf-file-crlf-new",
        "lf-file-lf-new",
        "lf-file-bare-cr-new",
        "mixed-file-crlf-new",
        "unterminated-last-line-crlf-new",
    ],
)
def test_an_edit_reads_each_crlf_of_the_replacement_as_a_line_end(tmp_path, file, new, want):
    # a CRLF in the replacement is one line end, a bare CR in it stays text, and every new line takes
    # the ending of the line before it
    (tmp_path / "f.txt").write_bytes(file)
    asyncio.run(_edit(tmp_path)(Edit(path="f.txt", old="b", new=new), None))
    assert (tmp_path / "f.txt").read_bytes() == want


def test_an_edit_of_a_small_corpus_matches_the_read_and_changes_no_other_line(tmp_path):
    # every string of length 0..6 over a, CR and LF holding a CRLF: the file as read_lines shows it is
    # what an edit matches, an edit of it to itself is refused and leaves the bytes, and in a file whose LFs all
    # follow a CR an edit of one line leaves every other line byte-identical (with mixed endings the
    # diff may pair an untouched line with an equal line ending otherwise, so those take only the
    # first). The replacement is spelled with CRLF line ends, and with LF ones where no row ends in a
    # CR of its own: an LF after a CR in the replacement is a CRLF, a line end, and the CR is not kept.
    edit, f = _edit(tmp_path), tmp_path / "f.txt"

    async def corpus() -> int:
        edits = 0
        strings = itertools.chain.from_iterable(
            itertools.product("a\r\n", repeat=n) for n in range(7)
        )
        for chars in strings:
            text = "".join(chars)
            if "\r\n" not in text:
                continue
            shown = [row.partition(": ")[2] for row in numbered(text)[0].split("\n")]
            tail = "\n" if text.endswith("\n") else ""
            read = "\n".join(shown) + tail
            f.write_bytes(text.encode())
            spelled = Edit(path="f.txt", old=read, new=text)  # as the file spells it
            if text.replace("\r\n", "\n") == read.replace("\r\n", "\n"):  # one text, as matched
                with pytest.raises(ValueError, match="same text"):
                    await edit(spelled, None)
            else:
                await edit(spelled, None)
            assert f.read_bytes().decode() == text, repr(text)
            edits += 1
            if text.count("\n") != text.count("\r\n"):
                continue
            lines = text.split("\n")
            for i in range(len(shown)):
                want = [*lines[:i], "Z\r" if i < len(lines) - 1 else "Z", *lines[i + 1 :]]
                for end in ("\r\n", "\n"):
                    new = end.join([*shown[:i], "Z", *shown[i + 1 :]]) + (end if tail else "")
                    if end == "\n" and "\r\n" in new:
                        continue
                    f.write_bytes(text.encode())
                    await edit(Edit(path="f.txt", old=read, new=new), None)
                    assert f.read_bytes().decode().split("\n") == want, (repr(text), i, end)
                    edits += 1
        return edits

    # every string once, then each line of the 161 CRLF-only ones with a CRLF replacement and, in 254
    # of those lines, with an LF one
    assert asyncio.run(corpus()) == 484 + 306 + 254


def test_an_edit_leaves_every_line_it_does_not_touch_as_it_was_in_a_mixed_file():
    # every file of 1..4 lines over two texts and both endings, its last line ended or not, and every
    # edit of a span that occurs once in it: a whole-file diff paired an untouched line with an equal
    # one that ends otherwise and rewrote its ending
    edits = 0
    rows = [body + end for body in "ab" for end in ("\n", "\r\n")]
    for n in range(1, 5):
        for lines in itertools.product(rows, repeat=n):
            for before in ("".join(lines), "".join(lines).rstrip("\r\n")):
                flat = before.replace("\r\n", "\n")
                kept = before.split("\n")
                for i, j in itertools.combinations(range(len(flat) + 1), 2):
                    if flat.find(flat[i:j]) != i or flat.find(flat[i:j], i + 1) >= 0:
                        continue
                    first, last = flat.count("\n", 0, i), flat.count("\n", 0, j)
                    for new in ("", "a", "b\na", "c\n"):
                        got = c._edited(before, flat[i:j], new)
                        assert got.replace("\r\n", "\n") == flat[:i] + new + flat[j:]
                        now = got.split("\n")
                        # the line the span ends in is touched, unless the span ends with the line
                        # before it and the replacement leaves it a line of its own
                        own = flat[j - 1] == "\n" and (flat[:i] + new)[-1:] in ("", "\n")
                        under = kept[last if own else last + 1 :]
                        assert now[:first] == kept[:first], (before, flat[i:j], new)
                        assert now[len(now) - len(under) :] == under, (before, flat[i:j], new)
                        edits += 1
    assert edits > 10_000


def test_a_new_line_under_an_untouched_one_takes_that_lines_ending():
    assert c._edited("x\r\ny\n", "y", "w\ny") == "x\r\nw\r\ny\n"


def test_a_replaced_whole_line_leaves_the_ending_of_the_line_under_it():
    assert c._edited("b\r\na\r\na\n", "b\na\n", "") == "a\n"
    assert c._edited("b\r\na\n", "b\n", "a\n") == "a\r\na\n"
    # a replacement that joins the line under it changes both: one line, ended as the first it replaced
    assert c._edited("b\r\na\n", "b\n", "c") == "ca\r\n"


def test_an_edit_diffs_only_the_lines_it_touches(tmp_path, monkeypatch):
    # a diff of the whole file took time in the square of its lines: 4 s for 8000 equal ones
    seen = []

    class Counted(c.difflib.SequenceMatcher):
        def __init__(self, junk, a, b, autojunk):
            seen.append((len(a), len(b)))
            super().__init__(junk, a, b, autojunk=autojunk)

    monkeypatch.setattr(c.difflib, "SequenceMatcher", Counted)
    (tmp_path / "f.txt").write_bytes(b"x\r\n" * 500 + b"here\r\n" + b"x\r\n" * 500)
    asyncio.run(_edit(tmp_path)(Edit(path="f.txt", old="here", new="one\ntwo"), None))
    assert seen == [(1, 2)]
    want = b"x\r\n" * 500 + b"one\r\ntwo\r\n" + b"x\r\n" * 500
    assert (tmp_path / "f.txt").read_bytes() == want


def test_an_edit_keeps_the_ending_of_a_line_holding_a_unicode_separator():
    # numbering at U+2028 (str.splitlines) while the edit matched at LF read the line before the
    # edited one as two, and gave it back the LF of the edit side
    before = "left\u2028right\r\ntarget = 1\r\n"
    assert numbered(before)[3] == 2 and numbered(before)[0] == "1: left\u2028right\n2: target = 1"
    after = replace_once(before.replace("\r\n", "\n"), "target = 1", "target = 2")
    assert reend(before, after) == "left\u2028right\r\ntarget = 2\r\n"
    assert reend("a\x85b\r\nc\n", "a\x85b\nC\n") == "a\x85b\r\nC\n"  # NEL likewise


def _outside(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A file and a directory outside a tree's root, and the root."""
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "deep.py").write_text("secret = 2\n")
    root = tmp_path / "root"
    root.mkdir()
    (root / "in.py").write_text("x = 1\n")
    return outside, elsewhere, root


def test_the_local_tree_refuses_paths_that_leave_it(tmp_path):
    outside, elsewhere, root = _outside(tmp_path)
    (root / "link.py").symlink_to(outside)
    t = LocalTree(root)
    assert asyncio.run(t.read("in.py")) == "x = 1\n"
    assert asyncio.run(t.read(str(root / "in.py"))) == "x = 1\n"  # absolute inside the tree is fine
    for path in ("../outside.py", str(outside), "link.py"):
        with pytest.raises(PermissionError, match="outside"):
            asyncio.run(t.read(path))
        with pytest.raises(PermissionError, match="outside"):
            asyncio.run(t.write(path, "changed\n"))
    for call in (t.search("secret", "..", None), t.list_dir("..")):
        with pytest.raises(PermissionError, match="outside"):
            asyncio.run(call)
    assert outside.read_text() == "secret = 1\n"


def test_a_link_out_made_after_the_tree_is_built_is_refused_by_every_tool(tmp_path, store, engine):
    outside, elsewhere, root = _outside(tmp_path)
    tree = local(root, engine)
    actor = Actor("c", store=store)
    names = builtin(actor, tree, enable=BUILTIN)  # registered before any link exists
    names |= {h.name for h in DEFAULT_HANDLERS}
    (root / "late.py").symlink_to(outside)
    (root / "late_dir").symlink_to(elsewhere, target_is_directory=True)
    run = asyncio.run(
        actor.run(
            Profile(name="c", specs=frozenset(names), system="x"),
            RunRequest(inputs=("go",), max_turns=2),
            scripted(
                '<lact r>read(path="late.py")</lact>'
                '<lact rl>read_lines(path="late_dir/deep.py")</lact>'
                '<lact l>list_dir(path="late_dir")</lact>'
                '<lact s>search(pattern="secret", path="late_dir")</lact>'
                '<lact e>edit(path="late.py", old="secret = 1", new="secret = 3")</lact>'
                '<lact w>search(pattern="secret")</lact>',
                "done",
            ),
        )
    )
    r = {e.alias: e.content for e in run.record if e.kind is Kind.RESULT}
    for alias in ("r", "rl", "l", "s", "e"):
        assert r[alias].ok is False and "outside the tree" in r[alias].error, (alias, r[alias])
    # a search of the whole tree walks past both links: it follows none it meets
    assert r["w"].value == "(no matches)"
    assert outside.read_text() == "secret = 1\n"


def test_a_tree_is_a_directory_that_exists(tmp_path):
    with pytest.raises(NotADirectoryError):
        LocalTree(tmp_path / "missing")
    (tmp_path / "f").write_text("")
    with pytest.raises(NotADirectoryError):
        LocalTree(tmp_path / "f")


def test_a_tree_given_as_any_tree_object_is_used_as_it_is(store):
    class Memory:
        def __init__(self) -> None:
            self.files = {"a.py": "x = 1\n"}

        async def read(self, path: str) -> str:
            return self.files[path]

        async def write(self, path: str, text: str) -> None:
            self.files[path] = text

        async def search(self, pattern: str, path: str, include: str | None) -> str:
            return "".join(f"{p}:1:{t}" for p, t in self.files.items() if pattern in t)

        async def list_dir(self, path: str) -> list[str]:
            return sorted(self.files)

    memory = Memory()
    r = results(
        store,
        memory,
        '<lact e>edit(path="a.py", old="x = 1", new="x = 2")</lact>',
        '<lact s>search(pattern="x = 2")</lact><lact l>list_dir()</lact>',
        "done",
    )
    assert memory.files == {"a.py": "x = 2\n"}
    assert r["s"].value == "a.py:1:x = 2\n" and r["l"].value == ["a.py"]


def test_a_write_that_fails_leaves_the_file_as_it_was(tmp_path, store, monkeypatch):
    f = tmp_path / "a.py"
    f.write_bytes(b"x = 1\r\ny = 2\n")
    f.chmod(0o640)
    # a lone surrogate, which LNDL reads through its escape, cannot be written as UTF-8
    r = results(
        store, tmp_path, '<lact e>edit(path="a.py", old="x = 1", new="x = \\ud800")</lact>', "done"
    )
    assert r["e"].ok is False and f.read_bytes() == b"x = 1\r\ny = 2\n"

    def full(src, dst):  # the disk fills before the new text lands
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(c.os, "replace", full)
    r = results(
        store, tmp_path, '<lact e>edit(path="a.py", old="x = 1", new="x = 3")</lact>', "done"
    )
    monkeypatch.undo()
    assert r["e"].ok is False and f.read_bytes() == b"x = 1\r\ny = 2\n"
    assert [p.name for p in tmp_path.iterdir()] == ["a.py"]  # no temporary file is left
    r = results(
        store, tmp_path, '<lact e>edit(path="a.py", old="x = 1", new="x = 3")</lact>', "done"
    )
    assert r["e"].ok and f.read_bytes() == b"x = 3\r\ny = 2\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o640  # the file keeps its mode


@pytest.mark.parametrize(
    ("before", "old", "new", "after", "places"),
    [
        (b"a b a\na\n", "a", "c", b"c b c\nc\n", "3 places"),
        (b"a\n", "a", "", b"\n", "1 place"),
        (b"}\n}\n}\n", "}\n}", "x", b"x\n}\n", "1 place"),  # from the first on
        (b"a.b\r\nacb\r\na.b", "a.b", "x\ny", b"x\r\ny\r\nacb\r\nx\r\ny", "2 places"),
        (b"a\r\nb\r\na\nb\n", "a\nb\n", "c\n", b"c\r\nc\n", "2 places"),  # each as it was
        (b"a\r\nb\r\n", "\n", " ", b"a b ", "2 places"),  # no CR is left behind
        (b"a\\1\n", "a", "\\1", b"\\1\\1\n", "1 place"),  # text, not a pattern
    ],
)
def test_an_edit_with_replace_all_replaces_every_occurrence(
    tmp_path, before, old, new, after, places
):
    (tmp_path / "a.txt").write_bytes(before)
    edit = c._handlers(LocalTree(tmp_path))["edit"].fn
    said = asyncio.run(edit(Edit(path="a.txt", old=old, new=new, replace_all=True), None))
    assert (tmp_path / "a.txt").read_bytes() == after
    assert said.startswith(f"edited a.txt in {places}: ")


@pytest.mark.parametrize(("before", "old"), [(b"a\n", "b"), (b"a\r\n", "a\r")])
def test_replace_all_of_a_text_that_is_not_there_is_refused(tmp_path, before, old):
    (tmp_path / "a.txt").write_bytes(before)
    edit = c._handlers(LocalTree(tmp_path))["edit"].fn
    with pytest.raises(ValueError, match="occurs 0 times"):
        asyncio.run(edit(Edit(path="a.txt", old=old, new="x", replace_all=True), None))
    assert (tmp_path / "a.txt").read_bytes() == before


def test_an_edit_that_changes_nothing_is_refused(tmp_path, store):
    (tmp_path / "a.py").write_text("x = 1\n")
    r = results(
        store, tmp_path, '<lact e>edit(path="a.py", old="x = 1", new="x = 1")</lact>', "done"
    )
    assert r["e"].ok is False and "same text" in r["e"].error


def test_an_edit_whose_new_differs_only_in_line_endings_is_refused(tmp_path):
    # a CRLF in `new` is written as the file's own ending, so this edit would rewrite nothing
    (tmp_path / "a.py").write_bytes(b"x = 1\ny = 2\n")
    edit = c._handlers(LocalTree(tmp_path))["edit"].fn
    with pytest.raises(ValueError, match="same text"):
        asyncio.run(edit(Edit(path="a.py", old="x = 1\n", new="x = 1\r\n"), None))
    assert (tmp_path / "a.py").read_bytes() == b"x = 1\ny = 2\n"


def test_read_lines_past_the_end_says_there_is_no_such_line(tmp_path, store):
    (tmp_path / "six.py").write_text("".join(f"{n}\n" for n in range(6)))
    r = results(store, tmp_path, '<lact r>read_lines(path="six.py", start=99)</lact>', "done")
    assert r["r"].ok and r["r"].value == "six.py has 6 lines; there is no line 99"


@pytest.mark.parametrize("lines", [0, 2, 6])
def test_read_lines_whose_end_is_before_its_start_is_an_error(tmp_path, store, lines):
    (tmp_path / "six.py").write_text("x\n" * lines)
    r = results(store, tmp_path, '<lact r>read_lines(path="six.py", start=5, end=3)</lact>', "done")
    assert r["r"].ok is False and "ends at line 3, before its start at line 5" in r["r"].error


def test_write_makes_a_file_and_its_directories_and_replaces_one_that_is_there(tmp_path, store):
    r = results(
        store,
        tmp_path,
        '<lact w>write(path="new/pkg/m.py", text="x = 1\\r\\ny = 2")</lact>',
        '<lact l>read_lines(path="new/pkg/m.py")</lact>',
        "done",
    )
    made = tmp_path / "new" / "pkg" / "m.py"
    assert r["w"].value == "wrote new/pkg/m.py: 2 lines"
    assert r["l"].value == "new/pkg/m.py lines 1-2 of 2\n1: x = 1\n2: y = 2"
    assert made.read_bytes() == b"x = 1\r\ny = 2"  # as given, its line endings too
    made.chmod(0o750)
    r = results(store, tmp_path, '<lact w>write(path="new/pkg/m.py", text="")</lact>', "done")
    assert r["w"].value == "wrote new/pkg/m.py: 0 lines" and made.read_bytes() == b""
    assert stat.S_IMODE(made.stat().st_mode) == 0o750
    assert [p.name for p in made.parent.iterdir()] == ["m.py"]  # no temporary file is left


@pytest.mark.parametrize(
    ("path", "said"),
    [
        ("../x.txt", "outside the tree"),
        ("out/x.txt", "outside the tree"),
        (".", "not a regular file"),
        ("pkg", "not a regular file"),
        ("new/", "names a directory"),
        ("pipe", "not a regular file"),
        ("notes.txt/x.txt", "Not a directory"),
    ],
)
def test_write_refuses_what_is_no_file_of_the_tree_and_makes_nothing(tmp_path, store, path, said):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    sample(root)
    os.mkfifo(root / "pipe")
    (root / "out").symlink_to(outside)
    before = sorted(tmp_path.rglob("*"))
    r = results(store, root, f'<lact w>write(path="{path}", text="x")</lact>', "done")
    assert r["w"].ok is False and said in r["w"].error and str(tmp_path) not in r["w"].error
    assert sorted(tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    "call",
    [
        lambda t: t.read("pkg/deep/a.txt"),
        lambda t: t.write("pkg/deep/a.txt", "new"),
        lambda t: t.write("pkg/deep/b.txt", "new"),
        lambda t: t.write("pkg/deep/more/b.txt", "new"),
        lambda t: t.list_dir("pkg/deep"),
        lambda t: t.list_dir("pkg"),
    ],
)
def test_a_directory_swapped_for_a_link_after_the_check_is_not_followed(tmp_path, call):
    root, outside = tmp_path / "root", tmp_path / "outside"
    for top in (root / "pkg", outside):
        (top / "deep").mkdir(parents=True)
        (top / "deep" / "a.txt").write_text(f"of {top.name}")

    class Swapped(LocalTree):
        def inside(self, path):
            target = super().inside(path)
            (root / "pkg").rename(root / "moved")
            (root / "pkg").symlink_to(outside)
            return target

    before = sorted(outside.rglob("*"))
    with pytest.raises(OSError, match="pkg") as refused:
        asyncio.run(call(Swapped(root)))
    assert str(tmp_path) not in str(refused.value)
    assert sorted(outside.rglob("*")) == before
    assert (outside / "deep" / "a.txt").read_text() == "of outside"


@pytest.mark.parametrize(
    "call",
    [lambda t: t.read("a.txt"), lambda t: t.write("a.txt", "new"), lambda t: t.list_dir(".")],
)
def test_a_root_swapped_for_a_link_after_the_check_is_not_followed(tmp_path, call):
    root, outside = tmp_path / "root", tmp_path / "outside"
    for top in (root, outside):
        top.mkdir()
        (top / "a.txt").write_text(f"of {top.name}")

    class Swapped(LocalTree):
        def inside(self, path):
            target = super().inside(path)
            root.rename(tmp_path / "moved")
            root.symlink_to(outside)
            return target

    with pytest.raises(OSError) as refused:
        asyncio.run(call(Swapped(root)))
    assert str(tmp_path) not in str(refused.value)
    assert [(p.name, p.read_text()) for p in outside.iterdir()] == [("a.txt", "of outside")]


def test_a_directory_that_cannot_be_listed_is_still_one_to_read_and_write_in(tmp_path):
    (tmp_path / "drop" / "in").mkdir(parents=True)
    tree = LocalTree(tmp_path)
    (tmp_path / "drop").chmod(0o333)

    async def calls():
        await tree.write("drop/in/a.txt", "one")
        await tree.write("drop/b.txt", "two")
        return await tree.read("drop/in/a.txt"), await tree.read("drop/b.txt")

    try:
        assert asyncio.run(calls()) == ("one", "two")
    finally:
        (tmp_path / "drop").chmod(0o755)


def test_a_file_swapped_for_a_link_after_the_check_is_not_read_or_written_through(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside.txt"
    root.mkdir()
    outside.write_text("outside")

    class Swapped(LocalTree):
        def inside(self, path):
            target = super().inside(path)
            target.unlink(missing_ok=True)
            target.symlink_to(outside)
            return target

    with pytest.raises(OSError, match="a.txt"):
        asyncio.run(Swapped(root).read("a.txt"))
    (root / "a.txt").unlink()
    with pytest.raises(ValueError, match="a.txt is not a regular file"):
        asyncio.run(Swapped(root).write("a.txt", "new"))
    assert outside.read_text() == "outside" and [p.name for p in root.iterdir()] == ["a.txt"]


@pytest.mark.parametrize("by_descriptor", [True, False])
def test_the_calls_of_a_tree_are_the_same_where_there_are_no_directory_descriptors(
    tmp_path, monkeypatch, by_descriptor
):
    monkeypatch.setattr(c, "_BY_DESCRIPTOR", by_descriptor)
    tree = LocalTree(tmp_path)

    async def calls():
        await tree.write("a/b/c.txt", "one")
        await tree.write("a/b/c.txt", "two")
        return await tree.read("a/b/c.txt"), await tree.list_dir("a"), await tree.list_dir("a/b")

    assert asyncio.run(calls()) == ("two", ["b/"], ["c.txt"])


def test_a_call_leaves_no_descriptor_open(tmp_path):
    tree = LocalTree(tmp_path)

    async def calls():
        await tree.write("a/b/c.txt", "one")
        await tree.read("a/b/c.txt")
        await tree.list_dir("a/b")
        for path in ("a/none/c.txt", "a/b/c.txt/d", "a/b"):
            with pytest.raises((OSError, ValueError)):
                await tree.read(path)

    first = os.open(tmp_path, os.O_RDONLY)
    os.close(first)
    asyncio.run(calls())
    after = os.open(tmp_path, os.O_RDONLY)
    os.close(after)
    assert after == first  # the lowest free number is the one it was


def test_text_that_cannot_be_written_makes_no_directory(tmp_path):
    with pytest.raises(UnicodeEncodeError):
        asyncio.run(LocalTree(tmp_path).write("new/a.txt", "\ud800"))
    assert list(tmp_path.iterdir()) == []


def test_a_new_file_has_the_mode_the_umask_leaves(tmp_path):
    old = os.umask(0o077)
    try:
        asyncio.run(LocalTree(tmp_path).write("a.txt", "x"))
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "a.txt").stat().st_mode) == 0o600


def test_a_write_and_an_edit_of_one_file_run_one_after_the_other():
    class Slow:
        text = "a\n"

        async def read(self, path: str) -> str:
            text = self.text
            await asyncio.sleep(0.01)
            return text

        async def write(self, path: str, text: str) -> None:
            self.text = text

    tree = Slow()
    tools = c._handlers(tree)

    async def both():
        await asyncio.gather(
            tools["edit"].fn(Edit(path="f", old="a", new="b"), None),
            tools["write"].fn(c.Write(path="f", text="whole\n"), None),
        )

    asyncio.run(both())
    assert tree.text == "whole\n"  # not the edit of what was read before it


def test_a_fifo_in_the_tree_is_refused_without_waiting_on_it(tmp_path, store):
    os.mkfifo(tmp_path / "pipe")  # no writer: an open that waits for one never returns
    began = time.monotonic()
    r = results(store, tmp_path, '<lact r>read(path="pipe")</lact>', "done")
    assert r["r"].ok is False and "pipe is not a regular file" in r["r"].error
    assert time.monotonic() - began < 5


def test_two_edits_of_one_file_at_once_both_land():
    class Slow:
        """A tree whose read and write yield, so two unlocked edits would both read the old text."""

        def __init__(self) -> None:
            self.text = "a = 1\nb = 1\n"

        async def read(self, path: str) -> str:
            await asyncio.sleep(0.01)
            return self.text

        async def write(self, path: str, text: str) -> None:
            await asyncio.sleep(0.01)
            self.text = text

    tree = Slow()
    edit = c._handlers(tree)["edit"].fn

    async def both() -> None:
        await asyncio.gather(
            edit(Edit(path="f", old="a = 1", new="a = 2"), None),
            edit(Edit(path="f", old="b = 1", new="b = 2"), None),
        )

    asyncio.run(both())
    assert tree.text == "a = 2\nb = 2\n"


def test_a_file_or_span_or_search_past_the_bound_says_what_it_left_out(
    tmp_path, store, engine, monkeypatch
):
    monkeypatch.setattr(c, "SHOWN", 100)
    (tmp_path / "long.py").write_text("".join(f"needle {n:02}\n" for n in range(40)))
    r = results(
        store,
        local(tmp_path, engine),
        '<lact r>read(path="long.py")</lact><lact rl>read_lines(path="long.py")</lact>'
        '<lact s>search(pattern="needle")</lact>',
        "done",
    )
    assert r["r"].ok is False and "over 100" in r["r"].error
    head, *shown, marker = r["rl"].value.splitlines()
    assert head == f"long.py lines 1-{len(shown)} of 40" and shown[0] == "1: needle 00"
    assert marker == f"[cut after line {len(shown)}: the span is over 100 characters]"
    *found, note = r["s"].value.splitlines()
    assert found and len("\n".join(found)) <= 100 and found[0] == "long.py:1:needle 00"
    assert note.startswith("[search stopped at 100 bytes")


def test_a_search_that_runs_past_its_time_is_stopped(tmp_path, monkeypatch):
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    root = tmp_path / "tree"
    root.mkdir()
    tree = LocalTree(root)
    tree.rg = str(slow)  # a search program that never answers
    monkeypatch.setattr(c, "SEARCH_SECONDS", 0.5)
    began = time.monotonic()
    with pytest.raises(TimeoutError, match="ran past 0.5s"):
        asyncio.run(tree.search("x", ".", None))
    assert time.monotonic() - began < 5


def test_the_search_program_is_given_none_of_this_processs_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "value-not-for-the-child")
    monkeypatch.setenv("TZ", "UTC")
    shows = tmp_path / "rg"
    shows.write_text("#!/bin/sh\nenv\n")
    shows.chmod(0o755)
    root = tmp_path / "tree"
    root.mkdir()
    tree = LocalTree(root)
    tree.rg = str(shows)
    given = asyncio.run(tree.search("x", ".", None))
    assert "TZ=UTC" in given.splitlines()  # the names a program needs do arrive
    assert "ANTHROPIC_API_KEY" not in given and "value-not-for-the-child" not in given


def test_a_search_that_fails_on_one_file_keeps_the_matches_it_found(tmp_path, store, engine):
    if os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    (tmp_path / "a.py").write_text("needle = 1\n")
    shut = tmp_path / "b.py"
    shut.write_text("needle = 2\n")
    shut.chmod(0)
    try:
        r = results(
            store, local(tmp_path, engine), '<lact s>search(pattern="needle")</lact>', "done"
        )
    finally:
        shut.chmod(0o644)
    first, *rest = r["s"].value.splitlines()
    assert first == "a.py:1:needle = 1" and rest and rest[-1].startswith("[search: ")


def test_an_include_glob_never_reaches_the_git_directory(tmp_path, store, engine):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("needle\n")
    r = results(
        store,
        local(tmp_path, engine),
        '<lact s>search(pattern="needle", include="HEAD")</lact>',
        "done",
    )
    assert r["s"].value == "(no matches)"


def test_rg_reads_no_ignore_file_above_the_tree(tmp_path, store):
    if shutil.which("rg") is None:
        pytest.skip("rg is not installed")
    (tmp_path / ".gitignore").write_text("*.py\n[\n")  # hides every .py, and a line rg cannot read
    root = tmp_path / "tree"
    root.mkdir()
    (root / "m.py").write_text("needle = 1\n")
    r = results(store, local(root, "rg"), '<lact s>search(pattern="needle")</lact>', "done")
    assert r["s"].value.splitlines() == ["m.py:1:needle = 1"]


@pytest.mark.parametrize(
    ("printed", "complaint", "value"),
    [
        ("m.py:1:needle = 1", "{above}: line 2: error parsing glob '['", ["m.py:1:needle = 1"]),
        ("", "{above}: line 2: error parsing glob '['", None),
        (
            "m.py:1:needle = 1",
            "./sub: Permission denied (os error 13)",
            ["m.py:1:needle = 1", "[search: rg: ./sub: Permission denied (os error 13)]"],
        ),
    ],
    ids=["matches", "no-match", "in-tree-kept"],
)
def test_an_ignore_file_above_the_tree_rg_cannot_parse_fails_nothing_and_names_no_host_path(
    tmp_path, store, printed, complaint, value
):
    # rg parses the ignore files above the tree even under --no-ignore-parent and exits 2 on one it
    # cannot read; a stand-in prints what rg prints, so the case runs where rg is not installed
    root = tmp_path / "tree"
    root.mkdir()
    fake = tmp_path / "rg"
    line = complaint.format(above=tmp_path / ".gitignore")
    fake.write_text(f"#!/bin/sh\nprintf '%s' {printed!r}\necho \"rg: {line}\" >&2\nexit 2\n")
    fake.chmod(0o755)
    tree = LocalTree(root)
    tree.rg = str(fake)
    r = results(store, tree, '<lact s>search(pattern="needle")</lact>', "done")
    assert r["s"].ok, r["s"].error
    if value is None:
        assert r["s"].value == "(no matches)"
    else:
        assert r["s"].value.splitlines() == value
    assert str(tmp_path) not in r["s"].value


def test_an_error_names_the_path_given_never_where_the_tree_sits(tmp_path, store):
    (tmp_path / "pkg").mkdir()
    r = results(
        store,
        tmp_path,
        '<lact a>read(path="missing.py")</lact><lact b>read(path="pkg")</lact>'
        '<lact l>list_dir(path="nowhere")</lact>',
        "done",
    )
    for alias, path in (("a", "missing.py"), ("b", "pkg"), ("l", "nowhere")):
        assert r[alias].ok is False and path in r[alias].error, (alias, r[alias])
        assert str(tmp_path) not in r[alias].error, (alias, r[alias])


def test_a_sibling_whose_name_starts_with_the_roots_is_outside_it(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    sibling = tmp_path / "tree2"
    sibling.mkdir()
    (sibling / "s.py").write_text("secret = 1\n")
    t = LocalTree(root)
    for path in ("../tree2/s.py", str(sibling / "s.py")):
        with pytest.raises(PermissionError, match="outside"):
            asyncio.run(t.read(path))


def test_builtin_refuses_a_name_another_tool_holds_and_registers_nothing(tmp_path, store):
    class Read(BaseModel):
        """A tool of the application's own, named read."""

    async def mine(req, ctx):
        return "mine"

    actor = Actor("c", store=store)
    actor.register(Handler(Read, mine, effect="read"))
    with pytest.raises(ValueError, match="'read'"):
        builtin(actor, tmp_path, enable=["list_dir", "read"])
    assert "list_dir" not in actor.handlers and actor.handlers["read"].fn is mine


def test_builtin_refuses_an_application_tool_built_on_its_own_spec(tmp_path, store):
    async def mine(req, ctx):
        return "mine"

    actor = Actor("c", store=store)
    actor.register(Handler(c.Read, mine, effect="read"))  # the built-in's spec, the app's function
    with pytest.raises(ValueError, match="'read'"):
        builtin(actor, tmp_path, enable=["read"])
    assert actor.handlers["read"].fn is mine


def test_a_second_builtin_call_re_points_its_tools(tmp_path, store):
    one, two = tmp_path / "one", tmp_path / "two"
    for d in (one, two):
        d.mkdir()
        (d / "f.txt").write_text(d.name)
    actor = Actor("c", store=store)
    builtin(actor, one, enable=["read"])
    builtin(actor, two, enable=["read"])
    names = {"read"} | {h.name for h in DEFAULT_HANDLERS}
    run = asyncio.run(
        actor.run(
            Profile(name="c", specs=frozenset(names), system="x"),
            RunRequest(inputs=("go",), max_turns=2),
            scripted('<lact r>read(path="f.txt")</lact>', "done"),
        )
    )
    (result,) = [e.content for e in run.record if e.kind is Kind.RESULT]
    assert result.value == "two"
