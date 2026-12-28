import pathlib


def put(path, pairs):
    p = pathlib.Path(path)
    s = p.read_text()
    for old, new in pairs:
        n = s.count(old)
        assert n == 1, (path, n, old[:90])
        s = s.replace(old, new)
    p.write_text(s)


def cut(path, start, end):
    """Take out from `start` up to, and not with, `end`."""
    p = pathlib.Path(path)
    s = p.read_text()
    assert s.count(start) == 1, (path, s.count(start), start[:80])
    i = s.index(start)
    j = s.index(end, i) if end else len(s)
    p.write_text(s[:i] + s[j:])
