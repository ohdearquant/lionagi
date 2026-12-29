# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The lionagi 1.x to 2.0.0 data converter and the mapping it reads."""

from __future__ import annotations

import ast
import errno
import hashlib
import inspect
import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from lionagi.migration import convert as conv

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "lionagi" / "migration"
OLD_FORM = "lionagi.work.form.WorkForm"
NEW_FORM = "lionhub.orchestration.work.form.WorkForm"
PILE = "lionagi.protocols.generic.pile.Pile"


@pytest.fixture(scope="module")
def mapping() -> conv.Mapping:
    return conv.Mapping.load()


def _mapping_document(modules=(), symbols=()) -> dict:
    def rows(pairs):
        return [
            {"old": old, "new": new, "deprecated_in": "1.0.0", "removed_in": "2.0.0"}
            for old, new in pairs
        ]

    return {
        "format_version": 1,
        "source_release": "1.5.0",
        "target_release": "2.0.0",
        "modules": rows(modules),
        "symbols": rows(symbols),
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# The package itself


def test_package_imports_only_the_standard_library_and_pyyaml_when_it_reads_yaml():
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    sources = sorted(PACKAGE.glob("*.py"))
    assert {p.name for p in sources} >= {"__init__.py", "__main__.py", "convert.py"}
    seen = 0
    for source in sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    # Relative: only this package's own modules.
                    assert node.module == "convert", (source.name, node.module)
                    seen += 1
                    continue
                names = [node.module]
            else:
                continue
            for name in names:
                seen += 1
                if name == "yaml" and source.name == "convert.py" and node not in tree.body:
                    continue
                assert name.split(".")[0] in allowed, (source.name, name)
    # The walk saw the imports it checks.
    assert seen > 10


def test_published_digest_names_the_mapping_file(mapping):
    assert _sha256(PACKAGE / conv.MAPPING_FILE) == conv.MAPPING_SHA256
    assert mapping.digest == conv.MAPPING_SHA256
    assert (mapping.source_release, mapping.target_release) == ("1.5.0", "2.0.0")


def test_module_runs_as_a_file_on_its_own(tmp_path):
    shutil.copy(PACKAGE / "convert.py", tmp_path)
    shutil.copy(PACKAGE / conv.MAPPING_FILE, tmp_path)
    # -I ignores PYTHONPATH and the user site, so lionagi is out of reach.
    result = subprocess.run(
        [sys.executable, "-I", "convert.py", "mapping"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["mapping_sha256"] == conv.MAPPING_SHA256


# The mapping


def test_an_altered_mapping_is_refused(tmp_path):
    altered = tmp_path / conv.MAPPING_FILE
    altered.write_bytes((PACKAGE / conv.MAPPING_FILE).read_bytes() + b" ")
    with pytest.raises(conv.MappingError, match="has sha256"):
        conv.Mapping.load(altered, sha256=conv.MAPPING_SHA256)
    with pytest.raises(conv.MappingError, match="needs its sha256"):
        conv.Mapping.load(altered)
    assert conv.main(["mapping"]) == 0
    assert conv.main(["convert", "--output-dir", str(tmp_path), "--mapping", str(altered)]) == 2


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (_mapping_document(modules=[("a.b", "c.d"), ("c", "e")]), "rewrites its own target"),
        (_mapping_document(modules=[("a", "b")], symbols=[("a", "c")]), "twice"),
        (_mapping_document(modules=[("a", "b c")]), "row names"),
        ({**_mapping_document(), "format_version": 2}, "format_version"),
    ],
)
def test_an_inconsistent_mapping_is_refused(document, message):
    with pytest.raises(conv.MappingError, match=message):
        conv.Mapping(document, digest="0" * 64)


def test_longest_module_row_wins_and_keeps_the_suffix(mapping):
    assert mapping.rewrite("lionagi.studio") == "lionagi_studio"
    assert mapping.rewrite("lionagi.studio.operator.redact") == (
        "lionhub.serve.daemon.services.redact"
    )
    assert mapping.rewrite("lionagi.studio.operator.redact.Thing") == (
        "lionhub.serve.daemon.services.redact.Thing"
    )
    assert mapping.rewrite(OLD_FORM) == NEW_FORM


def test_a_symbol_row_wins_over_its_module_row(mapping):
    assert mapping.rewrite("lionagi.hooks.builtins.persist_message") == (
        "lionhub.orchestration.run_persistence.persist_message"
    )


@pytest.mark.parametrize(
    "name",
    [
        "lionagi.studiox.Thing",  # shares the characters of an old module, not the module
        "lionagi.workx.form.WorkForm",
        "lionhubx.agent.hooks",
        NEW_FORM,  # already canonical
        "lionagi.protocols.generic.element.Element",  # never moved
        "mypkg.work.form.WorkForm",
    ],
)
def test_names_outside_the_mapping_are_left_alone(mapping, name):
    assert mapping.rewrite(name) is None


# Element JSON


def _form_pile_json() -> str:
    """A Pile of a WorkForm, a class that is not in 2.0, as the last 1.x writes it."""
    data = json.loads((Path(__file__).parent / "data" / "pile_of_1x.json").read_text("utf-8"))
    # Pile leaves item_type out by default; a writer that keeps it writes this list.
    assert "item_type" not in data
    data["item_type"] = [NEW_FORM]
    return json.dumps(data)


def _aged(text: str) -> str:
    """The same data as written before the class moved."""
    return text.replace(f'"{NEW_FORM}"', f'"{OLD_FORM}"')


def test_nested_class_fields_are_rewritten_and_text_is_not(tmp_path, mapping):
    original = _aged(_form_pile_json())
    assert original.count(f'"{OLD_FORM}"') == 2  # the item's lion_class and item_type
    source = tmp_path / "pile.json"
    source.write_text(original, encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted", report.problems
    assert sorted(r.pointer for r in report.rewrites) == [
        "/collections/0/metadata/lion_class",
        "/item_type/0",
    ]
    converted = (tmp_path / "out" / "pile.json").read_text(encoding="utf-8")
    assert f'"{OLD_FORM}"' not in converted
    assert converted.count(f'"{NEW_FORM}"') == 2
    # Message text that names the old path is data, not a declared class field.
    assert "names lionagi.work.form.WorkForm in text" in converted
    assert json.loads(converted)["metadata"]["lion_class"] == PILE
    assert source.read_text(encoding="utf-8") == original


def test_mixed_old_and_new_names_convert_to_new_only(tmp_path, mapping):
    document = [
        {"id": "1", "metadata": {"lion_class": OLD_FORM}},
        {"id": "2", "metadata": {"lion_class": NEW_FORM}},
        {"id": "3", "metadata": {"lion_class": "lionagi.protocols.messages.system.System"}},
        {"id": "4", "metadata": {"other": OLD_FORM}, "lion_class": OLD_FORM},
    ]
    converted, rewrites, problems = conv.convert_document(document, mapping)
    assert problems == []
    assert [r.pointer for r in rewrites] == ["/0/metadata/lion_class"]
    assert [d["metadata"].get("lion_class") for d in converted] == [
        NEW_FORM,
        NEW_FORM,
        "lionagi.protocols.messages.system.System",
        None,
    ]
    # A lion_class outside a metadata object, or another metadata key, is not a declared field.
    assert converted[3] == document[3]


@pytest.mark.parametrize("bad", [123, None, "not a name", "lionagi..work", ""])
def test_a_malformed_class_name_refuses_the_file(tmp_path, mapping, bad):
    source = tmp_path / "bad.json"
    source.write_text(json.dumps({"metadata": {"lion_class": bad}}), encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "refused"
    assert report.problems == [f"/metadata/lion_class: {bad!r} is not a dotted class name"]
    assert not (tmp_path / "out").exists()


def test_non_json_constants_refuse_the_file(tmp_path, mapping):
    source = tmp_path / "nan.json"
    source.write_text(f'{{"metadata": {{"lion_class": "{OLD_FORM}"}}, "x": NaN}}', encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "refused"
    assert "NaN is not JSON" in report.problems[0]


@pytest.mark.parametrize("name", ["repeated.json", "repeated.jsonl"])
def test_a_repeated_key_refuses_the_file(tmp_path, mapping, name):
    # A parse keeps only the last of two equal keys, so the copy would lose the first value.
    source = tmp_path / name
    source.write_text(
        f'{{"metadata": {{"lion_class": "{OLD_FORM}", "lion_class": "{NEW_FORM}"}}}}\n',
        encoding="utf-8",
    )
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "refused"
    assert "the key 'lion_class' is repeated in one object" in report.problems[0]
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("name", ["bad.json", "bad.jsonl"])
@pytest.mark.parametrize(
    ("text", "why"),
    [
        (r'{"content": "\ud800"}', "surrogates not allowed"),
        (r'{"\ud800": {"metadata": {"lion_class": 1}}}', "surrogates not allowed"),
        ("[" * 200_000 + "]" * 200_000, "nested too deeply"),
    ],
    ids=["surrogate", "surrogate-key", "nesting"],
)
def test_a_file_no_copy_can_hold_is_refused_and_the_others_go_on(tmp_path, capsys, name, text, why):
    bad = tmp_path / name
    bad.write_text(text, encoding="utf-8")
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"metadata": {"lion_class": OLD_FORM}}), encoding="utf-8")
    out = tmp_path / "out"
    assert conv.main(["convert", "--output-dir", str(out), str(bad), str(good)]) == 1
    printed = capsys.readouterr().out
    printed.encode("utf-8")
    refused, converted = json.loads(printed)["files"]
    assert (refused["status"], converted["status"]) == ("refused", "converted")
    assert why in refused["problems"][0]
    assert sorted(p.name for p in out.iterdir()) == ["good.json", "good.json.migration.json"]


def test_a_dict_written_for_a_database_is_converted(tmp_path, mapping):
    # `to_dict(mode="db")` renames the outermost `metadata` only.
    document = {
        "collections": [{"metadata": {"lion_class": OLD_FORM}}],
        "item_type": [OLD_FORM],
        "node_metadata": {"lion_class": PILE},
    }
    source = tmp_path / "db.json"
    source.write_text(json.dumps(document), encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted", report.problems
    assert json.loads((tmp_path / "out" / "db.json").read_text(encoding="utf-8")) == {
        "collections": [{"metadata": {"lion_class": NEW_FORM}}],
        "item_type": [NEW_FORM],
        "node_metadata": {"lion_class": PILE},
    }

    alone = {"node_metadata": {"lion_class": OLD_FORM}}
    converted, rewrites, problems = conv.convert_document(alone, mapping)
    assert converted == {"node_metadata": {"lion_class": NEW_FORM}}
    assert [r.pointer for r in rewrites] == ["/node_metadata/lion_class"] and not problems


def test_jsonl_converts_line_by_line_and_keeps_blank_lines(tmp_path, mapping):
    source = tmp_path / "rows.jsonl"
    lines = [
        json.dumps({"metadata": {"lion_class": OLD_FORM}}),
        "",
        json.dumps({"metadata": {"lion_class": NEW_FORM}}),
    ]
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert [(r.pointer, r.new) for r in report.rewrites] == [
        ("line 1/metadata/lion_class", NEW_FORM)
    ]
    out = (tmp_path / "out" / "rows.jsonl").read_text(encoding="utf-8").split("\n")
    assert out[1] == "" and out[-1] == ""
    assert [json.loads(line)["metadata"]["lion_class"] for line in out if line] == [NEW_FORM] * 2


# Settings files

SETTINGS = """\
# lionagi.agent.hooks:guard_destructive stays as written in a comment
hooks:
  pre:
    bash: lionagi.agent.hooks:guard_destructive  # so does lionagi.agent:x here
    edit:
      - python: "lionagi.hooks.builtins:persist_message"
      - lionhub.agent.hooks:guard_paths
      - 'lionagi.studio.operator.redact:redact'
      - mypkg.hooks:check
notify:
  on_terminal:
    adapter: {kind: python, ref: "lionagi.work.form:fill_form"}
other:
  lookalike: lionagi.agentx:fn
  url: http://x.lionagi.agent:y
  text: it's lionagi.agent:z # 'quoted' lionagi.agent:w
  path: /srv/lionagi.agent:y
  dashed: my-lionagi.agent:fn
"""


def test_settings_references_are_rewritten_as_text(tmp_path, mapping):
    converted, rewrites = conv.convert_settings_text(SETTINGS, mapping)
    assert [(r.pointer, r.old, r.new) for r in rewrites] == [
        (
            "line 4 column 11",
            "lionagi.agent.hooks:guard_destructive",
            "lionhub.agent.hooks:guard_destructive",
        ),
        (
            "line 6 column 18",
            "lionagi.hooks.builtins:persist_message",
            "lionhub.orchestration.run_persistence:persist_message",
        ),
        (
            "line 8 column 10",
            "lionagi.studio.operator.redact:redact",
            "lionhub.serve.daemon.services.redact:redact",
        ),
        (
            "line 12 column 35",
            "lionagi.work.form:fill_form",
            "lionhub.orchestration.work.form:fill_form",
        ),
        ("line 16 column 14", "lionagi.agent:z", "lionhub.agent:z"),
    ]
    # Comments, quoting and layout are kept; only the references changed.
    old_lines, new_lines = SETTINGS.splitlines(), converted.splitlines()
    assert len(old_lines) == len(new_lines)
    changed = {i + 1 for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b}
    assert changed == {4, 6, 8, 12, 16}
    assert new_lines[0] == old_lines[0]
    assert new_lines[3].endswith("# so does lionagi.agent:x here")
    assert new_lines[15].endswith("# 'quoted' lionagi.agent:w")
    # It parses to the same structure with the new references in place.
    parsed = yaml.safe_load(converted)
    assert parsed["hooks"]["pre"]["bash"] == "lionhub.agent.hooks:guard_destructive"
    assert parsed["hooks"]["pre"]["edit"][2] == "lionhub.serve.daemon.services.redact:redact"
    assert parsed["hooks"]["pre"]["edit"][3] == "mypkg.hooks:check"
    assert parsed["notify"] == {
        "on_terminal": {
            "adapter": {"kind": "python", "ref": "lionhub.orchestration.work.form:fill_form"}
        }
    }
    assert parsed["other"]["lookalike"] == "lionagi.agentx:fn"
    assert parsed["other"]["url"] == "http://x.lionagi.agent:y"
    # Part of a path or a longer word is not a reference of its own.
    assert parsed["other"]["path"] == "/srv/lionagi.agent:y"
    assert parsed["other"]["dashed"] == "my-lionagi.agent:fn"
    old_parsed = yaml.safe_load(SETTINGS)
    assert old_parsed.keys() == parsed.keys()


@pytest.mark.parametrize("stem", ["settings", "plugin"])
def test_a_yaml_file_is_written_as_toml_with_the_same_values(tmp_path, mapping, stem):
    source = tmp_path / f"{stem}.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    report = conv.convert_file(source, tmp_path, mapping)
    assert (report.status, report.output) == ("converted", os.fspath(tmp_path / f"{stem}.toml"))
    renamed, rewrites = conv.convert_settings_text(SETTINGS, mapping)
    assert rewrites
    if stem == "plugin":  # its values are what a plugin is trusted by
        renamed, rewrites = SETTINGS, []
    written = tomllib.loads((tmp_path / f"{stem}.toml").read_text(encoding="utf-8"))
    assert written == yaml.safe_load(renamed)
    assert report.rewrites == rewrites
    assert source.read_text(encoding="utf-8") == SETTINGS


def test_a_key_without_a_value_is_left_out_and_named(tmp_path, mapping):
    source = tmp_path / "settings.yaml"
    source.write_text(
        "empty:\nplugins:\n  a: {enabled: false}\n  b.c:\nrows: [{x: 1, y: ~}]\n", encoding="utf-8"
    )
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.left_out == ["empty", 'plugins."b.c"', "rows.y"]
    written = tomllib.loads((tmp_path / "out" / "settings.toml").read_text(encoding="utf-8"))
    assert written == {"plugins": {"a": {"enabled": False}}, "rows": [{"x": 1}]}
    record = json.loads(Path(report.record).read_text(encoding="utf-8"))
    assert record["left_out"] == report.left_out


def test_a_plugin_whose_enabled_has_no_value_stays_off(tmp_path, mapping):
    source = tmp_path / "settings.yaml"
    source.write_text(
        "plugins:\n  a: {enabled: , note: }\n  b: {x: {enabled: }}\nother: {a: {enabled: }}\n"
        "enabled:\n",
        encoding="utf-8",
    )
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.left_out == [
        "plugins.a.note",
        "plugins.b.x.enabled",
        "other.a.enabled",
        "enabled",
    ]
    assert report.changed == ["plugins.a.enabled"]
    written = tomllib.loads((tmp_path / "out" / "settings.toml").read_text(encoding="utf-8"))
    assert written == {"plugins": {"a": {"enabled": False}, "b": {"x": {}}}, "other": {"a": {}}}
    record = json.loads(Path(report.record).read_text(encoding="utf-8"))
    assert (record["changed"], report.as_dict()["changed"]) == (["plugins.a.enabled"],) * 2


def test_the_settings_writer_is_the_converters_own_writer_word_for_word():
    from lionagi import _toml

    names = {"_quoted", "_key", "_inline", "_check_keys", "_table_lines", "toml_text"}

    def functions(module):
        body = ast.parse(inspect.getsource(module)).body
        return {n.name: ast.unparse(n) for n in body if getattr(n, "name", None) in names}

    assert functions(_toml).keys() == names
    assert functions(_toml) == functions(conv)
    assert _toml._BARE_KEY.pattern == conv._BARE_KEY.pattern


def test_a_list_that_names_itself_many_times_is_counted_in_bounded_memory():
    import tracemalloc

    looped: list = []
    looped.extend([looped] * 1000)
    tracemalloc.start()
    try:
        assert conv._count_values(looped, 4000) > 4000
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 200_000, (
        peak
    )  # about 4,000 waiting values at most; counted when popped it was millions
    assert conv._count_values({"a": [1, 2], "b": {"c": 3}}, 100) == 6


def test_a_trust_record_with_a_key_without_a_value_is_left_out_whole(tmp_path, mapping):
    source = tmp_path / "settings.yaml"
    source.write_text(
        "trusted_plugins:\n"
        "  a: {manifest: m, targets: , bundle_path: /p}\n"
        "  b: {manifest: m, targets: {x.py: }}\n"
        "  c: {manifest: m, targets: {x.py: h}}\n"
        "  d:\n",
        encoding="utf-8",
    )
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.left_out == ["trusted_plugins.a", "trusted_plugins.b", "trusted_plugins.d"]
    written = tomllib.loads((tmp_path / "out" / "settings.toml").read_text(encoding="utf-8"))
    assert written == {"trusted_plugins": {"c": {"manifest": "m", "targets": {"x.py": "h"}}}}


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("base: &b {x: 1}\nchild:\n  <<: *b\n  y: 2\n", {"x": 1, "y": 2}),
        ("base: &b [1, 2]\nchild: *b\n", [1, 2]),
        (
            "base: &b {x: 1}\nmid: &m\n  <<: *b\n  x: 2\nchild:\n  <<: *m\n  y: 3\n",
            {"x": 2, "y": 3},
        ),
        ("a: &a {x: 1}\nb: &b {y: 2}\nchild:\n  <<: [*a, *b]\n", {"x": 1, "y": 2}),
        ("base: 0\nchild: 9223372036854775807\n", 9223372036854775807),
        ("base: 0\nchild: -9223372036854775808\n", -9223372036854775808),
    ],
)
def test_merge_keys_small_aliases_and_64_bit_numbers_convert(tmp_path, mapping, text, value):
    source = tmp_path / "settings.yaml"
    source.write_text(text, encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted", report.problems
    written = tomllib.loads((tmp_path / "out" / "settings.toml").read_text(encoding="utf-8"))
    assert written["child"] == value


def test_a_mapping_merged_into_many_counts_each_value_once(tmp_path, mapping):
    base = ", ".join(f"k{i}: {i}" for i in range(20))
    text = f"base: &b {{{base}}}\n" + "".join(f"c{i}:\n  <<: *b\n  own: {i}\n" for i in range(50))
    source = tmp_path / "settings.yaml"
    source.write_text(text, encoding="utf-8")
    # 1,122 values in fewer characters than that, if no merged entry is counted twice
    assert 1122 < len(text) < 2 * 1122
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted", report.problems
    written = tomllib.loads((tmp_path / "out" / "settings.toml").read_text(encoding="utf-8"))
    assert written["c49"] == {**{f"k{i}": i for i in range(20)}, "own": 49}


@pytest.mark.parametrize("text", ["", "# only a comment\n", "---\n"])
def test_a_settings_file_that_says_nothing_becomes_an_empty_one(tmp_path, mapping, text):
    source = tmp_path / "settings.yaml"
    source.write_text(text, encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted", report.problems
    assert (tmp_path / "out" / "settings.toml").read_text(encoding="utf-8") == ""


# Each mapping merges the one before it twice: PyYAML would copy 2**39 entries while it reads.
_NESTED_MERGES = "l0: &l0 {k0: 1}\n" + "".join(
    f"l{i}: &l{i} {{<<: [*l{i - 1}, *l{i - 1}], k{i}: 1}}\n" for i in range(1, 40)
)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("a: [1, ~]", "a: TOML has no form for NoneType"),
        ("a: {1: x}", "a: the key 1 is not text"),
        ("1: x", "the file: the key 1 is not text"),
        ("a: !!binary aGk=", "a: TOML has no form for bytes"),
        ("a: {b: !!set {x}}", "a.b: TOML has no form for set"),
        ("a: .nan", "does not read back as the same values"),
        ("a: &x [*x]", "aliases stand for more values than the file has characters"),
        ("a: {b: [[[[1]]]]}", None),
        ("a: 1\nb: 2\na: 3", "line 3: the key 'a' is given twice"),
        ("a: {b: 1, b: 2}", "line 1: the key 'b' is given twice"),
        ("a: {<<: &m {x: 1, x: 2}}", "line 1: the key 'x' is given twice"),
        ("a: {<<: [{x: 1}, {y: 1, y: 2}]}", "line 1: the key 'y' is given twice"),
        (_NESTED_MERGES, "aliases stand for more values than the file has characters"),
        (
            "a: 9223372036854775808",
            "a: 9223372036854775808 is beyond the 64 bits of a TOML integer",
        ),
        ("a: [-9223372036854775809]", "is beyond the 64 bits of a TOML integer"),
        (
            "a: &a [1, 1, 1, 1, 1, 1, 1, 1, 1, 1]\nb: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
            "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b, *b]\nd: [*c, *c, *c, *c, *c, *c, *c, *c, *c, *c]",
            "aliases stand for more values than the file has characters",
        ),
        ('a: "\\ud800"', "surrogates not allowed"),
        ("- 1", "the file holds a list, not a mapping"),
        ("a: [", "while parsing"),
        ("a: !!python/name:os.system", "could not determine a constructor"),
        ("a: !!bool maybe", "PyYAML cannot read it: KeyError: 'maybe'"),
        ("a: !!timestamp foo", "PyYAML cannot read it: AttributeError"),
        ("a: 2026-13-45", "PyYAML cannot read it: ValueError"),
    ],
)
def test_a_yaml_file_toml_cannot_say_is_refused(tmp_path, mapping, text, problem):
    source = tmp_path / "settings.yaml"
    source.write_text(text, encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    if problem is None:  # a control: deep but plain
        assert report.status == "converted", report.problems
        return
    assert report.status == "refused"
    assert len(report.problems) == 1 and problem in report.problems[0], report.problems
    assert not (tmp_path / "out").exists()


def test_without_pyyaml_a_yaml_file_is_refused_and_the_others_convert(
    tmp_path, mapping, monkeypatch
):
    monkeypatch.setitem(sys.modules, "yaml", None)
    settings, pile = tmp_path / "settings.yaml", tmp_path / "pile.json"
    settings.write_text(SETTINGS, encoding="utf-8")
    pile.write_text(_aged(_form_pile_json()), encoding="utf-8")
    refused = conv.convert_file(settings, tmp_path / "out", mapping)
    assert refused.status == "refused"
    assert "pip install pyyaml" in refused.problems[0]
    assert conv.convert_file(pile, tmp_path / "out", mapping).status == "converted"
    assert not (tmp_path / "out" / "settings.toml").exists()


# Files, records and idempotence


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pile.json", None),
        ("rows.jsonl", json.dumps({"metadata": {"lion_class": OLD_FORM}}) + "\n\n"),
    ],
)
def test_each_format_converts_once_then_to_itself(tmp_path, mapping, name, text):
    source = tmp_path / name
    source.write_text(_aged(_form_pile_json()) if text is None else text, encoding="utf-8")
    first = conv.convert_file(source, tmp_path / "first", mapping)
    assert first.status == "converted", first.problems
    second = conv.convert_file(tmp_path / "first" / name, tmp_path / "second", mapping)
    assert second.status == "unchanged", second.problems
    assert second.rewrites == []
    assert (tmp_path / "second" / name).read_bytes() == (tmp_path / "first" / name).read_bytes()


