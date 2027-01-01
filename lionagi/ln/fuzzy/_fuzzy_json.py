import json
import re
from typing import Any

from .._json_load import JSONDecodeError, json_loads

MAX_JSON_INPUT_SIZE = 10 * 1024 * 1024  # characters: a longer text is refused before it is read

# A text in either kind of quotes, a word outside of them, or a mark. Space between them is skipped. A quote
# that is never closed is a mark of its own. `*+` gives nothing back, so a long text takes no memory for a way back.
_TOKEN = re.compile(
    r""" "[^"\\]*+(?:\\.[^"\\]*+)*+" | '[^'\\]*+(?:\\.[^'\\]*+)*+' | [^\s"'{}\[\],:]+ | ["'{}\[\],:] """,
    re.DOTALL | re.VERBOSE,
)
# What may not stand in a JSON text as it is: a backslash with what follows it, a quote, a control character.
_IN_TEXT = re.compile(r'\\(u[0-9a-fA-F]{4}|.)|["\x00-\x1f]', re.DOTALL)
_CLOSES = {"{": "}", "[": "]"}
_WORDS = {"True": "true", "False": "false", "None": "null"}


def fuzzy_json(
    str_to_parse: str, /, *, max_size: int = MAX_JSON_INPUT_SIZE
) -> dict[str, Any] | list:
    """Read the JSON a model wrote, and repair what it often gets wrong: single quotes, keys without quotes,
    a comma before a closing bracket, closing brackets left out at the end, line breaks and backslashes inside
    a text, and Python's `True`, `False` and `None`. The texts themselves are kept as written.

    Raises ValueError for what is no JSON after that, and TypeError for JSON that is no object and no array."""
    if not isinstance(str_to_parse, str):
        raise TypeError("Input must be a string")
    if not str_to_parse.strip():
        raise ValueError("Input string is empty")
    if len(str_to_parse) > max_size:
        raise ValueError(
            f"Input size ({len(str_to_parse)} characters) exceeds maximum ({max_size} characters)"
        )
    try:
        result = json_loads(str_to_parse)
    except JSONDecodeError:
        try:
            result = json_loads(_repaired(str_to_parse))
        except ValueError as e:
            raise ValueError("Invalid JSON string") from e
    if not isinstance(result, dict | list):
        raise TypeError(
            f"fuzzy_json returns dict or list, got primitive type: {type(result).__name__}"
        )
    return result


def _repaired(text: str) -> str:
    out: list[str] = []
    missing: list[str] = []
    word = None  # the last part as it was written, when it is a word
    for found in _TOKEN.finditer(text):  # one by one: the first quote that is not closed ends it
        part = found[0]
        if part == ":" and word is not None and out[-2:-1] in (["{"], [","]):
            out[-1] = json.dumps(word)  # a word between `{` or `,` and `:` is a key
        word = None
        if part in _CLOSES:
            missing.append(_CLOSES[part])
        elif part in ("}", "]"):
            if not missing or missing.pop() != part:
                raise ValueError(f"{part!r} closes nothing")
            _drop_last_comma(out)
        elif part in ('"', "'"):
            raise ValueError("a text is not closed")
        elif part[0] in "\"'":
            part = f'"{_IN_TEXT.sub(_escaped, part[1:-1])}"'
        elif part not in (",", ":"):
            word, part = part, _WORDS.get(part, part)
        out.append(part)
    if missing:
        _drop_last_comma(out)
    return " ".join(out + missing[::-1])


def _drop_last_comma(out: list[str]) -> None:
    if out[-1] == "," and out[-2] not in _CLOSES:  # `{,}` stays as it is, and is refused
        out.pop()


def _escaped(found: re.Match[str]) -> str:
    after = found[1]
    if after is None:
        return json.dumps(found[0])[1:-1]
    if after == "'":
        return after
    if len(after) == 5 or after in '"\\/bfnrt':
        return found[0]
    return "\\\\" + json.dumps(after)[1:-1]
