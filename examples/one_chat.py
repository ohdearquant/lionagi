"""One question to a model, for a machine that has lionagi and little else.

    python -I -B examples/one_chat.py --model anthropic/claude-haiku-5-5 --key-file KEY "What is a monad?"
    python examples/one_chat.py --model qwen3 --base-url http://127.0.0.1:11434/v1 "What is a monad?"

The answer goes to standard output and nothing else does. The exit code is 0 when it was printed, 1 when there is
none and 2 when the arguments are wrong. Nothing is written to disk, and the model's server is the only one called.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from functools import partial

from lionagi.backends.credentials import CredentialError, Key
from lionagi.conversation import Branch, iModel


def key_in(path: str) -> Key:
    """The key on the one line of a file that only its owner can read. No error says what the file holds."""
    with open(path, "rb") as file:
        if os.fstat(file.fileno()).st_mode & 0o077:
            raise CredentialError(f"{path}: other users can read it; chmod 600 it")
        lines = file.read().decode("ascii", errors="replace").splitlines()
    if len(lines) != 1 or not lines[0].strip():
        raise CredentialError(f"{path}: a key file holds one line, the key")
    return Key(lines[0].strip(), source=path)


async def chat(args: argparse.Namespace) -> str:
    key = partial(key_in, args.key_file) if args.key_file else None
    if key:
        key()  # a file that will not do is refused here, where the error may say why
    model = iModel(
        model=args.model,
        base_url=args.base_url,
        openai_compatible=args.base_url is not None,
        api_key=key,
        timeout=args.timeout,
    )
    return await Branch(chat_model=model, system=args.system).chat(args.question)


def main(given: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One question to a model.")
    parser.add_argument("question", help="what to ask, or - to read it from standard input")
    parser.add_argument(
        "--model", required=True, help="PROVIDER/MODEL, or a server's own name for it"
    )
    parser.add_argument(
        "--base-url",
        help="a server that speaks the OpenAI chat protocol; over http the key can be read on the way",
    )
    parser.add_argument(
        "--key-file", help="a file with the key; else the provider's variable is read"
    )
    parser.add_argument("--system", help="the system message")
    parser.add_argument(
        "--timeout", type=float, default=600.0, help="the seconds a request may take"
    )
    args = parser.parse_args(given)
    if args.question == "-":
        args.question = sys.stdin.read()
    if not args.question.strip():
        parser.error("there is no question")
    try:
        answer = asyncio.run(chat(args))
    except Exception as e:
        print(f"one_chat: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if not answer.strip():
        print("one_chat: the model's answer is empty", file=sys.stderr)
        return 1
    print(answer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