def test_each_copy_carries_its_record(tmp_path, mapping):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    copy = tmp_path / "out" / "settings.toml"
    record_path = tmp_path / "out" / ("settings.yaml" + conv.RECORD_SUFFIX)
    assert report.record == os.fspath(record_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["converter_version"] == conv.CONVERTER_VERSION
    assert record["mapping"] == conv.MAPPING_FILE
    assert record["mapping_sha256"] == conv.MAPPING_SHA256
    assert record["format"] == "settings-yaml"
    assert record["source_sha256"] == _sha256(source)
    assert record["output_sha256"] == _sha256(copy)
    assert record["rewrites"] == [vars(r) for r in report.rewrites]


def test_an_existing_copy_or_record_is_never_replaced(tmp_path, mapping):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    record = "settings.yaml" + conv.RECORD_SUFFIX
    stopped = (
        " without settings.toml, as a conversion that was stopped leaves it: "
        "delete it and convert again"
    )
    for existing, why in (("settings.toml", ""), (record, stopped)):
        (out / existing).write_text("kept", encoding="utf-8")
        report = conv.convert_file(source, out, mapping)
        assert report.status == "refused"
        assert report.problems == [f"{os.fspath(out / existing)} already exists{why}"]
        assert (out / existing).read_text(encoding="utf-8") == "kept"
        (out / existing).unlink()
    assert sorted(os.listdir(out)) == []


def test_the_original_is_never_the_output(tmp_path, mapping):
    source = tmp_path / "pile.json"
    text = _aged(_form_pile_json())
    source.write_text(text, encoding="utf-8")
    report = conv.convert_file(source, tmp_path, mapping)
    assert report.problems == ["the output would replace the original"]
    assert source.read_text(encoding="utf-8") == text


def test_an_interrupted_write_leaves_neither_copy_nor_record(tmp_path, mapping, monkeypatch):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    out = tmp_path / "out"
    real_link = os.link

    def link(src, dst):
        if Path(dst).name == "settings.toml":
            raise OSError(errno.ENOSPC, "disk full")
        real_link(src, dst)

    monkeypatch.setattr(conv.os, "link", link)
    with pytest.raises(OSError, match="disk full"):
        conv.convert_file(source, out, mapping)
    assert sorted(os.listdir(out)) == []
    assert source.read_text(encoding="utf-8") == SETTINGS
    # Starting again from the original succeeds.
    monkeypatch.setattr(conv.os, "link", real_link)
    assert conv.convert_file(source, out, mapping).status == "converted"


def _appears_after_the_check(monkeypatch, name: str) -> None:
    """Make another writer create ``name`` after convert_file has checked that it is absent."""
    real_mkstemp = conv.tempfile.mkstemp

    def mkstemp(*args, **kwargs):
        if kwargs.get("prefix") == f".{name}.":
            (Path(kwargs["dir"]) / name).write_text("written by another process", encoding="utf-8")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(conv.tempfile, "mkstemp", mkstemp)


def _without_hard_links(monkeypatch) -> None:
    """Make every hard link fail the way it does on a file system that has none."""

    def link(src, dst):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(conv.os, "link", link)


@pytest.fixture(params=[True, False], ids=["hard-links", "no-hard-links"])
def hard_links(request, monkeypatch) -> bool:
    """Run a test once with hard links and once on a file system without them."""
    if not request.param:
        _without_hard_links(monkeypatch)
    return request.param


@pytest.mark.parametrize("name", ["settings.toml", "settings.yaml" + conv.RECORD_SUFFIX])
def test_a_file_created_after_the_check_is_never_replaced(
    tmp_path, mapping, monkeypatch, name, hard_links
):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    out = tmp_path / "out"
    _appears_after_the_check(monkeypatch, name)
    report = conv.convert_file(source, out, mapping)
    assert report.status == "refused"
    assert report.problems == [f"{os.fspath(out / name)} already exists"]
    # The other writer's file is kept, and nothing of this conversion is left beside it.
    assert sorted(os.listdir(out)) == [name]
    assert (out / name).read_text(encoding="utf-8") == "written by another process"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_the_copy_and_its_record_keep_the_original_permissions(tmp_path, mapping, hard_links):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    # A temporary file is 0600, and a file created with the default mode never has an execute
    # bit whatever the umask, so neither write path reaches this mode without copying it.
    source.chmod(0o750)
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted"
    for written in (report.output, report.record):
        assert stat.S_IMODE(os.stat(written).st_mode) == 0o750, written


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_a_private_original_is_never_readable_more_broadly_while_it_is_copied(
    tmp_path, mapping, monkeypatch, hard_links
):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    source.chmod(0o600)
    # The mode of every file the converter opens for writing, read before any text goes in.
    created = []
    real_fdopen = os.fdopen

    def fdopen(fd, *args, **kwargs):
        created.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(conv.os, "fdopen", fdopen)
    previous = os.umask(0o022)
    try:
        report = conv.convert_file(source, tmp_path / "out", mapping)
    finally:
        os.umask(previous)
    assert report.status == "converted"
    # A temporary file for the record and one for the copy, then, without hard links, each
    # created again under its own name.
    assert len(created) == (2 if hard_links else 4), created
    assert all(mode & ~0o600 == 0 for mode in created), created
    for written in (report.output, report.record):
        assert stat.S_IMODE(os.stat(written).st_mode) == 0o600, written


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize("original", [0o400, 0o444], ids=["0400", "0444"])
def test_a_read_only_original_is_never_writable_more_broadly_while_it_is_copied(
    tmp_path, mapping, monkeypatch, hard_links, original
):
    # 0000 and 0200 are left out: the converter cannot read such an original, so it refuses
    # it before anything is written.
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    source.chmod(original)
    # The mode of each file at the moment text is written into it.
    while_written = []
    real_fdopen = os.fdopen

    class Recording:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def write(self, text):
            while_written.append(stat.S_IMODE(os.fstat(self._handle.fileno()).st_mode))
            return self._handle.write(text)

    def fdopen(fd, *args, **kwargs):
        return Recording(real_fdopen(fd, *args, **kwargs))

    monkeypatch.setattr(conv.os, "fdopen", fdopen)
    try:
        report = conv.convert_file(source, tmp_path / "out", mapping)
    finally:
        source.chmod(0o600)
    assert report.status == "converted", report.problems
    # The record and the copy, each written once more under its own name without hard links.
    assert while_written == [original] * (2 if hard_links else 4), while_written
    for written in (report.output, report.record):
        assert stat.S_IMODE(os.stat(written).st_mode) == original, written


@pytest.mark.skipif(not hasattr(os, "fchmod"), reason="the path form is the only one there")
def test_the_bits_are_set_on_the_open_file_never_through_its_name(
    tmp_path, mapping, monkeypatch, hard_links
):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")

    def chmod(*args, **kwargs):
        raise AssertionError("a name can be replaced by a link before chmod follows it")

    monkeypatch.setattr(conv.os, "chmod", chmod)
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted", report.problems


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_setuid_setgid_and_sticky_bits_are_not_copied(tmp_path, mapping, monkeypatch):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    source.chmod(0o750)
    # Many file systems refuse these bits to an unprivileged owner, so the original reports
    # them instead of carrying them.
    special = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX
    original = source.stat()
    real_fstat = os.fstat

    def fstat(fd):
        result = real_fstat(fd)
        if os.path.samestat(result, original):
            return os.stat_result((result.st_mode | special, *tuple(result)[1:]))
        return result

    monkeypatch.setattr(conv.os, "fstat", fstat)
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted"
    for written in (report.output, report.record):
        assert stat.S_IMODE(os.stat(written).st_mode) == 0o750, written


def test_a_file_system_without_hard_links_still_gets_the_copy_and_record(
    tmp_path, mapping, monkeypatch
):
    source = tmp_path / "settings.yaml"
    source.write_text(SETTINGS, encoding="utf-8")
    linked = conv.convert_file(source, tmp_path / "linked", mapping)
    _without_hard_links(monkeypatch)
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == linked.status == "converted"
    assert sorted(os.listdir(tmp_path / "out")) == sorted(os.listdir(tmp_path / "linked"))
    assert (tmp_path / "out" / "settings.toml").read_bytes() == (
        tmp_path / "linked" / "settings.toml"
    ).read_bytes()


def test_the_help_names_the_state_store_report(capsys):
    with pytest.raises(SystemExit) as exited:
        conv.main(["--help"])
    assert exited.value.code == 0
    assert "li state report-old-names" in " ".join(capsys.readouterr().out.split())


def test_unsupported_formats_and_empty_selections(tmp_path, mapping, capsys):
    source = tmp_path / "notes.txt"
    source.write_text(OLD_FORM, encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "refused" and report.format is None
    assert list(conv.convert_files([], tmp_path / "out", mapping)) == []
    assert conv.main(["convert", "--output-dir", str(tmp_path / "out")]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["files"] == []
    assert printed["converter_version"] == conv.CONVERTER_VERSION
    assert printed["mapping_sha256"] == conv.MAPPING_SHA256
    assert not (tmp_path / "out").exists()
    assert conv.main(["convert", "--output-dir", str(tmp_path / "out"), str(source)]) == 1


# Loading converted data

# A process of its own, in a folder with a stand-in for the package that has the class now.
_FRESH_LOAD = r"""
import json, sys
from lionagi.ln._utils import register_type_prefix
from lionagi.protocols.generic.element import Element

register_type_prefix("lionhub.")
with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
# 2.0 has no Pile class: what reads a collection 1.x saved reads each of its items.
try:
    items = [Element.from_dict(item) for item in data["collections"]]
    for item in items:
        json.loads(item.to_json())
except Exception as exc:
    print(json.dumps({"loaded": False, "error": str(exc)[:300]}))
else:
    print(json.dumps({
        "loaded": True,
        "lion_class": data["metadata"]["lion_class"],
        "item_type": sorted(data.get("item_type") or ()),
        "items": [[type(i).__module__ + "." + type(i).__qualname__, i.title] for i in items],
    }))
"""
_STAND_IN = """
from lionagi.protocols.generic.element import Element


class WorkForm(Element):
    title: str
    fields: dict
    values: dict
    status: str
    validation_errors: list
"""


def _load_fresh(path: Path, cwd: Path) -> dict:
    package = cwd / "lionhub" / "orchestration" / "work"
    package.mkdir(parents=True, exist_ok=True)
    (package / "form.py").write_text(_STAND_IN, encoding="utf-8")
    for folder in (package, package.parent, package.parent.parent):
        (folder / "__init__.py").touch()
    result = subprocess.run(
        [sys.executable, "-c", _FRESH_LOAD, os.fspath(path)],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_converted_data_loads_and_the_original_does_not(tmp_path, mapping):
    source = tmp_path / "pile.json"
    source.write_text(_aged(_form_pile_json()), encoding="utf-8")
    report = conv.convert_file(source, tmp_path / "out", mapping)
    assert report.status == "converted", report.problems

    original = _load_fresh(source, tmp_path)
    assert original["loaded"] is False, original
    assert OLD_FORM in original["error"]

    converted = _load_fresh(tmp_path / "out" / "pile.json", tmp_path)
    assert converted == {
        "loaded": True,
        "lion_class": PILE,
        "item_type": [NEW_FORM],
        "items": [[NEW_FORM, "names lionagi.work.form.WorkForm in text"]],
    }
