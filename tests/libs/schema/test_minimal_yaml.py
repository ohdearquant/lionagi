"""Tests for minimal_yaml utility."""

import enum
import itertools
import json
import random
import re
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import pytest
import yaml

from lionagi.libs.schema.minimal_yaml import minimal_yaml


class TestBasicConversion:
    def test_simple_dict(self):
        data = {"name": "John", "age": 30}
        result = minimal_yaml(data)

        assert "name: John" in result
        assert "age: 30" in result
        assert isinstance(result, str)

    def test_simple_list(self):
        data = ["apple", "banana", "cherry"]
        result = minimal_yaml(data)

        assert "- apple" in result
        assert "- banana" in result
        assert "- cherry" in result

    def test_nested_dict(self):
        data = {"person": {"name": "John", "age": 30}}
        result = minimal_yaml(data)

        assert "person:" in result
        assert "name: John" in result
        assert "age: 30" in result

    def test_list_of_dicts(self):
        data = [{"name": "John", "age": 30}, {"name": "Jane", "age": 25}]
        result = minimal_yaml(data)

        assert "- name: John" in result
        assert "age: 30" in result
        assert "- name: Jane" in result
        assert "age: 25" in result

    def test_dict_with_list_values(self):
        data = {"fruits": ["apple", "banana"], "colors": ["red", "yellow"]}
        result = minimal_yaml(data)

        assert "fruits:" in result
        assert "- apple" in result
        assert "- banana" in result
        assert "colors:" in result

    def test_scalar_values(self):
        # String
        assert "hello" in minimal_yaml({"value": "hello"})

        # Integer
        assert "42" in minimal_yaml({"value": 42})

        # Float
        assert "3.14" in minimal_yaml({"value": 3.14})

        # Boolean
        assert "true" in minimal_yaml({"value": True})


class TestPruning:
    def test_none_values_removed(self):
        data = {"name": "John", "age": None, "active": True}
        result = minimal_yaml(data, drop_empties=True)

        assert "name: John" in result
        assert "active: true" in result
        assert "age" not in result

    def test_empty_string_removed(self):
        data = {"name": "John", "email": "", "phone": "123"}
        result = minimal_yaml(data, drop_empties=True)

        assert "name: John" in result
        assert "phone:" in result
        assert "email" not in result

    def test_whitespace_only_string_removed(self):
        data = {"name": "John", "comment": "   ", "city": "NYC"}
        result = minimal_yaml(data, drop_empties=True)

        assert "name: John" in result
        assert "city: NYC" in result
        assert "comment" not in result

    def test_empty_list_removed(self):
        data = {"items": [], "name": "John"}
        result = minimal_yaml(data, drop_empties=True)

        assert "name: John" in result
        assert "items" not in result

    def test_empty_dict_removed(self):
        data = {"person": {}, "valid": "data"}
        result = minimal_yaml(data, drop_empties=True)

        assert "valid: data" in result
        assert "person" not in result

    def test_zero_preserved(self):
        data = {"count": 0, "total": 100}
        result = minimal_yaml(data, drop_empties=True)

        assert "count: 0" in result
        assert "total: 100" in result

    def test_false_preserved(self):
        data = {"active": False, "verified": True}
        result = minimal_yaml(data, drop_empties=True)

        assert "active: false" in result
        assert "verified: true" in result

    def test_recursive_pruning(self):
        data = {"outer": {"inner": {"value": None, "empty": ""}, "name": "test"}}
        result = minimal_yaml(data, drop_empties=True)

        assert "name: test" in result
        assert "value" not in result
        assert "empty" not in result

    def test_list_pruning(self):
        data = {"items": ["valid", "", None, "another"]}
        result = minimal_yaml(data, drop_empties=True)

        assert "- valid" in result
        assert "- another" in result
        # Empty strings and None should be removed from list

    def test_drop_empties_false(self):
        data = {"name": "John", "age": None, "email": ""}
        result = minimal_yaml(data, drop_empties=False)

        assert "name: John" in result
        assert "age:" in result  # None should appear
        assert "email:" in result  # Empty string should appear


