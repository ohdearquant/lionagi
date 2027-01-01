"""How many tokens a text is."""

import logging
from functools import cache
from typing import Any

__all__ = ("count_tokens",)

logger = logging.getLogger(__name__)

_BYTES = 4  # of ordinary text to a token, where no encoding can be read


@cache
def _encoding() -> Any:
    """`o200k_base`, or None for the rest of the process where its file is not held and can not be fetched."""
    import tiktoken  # which fetches the file the first time a machine needs it

    try:
        return tiktoken.get_encoding("o200k_base")
    except Exception as e:
        logger.warning(
            "tokens are estimated from the length of a text: the o200k_base encoding could not be loaded (%s)",
            type(e).__name__,
        )
        return None


def count_tokens(text: str) -> int:
    """The `o200k_base` tokens of `text`, or a quarter of its bytes where the encoding can not be loaded.

    It is an estimate for every model that reads another encoding."""
    encoding = _encoding()
    if encoding is None:
        return -(-len(text.encode("utf-8", "replace")) // _BYTES)
    return len(encoding.encode(text, disallowed_special=()))
