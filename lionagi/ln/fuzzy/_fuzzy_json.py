import contextlib
import json
import re
from typing import Any

from .._json_load import JSONDecodeError, json_loads

# Security limit: caps input size to avoid memory exhaustion during parsing/regex ops.
MAX_JSON_INPUT_SIZE = 10 * 1024 * 1024  # 10 MB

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
    str_to_parse: str,
    /,
    *,
    max_size: int = MAX_JSON_INPUT_SIZE,
) -> dict[str, Any] | list:
    """Parse nearly-valid LLM JSON (single quotes, trailing commas, unquoted keys) via 5-step fallback pipeline; returns dict or list only."""
    _check_valid_str(str_to_parse, max_size=max_size)

    # 1. Direct attempt
    with contextlib.suppress(JSONDecodeError):
        return _validate_return_type(json_loads(str_to_parse))

    # 2. State-machine cleaning (preserves string content)
    cleaned = _clean_json_string_safe(str_to_parse)
    with contextlib.suppress(JSONDecodeError):
        return _validate_return_type(json_loads(cleaned))

    # 3. Token by token, each text kept as written
    with contextlib.suppress(ValueError):
        return _validate_return_type(json_loads(_repaired(str_to_parse)))

    # 4. Regex-based cleaning fallback
    cleaned_regex = _clean_json_string(str_to_parse.replace("'", '"'))
    with contextlib.suppress(JSONDecodeError):
        return _validate_return_type(json_loads(cleaned_regex))

    # 5. Try fixing brackets (on best cleaned result)
    for candidate in (cleaned, cleaned_regex):
        fixed = fix_json_string(candidate)
        with contextlib.suppress(JSONDecodeError):
            return _validate_return_type(json_loads(fixed))

    # If all attempts fail
    raise ValueError("Invalid JSON string")


def _check_valid_str(
    str_to_parse: str,
    /,
    *,
    max_size: int = MAX_JSON_INPUT_SIZE,
) -> None:
    """Raise TypeError if not a string, ValueError if empty or exceeds max_size."""
    if not isinstance(str_to_parse, str):
        raise TypeError("Input must be a string")
    if not str_to_parse.strip():
        raise ValueError("Input string is empty")
    if len(str_to_parse) > max_size:
        msg = (
            f"Input size ({len(str_to_parse)} bytes) exceeds maximum "
            f"({max_size} bytes). This limit prevents memory exhaustion."
        )
        raise ValueError(msg)


def _validate_return_type(
    result: Any,
) -> dict[str, Any] | list:
    """Return result if dict or list; raise TypeError for bare primitives."""
    if isinstance(result, dict | list):
        return result

    raise TypeError(f"fuzzy_json returns dict or list, got primitive type: {type(result).__name__}")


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
            if out[-1] == ",":
                out.pop()
        elif part in ('"', "'"):
            raise ValueError("a text is not closed")
        elif part[0] in "\"'":
            part = f'"{_IN_TEXT.sub(_escaped, part[1:-1])}"'
        elif part not in (",", ":"):
            word, part = part, _WORDS.get(part, part)
        out.append(part)
    return " ".join(out + missing[::-1])


def _escaped(found: re.Match[str]) -> str:
    after = found[1]
    if after is None:
        return json.dumps(found[0])[1:-1]
    if after == "'":
        return after
    if len(after) == 5 or after in '"\\/bfnrt':
        return found[0]
    return "\\\\" + json.dumps(after)[1:-1]