class TestMultilineStrings:
    def test_multiline_string_uses_block_scalar(self):
        data = {"description": "Line 1\nLine 2\nLine 3"}
        result = minimal_yaml(data)

        assert "description: |" in result
        assert "Line 1" in result
        assert "Line 2" in result
        assert "Line 3" in result

    def test_single_line_string_plain_style(self):
        data = {"description": "Single line"}
        result = minimal_yaml(data)

        assert "description: Single line" in result
        assert "|" not in result

    def test_multiline_preserves_content(self):
        data = {"text": "First line\nSecond line with spaces\nThird line\n\nFifth line"}
        result = minimal_yaml(data)

        assert "text: |" in result
        assert "First line" in result
        assert "Second line with spaces" in result

    @pytest.mark.parametrize(
        "text",
        [
            "def f():\n\treturn 1\n",
            "space before a break  \nnext line\n",
            "a trailing space inside \nlast",
            "caf\u00e9\tna\u00efve\nnext\n",
            "max \U0010ffff\tcode point\nnext\n",
        ],
        ids=[
            "tab",
            "space-before-break",
            "inner-trailing-space",
            "non-ascii-tab",
            "max-code-point",
        ],
    )
    def test_multiline_whitespace_keeps_block_scalar(self, text):
        result = minimal_yaml({"text": text})

        assert result.startswith("text: |")
        for line in text.split("\n"):
            if line:
                assert "  " + line in result
        assert yaml.safe_load(result) == {"text": text}

    @pytest.mark.parametrize(
        "text",
        [
            "ends with a space\nlast ",
            "ends with a tab\nlast\t",
            "space then breaks \n\n",
            "wide\nspace\u3000",
        ],
        ids=["space", "tab", "space-then-breaks", "ideographic-space"],
    )
    def test_multiline_text_ending_in_whitespace_stays_quoted(self, text):
        # Callers strip the rendered document, which would cut the whitespace off a block.
        result = minimal_yaml({"text": text}).strip()

        assert result.startswith('text: "')
        assert yaml.safe_load(result) == {"text": text}

    @pytest.mark.parametrize(
        "text",
        [
            "red \x1b[31mtext\nnext\n",
            "a\rb: injected\nc\n",
            "Windows line\r\nendings\r\n",
            "bom \ufeff\tinside\nnext\n",
            "next line\x85here\nend\n",
            "a\x9fb\nc\n",
        ],
        ids=["escape-code", "lone-cr", "crlf", "byte-order-mark", "next-line", "c1-control"],
    )
    def test_multiline_unsafe_character_stays_quoted(self, text):
        result = minimal_yaml({"text": text})

        assert result.startswith('text: "')
        assert yaml.safe_load(result) == {"text": text}

    @pytest.mark.parametrize(
        "text",
        ["line\u2028sep\tx\nnext\n", "para\u2029graph \nnext\n"],
        ids=["line-separator", "paragraph-separator"],
    )
    def test_multiline_unicode_line_separator_keeps_block_scalar(self, text):
        result = minimal_yaml({"text": text})

        assert result.startswith("text: |")
        assert yaml.safe_load(result) == {"text": text}

    def test_nested_multiline_value_keeps_block_scalar(self):
        data = {"tools": [{"name": "run", "body": "def f():\n\treturn 1\n"}]}
        result = minimal_yaml(data)

        assert "  body: |\n    def f():\n    \treturn 1\n" in result
        assert yaml.safe_load(result) == data

    @pytest.mark.parametrize(
        "text",
        ["a\x85b", "a\u2028b", "a\u2029b"],
        ids=["next-line", "line-separator", "paragraph-separator"],
    )
    def test_line_break_without_line_feed_is_double_quoted(self, text):
        result = minimal_yaml({"text": text})

        assert result.startswith('text: "')
        assert yaml.safe_load(result) == {"text": text}

    def test_multiline_key_keeps_block_scalar(self):
        data = {"a\tb\nc": "v"}
        result = minimal_yaml(data)

        assert result.startswith("? |")
        assert yaml.safe_load(result) == data

    def test_text_round_trips_exactly(self):
        alphabet = "a \t\r\n:'\x85\u2028"
        texts = [
            "".join(chars) for n in range(1, 5) for chars in itertools.product(alphabet, repeat=n)
        ]
        assert len(texts) > 4000

        for text in texts:
            result = minimal_yaml({"t": text}, drop_empties=False)
            assert yaml.safe_load(result) == {"t": text}, (text, result)
            if not text.endswith("\n"):
                # Callers strip the document; only trailing line feeds may be lost to that.
                assert yaml.safe_load(result.strip()) == {"t": text}, (text, result)


