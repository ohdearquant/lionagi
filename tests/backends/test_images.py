"""How each backend writes an input that holds images (ADR-0158 D7), and that one whose program is handed
text refuses it."""

import asyncio
import json

import pytest

from lionagi.backends import CATALOG, _transport
from lionagi.backends.claude_code import ClaudeCode, ClaudeCodeError, ClaudeCodeSession
from lionagi.backends.codex import Codex, CodexError, CodexSession
from lionagi.runtime import Image, Message
from lionagi.runtime.record import IMAGE_TOKENS, parts_text

PNG = Image("data:image/png;base64,iVBORw0KGgo=", detail="high")
JPG = Image("data:image/jpg;base64,AAAA")
CAT = Image("https://example.com/cat.png", detail="low")
PROVIDERS = tuple(p.key for p in CATALOG.providers)
CHAT = tuple(k for k in PROVIDERS if k not in ("openai_responses", "gemini", "anthropic"))


def asked(*parts) -> Message:
    return Message("user", parts_text(parts), parts=parts)


def body(provider: str, *messages: Message) -> dict:
    model = "claude-haiku-5-5" if provider == "anthropic" else "m"
    return CATALOG.resolve(provider, model, max_input_tokens=None).backend.body(list(messages))


VIEW = (
    Message("system", "Be brief."),
    asked("what is this?", PNG, CAT),
    Message("assistant", "a cat"),
    Message("user", "sure?"),
)


@pytest.mark.parametrize("provider", CHAT)
def test_chat_completions(provider):
    assert body(provider, *VIEW)["messages"] == [
        {"role": "system", "content": "Be brief."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "image_url", "image_url": {"url": PNG.url, "detail": "high"}},
                {"type": "image_url", "image_url": {"url": CAT.url, "detail": "low"}},
            ],
        },
        {"role": "assistant", "content": "a cat"},
        {"role": "user", "content": "sure?"},
    ]


def test_openai_responses():
    assert body("openai_responses", *VIEW)["input"] == [
        {"type": "message", "role": "system", "content": "Be brief."},
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "what is this?"},
                {"type": "input_image", "image_url": PNG.url, "detail": "high"},
                {"type": "input_image", "image_url": CAT.url, "detail": "low"},
            ],
        },
        {"type": "message", "role": "assistant", "content": "a cat"},
        {"type": "message", "role": "user", "content": "sure?"},
    ]


def test_anthropic_marks_the_last_block_an_image_too():
    mark = {"type": "ephemeral", "ttl": "5m"}
    png = {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
    jpg = {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}
    cat = {"type": "url", "url": CAT.url}
    assert body("anthropic", *VIEW)["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "image", "source": png},
                {"type": "image", "source": cat},
            ],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "a cat"}]},
        {"role": "user", "content": [{"type": "text", "text": "sure?", "cache_control": mark}]},
    ]
    assert body("anthropic", asked("look", JPG))["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image", "source": jpg, "cache_control": mark},
            ],
        }
    ]


def test_gemini_joins_one_sides_messages_with_their_images():
    assert body("gemini", *VIEW[:2], Message("user", "sure?"))["contents"] == [
        {
            "role": "user",
            "parts": [
                {"text": "what is this?"},
                {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}},
                {"fileData": {"fileUri": CAT.url, "mimeType": "image/png"}},
                {"text": "sure?"},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("address", "told"),
    [
        ("https://example.com/a.b/cat.JPG?size=2.png#x.gif", {"mimeType": "image/jpeg"}),
        ("https://example.com/cat.jpeg", {"mimeType": "image/jpeg"}),
        ("https://example.com/cat.gif#top", {"mimeType": "image/gif"}),
        ("http://example.com/cat.webp", {"mimeType": "image/webp"}),
        # an address that does not tell is sent without one, and never with a guess
        ("https://example.com/cat", {}),
        ("https://example.com/cat.png/large", {}),
        ("https://example.com/picture?name=cat.png", {}),
        ("https://example.com/cat.svg", {}),
        ("https://[::1/cat", {}),
    ],
)
def test_gemini_is_told_the_media_type_an_address_ends_in(address, told):
    (content,) = body("gemini", asked(Image(address)))["contents"]
    assert content["parts"] == [{"fileData": {"fileUri": address, **told}}]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_every_provider_of_the_catalog_says_it_sends_images_and_sends_each(provider):
    model = "claude-haiku-5-5" if provider == "anthropic" else "m"
    assert CATALOG.resolve(provider, model).backend.images is True
    sent = json.dumps(body(provider, asked(PNG, JPG, CAT)))
    assert all(sent.count(held) == 1 for held in ("iVBORw0KGgo=", "AAAA", CAT.url))


# --- the size of a request ---------------------------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_picture_is_counted_at_a_fixed_size_and_never_as_text(provider):
    large = Image("data:image/png;base64," + "A" * 200_000)
    # each body ends with the same text part, so the two differ by the images alone
    plain, held = body(provider, asked("look")), body(provider, asked(large, CAT, "look"))
    _, alone = _transport._input_estimate(plain, 100_000, 1.0)
    assert _transport._input_estimate(held, 100_000, 1.0) == (None, alone + 2 * IMAGE_TOKENS)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_counted_request_adds_its_images_and_calibrates_nothing(provider):
    text = "word " * 5_000
    counted, alone = _transport._input_estimate(body(provider, asked(text)), 100_000, 2.0)
    assert alone == 2 * counted
    estimate = _transport._input_estimate(body(provider, asked(PNG, text)), 100_000, 2.0)
    assert estimate == (None, alone + IMAGE_TOKENS)


def test_a_small_request_whose_images_pass_the_ceiling_is_counted_and_refused():
    _, estimate = _transport._input_estimate(body("openai", asked("look", CAT)), 1_000, 1.0)
    assert estimate > IMAGE_TOKENS
    said = _transport._over_ceiling(estimate, 1_000, 1.0)
    assert "messages and tools, and 1,600 for each image)" in said


# --- the backends whose program is handed text --------------------------------------------------


@pytest.mark.parametrize(
    ("backend", "error"),
    [
        (ClaudeCode, ClaudeCodeError),
        (ClaudeCodeSession, ClaudeCodeError),
        (Codex, CodexError),
        (CodexSession, CodexError),
    ],
)
def test_a_command_line_backend_refuses_an_image_and_starts_nothing(backend, error, tmp_path):
    ran = tmp_path / "ran"
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\n: > {ran}\n")
    program.chmod(0o755)
    model = backend(cli=str(program))
    assert not hasattr(model, "images")
    with pytest.raises(
        error, match="holds an image, and this backend hands its program text alone"
    ):
        asyncio.run(model([Message("system", "Be brief."), asked("what is this?", PNG)]))
    assert not ran.exists() and model.calls == []