def _clean_json_string_safe(s: str) -> str:
    """State-machine cleaner that converts single-quoted strings, strips trailing commas, and quotes bare keys."""
    result: list[str] = []
    pos = 0
    length = len(s)

    while pos < length:
        char = s[pos]

        if char == "'":  # Convert single-quoted string to double-quoted
            result.append('"')
            pos += 1
            while pos < length:
                inner_char = s[pos]
                if inner_char == "\\":  # Escape sequence
                    if pos + 1 < length:
                        next_char = s[pos + 1]
                        if next_char == "'":  # \' -> apostrophe
                            result.append("'")
                            pos += 2
                            continue
                        result.append(inner_char)
                        result.append(next_char)
                        pos += 2
                        continue
                    result.append(inner_char)
                    pos += 1
                    continue
                if inner_char == "'":  # End single-quoted string
                    result.append('"')
                    pos += 1
                    break
                if inner_char == '"':  # Escape inner double quotes
                    result.append('\\"')
                    pos += 1
                    continue
                result.append(inner_char)
                pos += 1
            continue

        if char == '"':  # Pass through double-quoted strings
            result.append(char)
            pos += 1
            while pos < length:
                inner_char = s[pos]
                if inner_char == "\\":  # Copy escape sequences
                    result.append(inner_char)
                    if pos + 1 < length:
                        pos += 1
                        result.append(s[pos])
                    pos += 1
                    continue
                result.append(inner_char)
                if inner_char == '"':
                    pos += 1
                    break
                pos += 1
            continue

        if char in "{,":  # Handle unquoted keys and trailing commas
            if char == ",":  # Check for trailing comma
                lookahead = pos + 1
                while lookahead < length and s[lookahead] in " \t\n\r":
                    lookahead += 1
                if lookahead < length and s[lookahead] in "]}":
                    pos += 1  # Skip trailing comma
                    continue

            result.append(char)
            pos += 1

            # Skip whitespace
            while pos < length and s[pos] in " \t\n\r":
                result.append(s[pos])
                pos += 1

            if pos < length and s[pos] not in "\"'{[":  # Unquoted key
                key_start = pos
                while pos < length and (s[pos].isalnum() or s[pos] == "_"):
                    pos += 1
                if pos < length and key_start < pos:
                    key_end = pos
                    while pos < length and s[pos] in " \t\n\r":
                        pos += 1
                    if pos < length and s[pos] == ":":
                        key = s[key_start:key_end]
                        result.append(f'"{key}"')
                        continue
                    else:
                        pos = key_start  # Not a key, restore
            continue

        result.append(char)
        pos += 1

    return "".join(result).strip()


def _clean_json_string(s: str) -> str:
    """Basic normalization: replace unescaped single quotes, trim spaces, ensure keys are quoted."""
    # Replace unescaped single quotes with double quotes
    # '(?<!\\)'" means a single quote not preceded by a backslash
    s = re.sub(r"(?<!\\)'", '"', s)
    # Collapse multiple whitespaces
    s = re.sub(r"\s+", " ", s)
    # Remove trailing commas before closing brackets/braces
    s = re.sub(r",\s*([}\]])", r"\1", s)
    # Ensure keys are quoted
    # This attempts to find patterns like { key: value } and turn them into {"key": value}
    s = re.sub(r'([{,])\s*([^"\s]+)\s*:', r'\1"\2":', s)
    return s.strip()


def fix_json_string(str_to_parse: str, /) -> str:
    """Try to fix JSON string by ensuring brackets are matched properly."""
    if not str_to_parse:
        raise ValueError("Input string is empty")

    brackets = {"{": "}", "[": "]"}
    open_brackets = []
    pos = 0
    length = len(str_to_parse)

    while pos < length:
        char = str_to_parse[pos]

        if char == "\\":
            pos += 2  # Skip escaped chars
            continue

        if char == '"':
            pos += 1
            # skip string content
            while pos < length:
                if str_to_parse[pos] == "\\":
                    pos += 2
                    continue
                if str_to_parse[pos] == '"':
                    pos += 1
                    break
                pos += 1
            continue

        if char in brackets:
            open_brackets.append(brackets[char])
        elif char in brackets.values():
            if not open_brackets:
                # Better to raise than guess at the intended structure.
                raise ValueError("Extra closing bracket found.")
            if open_brackets[-1] != char:
                raise ValueError("Mismatched brackets.")
            open_brackets.pop()

        pos += 1

    if open_brackets:
        str_to_parse += "".join(reversed(open_brackets))

    return str_to_parse
