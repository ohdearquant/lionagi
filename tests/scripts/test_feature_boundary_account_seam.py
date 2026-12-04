"""The signed endpoint reads keep their raw findings and an exact A7 disposition."""

import json
from textwrap import dedent

import pytest

from scripts import check_feature_boundaries as checker

ENDPOINT = "lionagi.service.connections.endpoint"
GUARD = "lionagi.service.accounts._request_guard"
TYPES = "lionagi.service.accounts._types"
BASIS = "ADR-0136 Amendment 7 I2"


def findings(tmp_path, text, source=ENDPOINT):
    files = {name: tmp_path / (name + ".py") for name in (source, GUARD, TYPES)}
    for name, path in files.items():
        path.write_text(dedent(text) if name == source else "", encoding="utf-8")
    manifest = {
        "modules": {
            name: {"layer": "adapter", "owner": "endpoint" if name == source else "accounts"}
            for name in files
        },
        "exceptions": [],
    }
    rows = checker.classify(checker.scan(files), manifest)
    checker.mark_account_seam(rows, files)
    return rows


def test_shipped_endpoint_seam_stays_visible_with_its_basis(capsys):
    assert checker.main(["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    accepted = [f for f in report["findings"] if f.get("disposition") == "accepted_core_seam"]
    assert len(accepted) == 10
    assert {
        (f["source"], f["target"], f["kind"], f["violation"], f["basis"]) for f in accepted
    } == {
        (ENDPOINT, GUARD, "import", "sibling_adapter", BASIS),
        (ENDPOINT, TYPES, "import", "sibling_adapter", BASIS),
    }
    for row in accepted:
        assert row["exception"] is None
        assert {k: row[k] for k in ("source", "target", "line", "kind")} in report["edges"]
    lndl = [f for f in report["findings"] if f.get("disposition") == "grandfathered"]
    assert len(lndl) == 9
    assert {f["basis"] for f in lndl} == {"ADR-0136 Amendment 1 A3"}

    assert checker.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert (
        sum(
            "disposition=accepted_core_seam, basis=ADR-0136 Amendment 7 I2" in line
            for line in lines
        )
        == 10
    )
    assert f"findings={len(report['findings'])} " in lines[-1]
    unmarked = sum("disposition" not in f and f["exception"] is None for f in report["findings"])
    assert f"unmarked={unmarked}" in lines[-1].split()


@pytest.mark.parametrize("blank_lines", [0, 4])
@pytest.mark.parametrize("count", [1, 2, 3])
def test_only_reviewed_occurrence_count_is_marked(tmp_path, count, blank_lines):
    statement = f"        from {TYPES} import AccountRoutingError, RouterErrorCode\n"
    source = "\n" * blank_lines + "class Endpoint:\n    def create_payload(self):\n"
    rows = findings(tmp_path, source + statement * count)
    assert len(rows) == count
    expected = "accepted_core_seam" if count == 2 else None
    assert {r.get("disposition") for r in rows} == {expected}


@pytest.mark.parametrize(
    ("statement", "method", "source"),
    [
        (f"from {GUARD} import header_pairs, routed_client_kwargs", "call", ENDPOINT),
        (f"from {GUARD} import routed_client_kwargs", "call", ENDPOINT),
        (f"from {GUARD} import header_pairs", "new_method", ENDPOINT),
        (f"from {GUARD} import header_pairs", "call", "lionagi.service.connections.other"),
        (f"import {GUARD}", "call", ENDPOINT),
        (f"from {GUARD} import header_pairs; import {GUARD}", "call", ENDPOINT),
        (f'__import__("{GUARD}")', "call", ENDPOINT),
        (f"if TYPE_CHECKING: from {GUARD} import header_pairs", "call", ENDPOINT),
        (
            f"try: from {GUARD} import header_pairs\n        except ImportError: pass",
            "call",
            ENDPOINT,
        ),
    ],
)
def test_unreviewed_imports_remain_undisposed(tmp_path, statement, method, source):
    text = f"class Endpoint:\n    def {method}(self):\n        {statement}\n"
    rows = findings(tmp_path, text, source)
    assert len(rows) == 1
    assert rows[0]["violation"] == "sibling_adapter"
    assert "disposition" not in rows[0]


def test_star_does_not_inherit_named_import_disposition(tmp_path):
    rows = findings(
        tmp_path,
        f"""
        from {GUARD} import *
        class Endpoint:
            def call(self):
                from {GUARD} import header_pairs
        """,
    )
    assert len(rows) == 2
    assert [r.get("disposition") for r in rows] == [None, "accepted_core_seam"]
