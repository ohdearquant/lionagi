"""How many tokens a text is, with the encoding and without it."""

import pytest
import tiktoken

from lionagi.ln import _tokens
from lionagi.ln._tokens import count_tokens


@pytest.mark.parametrize("text", ["", "one two three", "<|endoftext|>", "数一数"])
def test_the_tokens_of_a_text(text):
    encoding = tiktoken.get_encoding("o200k_base")
    assert count_tokens(text) == len(encoding.encode(text, disallowed_special=()))


def test_without_the_encoding_the_length_is_counted_and_the_file_is_asked_for_once(
    monkeypatch, caplog
):
    asked = []

    def unavailable(name):
        asked.append(name)
        raise OSError("no route to the file")

    monkeypatch.setattr(tiktoken, "get_encoding", unavailable)
    _tokens._encoding.cache_clear()
    try:
        assert [count_tokens(t) for t in ("", "a", "four", "fives", "数" * 4)] == [0, 1, 1, 2, 3]
    finally:
        _tokens._encoding.cache_clear()
    assert asked == ["o200k_base"]
    (said,) = caplog.messages
    assert "OSError" in said and "no route" not in said