class TestNestedStructures:
    def test_deeply_nested_dict(self):
        data = {"level1": {"level2": {"level3": {"level4": {"value": "deep"}}}}}
        result = minimal_yaml(data)

        assert "level1:" in result
        assert "level2:" in result
        assert "level3:" in result
        assert "level4:" in result
        assert "value: deep" in result

    def test_complex_nested_structure(self):
        data = {
            "project": {
                "name": "test",
                "settings": {"debug": True, "features": ["a", "b", "c"]},
                "metadata": {"created": "2024", "tags": ["tag1", "tag2"]},
            }
        }
        result = minimal_yaml(data)

        assert "project:" in result
        assert "name: test" in result
        assert "debug: true" in result
        assert "- a" in result

    def test_nested_lists(self):
        data = {"matrix": [[1, 2, 3], [4, 5, 6], [7, 8, 9]]}
        result = minimal_yaml(data)

        assert "matrix:" in result
        # Nested lists should be represented

    def test_list_of_nested_dicts(self):
        data = {
            "users": [
                {"name": "John", "settings": {"theme": "dark"}},
                {"name": "Jane", "settings": {"theme": "light"}},
            ]
        }
        result = minimal_yaml(data)

        assert "users:" in result
        assert "name: John" in result
        assert "theme: dark" in result


class TestJsonStringInput:
    def test_json_string_parsed(self):
        json_str = json.dumps({"name": "John", "age": 30})
        result = minimal_yaml(json_str)

        assert "name: John" in result
        assert "age: 30" in result

    def test_json_string_with_nested_data(self):
        data = {"person": {"name": "John", "contacts": ["email", "phone"]}}
        json_str = json.dumps(data)
        result = minimal_yaml(json_str)

        assert "person:" in result
        assert "name: John" in result
        assert "contacts:" in result

    def test_dict_input_not_parsed_as_json(self):
        data = {"name": "John", "age": 30}
        result = minimal_yaml(data)

        # Should work directly without JSON parsing
        assert "name: John" in result
        assert "age: 30" in result


class TestEdgeCases:
    def test_empty_input(self):
        result = minimal_yaml({})

        assert result.strip() == "{}"

    def test_single_key_dict(self):
        data = {"key": "value"}
        result = minimal_yaml(data)

        assert "key: value" in result

    def test_numeric_keys(self):
        data = {1: "one", 2: "two", 3: "three"}
        result = minimal_yaml(data)

        assert isinstance(result, str)
        # Numeric keys should be converted

    def test_special_characters_in_strings(self):
        data = {"text": "Hello: world, with-special_chars!"}
        result = minimal_yaml(data)

        assert "text:" in result
        assert isinstance(result, str)

    def test_unicode_characters(self):
        data = {"name": "José", "city": "São Paulo", "emoji": "🎉"}
        result = minimal_yaml(data, drop_empties=False)

        assert "name: José" in result
        assert "São Paulo" in result
        # Unicode should be preserved

    def test_very_large_numbers(self):
        data = {"big": 999999999999999999, "small": 0.000000001}
        result = minimal_yaml(data)

        assert isinstance(result, str)
        # Large numbers should be represented

    def test_boolean_values(self):
        data = {"enabled": True, "disabled": False}
        result = minimal_yaml(data)

        assert "enabled: true" in result
        assert "disabled: false" in result

    def test_null_value_explicit(self):
        data = {"value": None}
        result = minimal_yaml(data, drop_empties=False)

        assert "value:" in result

    def test_mixed_type_list(self):
        data = {"mixed": [1, "two", 3.0, True, None]}
        result = minimal_yaml(data)

        assert "mixed:" in result
        assert isinstance(result, str)

    def test_tuple_handling(self):
        data = {"coords": (1, 2, 3)}
        result = minimal_yaml(data, drop_empties=False)

        # Tuples should be converted to lists in YAML
        assert isinstance(result, str)

    def test_set_handling(self):
        data = {"tags": {"tag1", "tag2", "tag3"}}
        result = minimal_yaml(data, drop_empties=False)

        # Sets should be converted
        assert isinstance(result, str)

    def test_nested_empty_collections_pruned(self):
        data = {
            "outer": {
                "inner1": {"deep": {}},
                "inner2": {"deep": []},
                "valid": "data",
            }
        }
        result = minimal_yaml(data, drop_empties=True)

        assert "valid: data" in result
        # inner1 and inner2 should be completely removed since they only contain empties


