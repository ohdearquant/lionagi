"""A log read back as a run's history: one JSON row per line, rows of other kinds skipped or handed to
whoever asked for them, a last line cut mid-write dropped and described when asked, and a bad line
with lines after it always refused."""

import json

import pytest

from lionagi.runtime import Kind
from lionagi.runtime.checkpoint import entry_row, load_log
from lionagi.runtime.record import Record

__all__ = ()


def rows() -> list[bytes]:
    record = Record("r")
    record.append(Kind.INPUT, "hi")
    record.append(Kind.TEXT, "hello", turn=1)
    return [json.dumps(entry_row(e)).encode() for e in record]


def test_the_box_and_usage_rows_go_to_who_asked_and_are_not_entries(tmp_path):
    box = {"kind": "BOX", "id": "b1"}
    usage = {"kind": "USAGE", "cost": 0.25}
    log = tmp_path / "log.jsonl"
    log.write_bytes(
        b"\n".join([*rows(), json.dumps(box).encode(), json.dumps(usage).encode(), b""])
    )
    ran: dict = {}
    used: list = []
    entries = load_log(log, ran=ran, usage=used)
    assert [e.content for e in entries] == ["hi", "hello"]
    assert ran == box and used == [usage]
    assert [e.content for e in load_log(log)] == ["hi", "hello"]  # asked for neither: both skipped


@pytest.mark.parametrize(
    ("last", "why"),
    [
        (b'{"seq": 2, "ki', "Unterminated string"),
        ('{"t": "caf\u00e9"}'.encode()[:-3], "unexpected end of data"),
    ],
)
def test_a_last_line_cut_mid_write_is_dropped_and_described_when_asked_and_refused_when_not(
    tmp_path, last, why
):
    log = tmp_path / "log.jsonl"
    log.write_bytes(b"\n".join([*rows(), last]))
    torn: list[str] = []
    assert [e.content for e in load_log(log, torn=torn)] == ["hi", "hello"]
    (said,) = torn
    assert (
        said.startswith(f"line 3 of {log} is not JSON (")
        and why in said
        and said.endswith("; dropped")
    )
    with pytest.raises(ValueError, match=r": the last line is not JSON \("):
        load_log(log)


def test_a_log_row_holding_a_unicode_line_separator_reads_back_whole(tmp_path):
    # a row written with ensure_ascii=False carries U+2028, U+2029 or NEL as itself; a reader that
    # split rows with str.splitlines broke such a row in two and refused a valid log
    log = tmp_path / "log.jsonl"
    written = [
        {"seq": i, "kind": "TEXT", "content": f"left{sep}right", "turn": 1, "meta": {}}
        for i, sep in enumerate(("\u2028", "\u2029", "\x85"))
    ]
    log.write_bytes("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in written).encode())
    assert [e.content for e in load_log(log)] == [
        "left\u2028right",
        "left\u2029right",
        "left\x85right",
    ]


def test_a_bad_line_with_lines_after_it_is_refused_even_when_a_cut_is_allowed(tmp_path):
    first, second = rows()
    log = tmp_path / "log.jsonl"
    log.write_bytes(b"\n".join([first, b"not json", second]))
    with pytest.raises(
        ValueError, match=r": line 2, with 1 after it is not JSON \(.*\): 'not json'$"
    ):
        load_log(log, torn=[])
