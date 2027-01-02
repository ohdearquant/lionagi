# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which images an instruction sends, and which it refuses."""

import pytest

from lionagi.protocols.messages.instruction import InstructionContent
from lionagi.protocols.messages.validators import validate_image_url


def _sent(url: str, detail: str = "auto") -> list[dict]:
    return InstructionContent(instruction="look", images=[url], image_detail=detail).rendered


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("file:///etc/passwd", "must use http"),
        ("javascript:alert(1)", "must use http"),
        ("https://example.com/image\x00.png", "null byte"),
        ("https://example.com/image%00.png", "null byte"),
        ("http:///image.png", "missing domain"),
        ("http://[image.png", "Malformed"),
        ("data:text/html,<script>alert(1)</script>", "data:image"),
        ("data:image/svg+xml,<svg><script>alert(1)</script></svg>", "data:image"),
        ("data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", "data:image"),  # it can hold a script
        ("data:image/png;base64,", "data:image"),
        ("http://169.254.169.254/latest/meta-data/", "SSRF"),
        ("http://127.0.0.1:8080/image.png", "SSRF"),
        ("http://192.168.1.1/image.png", "SSRF"),
        ("http://127.0.0.1./image.png", "SSRF"),
        ("http://127.1/image.png", "SSRF"),
        ("http://2130706433/image.png", "SSRF"),
        ("http://0x7f.0.0.1/image.png", "SSRF"),
        ("http://[::1]/image.png", "SSRF"),
        ("http://[::ffff:10.0.0.1]/image.png", "SSRF"),
        ("http://LOCALHOST:8000/image.png", "SSRF"),
        ("http://app.localhost/image.png", "SSRF"),
        ("http://１２７.0.0.1/image.png", "SSRF"),
        ("http://127。0。0。1/image.png", "SSRF"),
        ("http://ｌｏｃａｌｈｏｓｔ/image.png", "SSRF"),
        ("http://local\u00adhost/image.png", "SSRF"),
        ("http://%31%32%37.0.0.1/image.png", "SSRF"),
        ("http://%6cocalhost/image.png", "SSRF"),
        ("http://[fe80::1%25eth0]/image.png", "SSRF"),
        (
            "http://127.0.0.1\\@example.com/image.png",
            "SSRF",
        ),  # a browser ends the host at the backslash
        ("http://example.com\\@127.0.0.1/image.png", "SSRF"),  # and httpx does not
        ("http://example.com\\@169.254.169.254/latest/meta-data", "SSRF"),
        ("http://a..example.com/image.png", "Malformed"),
        ("http://:80/image.png", "missing domain"),
    ],
)
def test_an_image_that_is_refused(url, why):
    with pytest.raises(ValueError, match=why):
        _sent(url)


@pytest.mark.parametrize("url", ["", None, 5])
def test_a_url_is_a_text(url):
    with pytest.raises(ValueError, match="non-empty string"):
        validate_image_url(url)


def test_a_data_url_is_not_taken_where_a_web_address_is_asked():
    with pytest.raises(ValueError, match="must use http"):
        validate_image_url("data:image/png;base64,abc123")


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("https://example.com/photo.jpg", None),
        ("http://example.com/photo.png", None),
        ("http://example.com/a\\b.png", None),
        ("https://münchen.de/photo.png", None),
        ("https://my_bucket.example.com/photo.png", None),
        ("https://8.8.8.8/photo.png", None),
        ("https://[2606:4700::1111]/photo.png", None),
        ("data:image/png;base64,iVBORw0KGgo=", None),
        ("iVBORw0KGgo=", "data:image/png;base64,iVBORw0KGgo="),
        ("R0lGODlhAQABAAAAACw=", "data:image/gif;base64,R0lGODlhAQABAAAAACw="),
        ("UklGRgAAAABXRUJQ", "data:image/webp;base64,UklGRgAAAABXRUJQ"),
        ("/9j/4AAQSkZJRg==", "data:image/jpeg;base64,/9j/4AAQSkZJRg=="),
    ],
)
def test_an_image_that_is_sent(monkeypatch, url, sent):
    def looked_up(*args, **kwargs):
        raise AssertionError("a name was looked up")

    monkeypatch.setattr("socket.getaddrinfo", looked_up)
    assert _sent(url, "low") == [
        {"type": "text", "text": "Instruction: look"},
        {"type": "image_url", "image_url": {"url": sent or url, "detail": "low"}},
    ]