class TestNoAliases:
    def test_repeated_objects_no_aliases(self):
        shared_list = [1, 2, 3]
        data = {"list1": shared_list, "list2": shared_list}

        result = minimal_yaml(data)

        # Should not contain alias markers (&id, *id)
        assert "&" not in result or "&" not in result.split(":")[0]
        assert "*" not in result or "*" not in result.split(":")[0]

    def test_repeated_dicts_no_aliases(self):
        shared_dict = {"key": "value"}
        data = {"dict1": shared_dict, "dict2": shared_dict}

        result = minimal_yaml(data)

        # Should not contain alias markers
        assert isinstance(result, str)


class TestReturnType:
    def test_returns_string(self):
        result = minimal_yaml({"key": "value"})

        assert isinstance(result, str)

    def test_output_is_valid_yaml(self):
        import yaml

        data = {"name": "John", "age": 30, "items": ["a", "b", "c"]}
        result = minimal_yaml(data)

        # Should be parseable
        parsed = yaml.safe_load(result)
        assert isinstance(parsed, dict)

    def test_roundtrip_consistency(self):
        import yaml

        data = {
            "name": "John",
            "age": 30,
            "active": True,
            "score": 0,
            "items": ["a", "b", "c"],
        }

        yaml_str = minimal_yaml(data, drop_empties=False)
        parsed = yaml.safe_load(yaml_str)

        assert parsed["name"] == data["name"]
        assert parsed["age"] == data["age"]
        assert parsed["active"] == data["active"]
        assert parsed["score"] == data["score"]
        assert parsed["items"] == data["items"]


class TestPruningHelpers:
    def test_empty_tuple_removed(self):
        data = {"items": (), "valid": "data"}
        result = minimal_yaml(data, drop_empties=True)

        assert "valid: data" in result
        assert "items" not in result

    def test_empty_set_removed(self):
        data = {"tags": set(), "name": "test"}
        result = minimal_yaml(data, drop_empties=True)

        assert "name: test" in result
        assert "tags" not in result

    def test_nested_list_pruning(self):
        data = {"items": [["valid"], [], ["another"], None]}
        result = minimal_yaml(data, drop_empties=True)

        # Should remove empty nested list and None
        assert "- - valid" in result or "- valid" in result
        assert isinstance(result, str)


# What a reader of YAML 1.1 could take for something else, and what the writer has to put in quotes or in a block.
TEXTS = [
    *(
        "yes",
        "No",
        "null",
        "~",
        "true",
        "1e3",
        "1.5e+3",
        ".5",
        "0x1F",
        "0b1",
        "010",
        "12:30:45",
        "1:2.5",
    ),
    *(
        "2024-01-01",
        "2024-1-1 10:00:00",
        "2024-01-01T10:00:00Z",
        "<<",
        "=",
        ".inf",
        "-.INF",
        ".nan",
    ),
    *("---", "--- a", "...", "- a", "-", "?", "? a", "a: b", "a:", ": a", ":a", "a #b", "a#b"),
    *("", " ", "\n", "\n\n", " a\nb", "a\n", "a\n\n", "a\n ", "x\n\u2028", "\u2028a\nb\u2028"),
    *("k" * 122, "k" * 123, "k" * 200),
]
CHARACTERS = (
    "ab \t\n\r:-#?,[]{}&*!|>'\"%@`~=<.0123456789_xeE+\\TZ\x00\x07\x1b\x7f\x85\xa0\u2028\u2029\u3000"
    "\ufeff\ufffe\ufffd\u00e9\u4e2d\U0001f389\U0010ffff"
)
LEAVES = [None, True, False, 0, -1, 10**30, 1.0, -0.0, 1e16, 1e-7, 1.5e-9, 1e100]
LEAVES += [float("inf"), float("-inf"), float("nan")]


class _Reference(yaml.SafeDumper):
    """The dumper that wrote what a model read in 1.x."""

    def ignore_aliases(self, data):
        return True

    def analyze_scalar(self, scalar):
        analysis = super().analyze_scalar(scalar)
        if analysis.multiline:
            unsafe = r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\ufeff\ufffe\uffff]|[^\S\n]\n*\Z"
            analysis.allow_block = not re.search(unsafe, scalar)
            analysis.allow_single_quoted = False
        return analysis


_Reference.add_representer(
    str,
    lambda dumper, text: dumper.represent_scalar(
        "tag:yaml.org,2002:str", text, style="|" if "\n" in text else None
    ),
)


def _reference(value):
    return yaml.dump(
        value,
        Dumper=_Reference,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=2**31 - 1,
    )


def _text(r):
    if r.random() < 0.45:
        return r.choice(TEXTS)
    return "".join(r.choice(CHARACTERS) for _ in range(r.randint(0, 9)))


def _value(r, depth):
    kind = r.random()
    if depth == 0 or kind < 0.35:
        return (
            _text(r) if r.random() < 0.6 else r.choice([*LEAVES, r.random(), r.randint(-9, 10**9)])
        )
    size = range(r.randint(0, 3))
    if kind < 0.7:
        return {
            _text(r) if r.random() < 0.9 else r.randint(-9, 99): _value(r, depth - 1) for _ in size
        }
    held = [_value(r, depth - 1) for _ in size]
    return tuple(held) if kind > 0.95 else held


class TestSameTextAsPyYAML:
    def test_each_text_alone_in_a_list_as_a_value_and_as_a_key(self):
        texts = [
            *TEXTS,
            *CHARACTERS,
            *(f"a{c}b" for c in CHARACTERS),
            *(f"a\n{c}b" for c in CHARACTERS),
        ]
        for text in texts:
            for value in ([text], {"k": text}, {text: "v"}, [[text], {"k": [text]}]):
                assert minimal_yaml(value, drop_empties=False) == _reference(value), repr(value)

    @pytest.mark.parametrize("seed", range(4))
    def test_values_of_any_depth(self, seed):
        r = random.Random(seed)
        for _ in range(5000):
            value = _value(r, 4)
            if not isinstance(value, str):  # a text is read as JSON
                assert minimal_yaml(value, drop_empties=False) == _reference(value), repr(value)


class _Color(enum.Enum):
    RED = "red"


class TestWhatTheWriterDoesNotKnow:
    @pytest.mark.parametrize(
        ("value", "text"),
        [
            (datetime(2024, 1, 1), '"2024-01-01T00:00:00"'),
            ({"b", "a"}, '["a","b"]'),
            (b"abc\xff", '"YWJj/w=="'),
            ({True: 1, "at": {"on": b"abc"}}, '{"true":1,"at":{"on":"YWJj"}}'),
            (_Color.RED, '"red"'),
            (Decimal("1.5"), '"1.5"'),
            (UUID(int=1), '"00000000-0000-0000-0000-000000000001"'),
        ],
        ids=["date", "set", "bytes", "mapping", "enum", "decimal", "uuid"],
    )
    def test_is_json_in_its_place(self, value, text):
        written = minimal_yaml({"note": "a\nb", "items": [value, 1], "held": value})

        assert written == f"note: |-\n  a\n  b\nitems:\n- {text}\n- 1\nheld: {text}\n"

    def test_a_value_that_json_has_no_form_for_raises(self):
        with pytest.raises(TypeError):
            minimal_yaml({"held": object()})


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
