# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Image URL validation for the message layer."""

import socket
from urllib.parse import unquote, urlparse

from lionagi.ln._ssrf import judged

__all__ = ("validate_image_url",)


def _is_local(host: str) -> bool:
    """Whether `host` is an address that is not public, in any spelling, or a name of this machine. No name is
    looked up: whoever fetches the image does that."""
    host = host.rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        host = socket.inet_ntoa(
            socket.inet_aton(host)
        )  # reads 127.1, 0x7f.0.0.1 and 2130706433 too
    except OSError:
        pass
    try:
        return not judged(host)[1]
    except ValueError:  # a name
        return False


def validate_image_url(url: str) -> None:
    """Validate image URL; raises ValueError for null bytes, non-http(s) schemes, missing domain, or an address that is not public."""
    if not url or not isinstance(url, str):
        raise ValueError(f"Image URL must be non-empty string, got: {type(url).__name__}")

    if "\x00" in url:
        raise ValueError("Image URL contains null byte - potential path truncation attack")
    if "%00" in url.lower():
        raise ValueError(
            "Image URL contains percent-encoded null byte (%00) - potential path truncation attack"
        )

    try:
        # %31 is 1, a fullwidth digit or letter is the plain one, 。 is a dot. A backslash is a slash to a
        # browser and a character of the user's name to other clients, so the host may be either of two
        parsed = urlparse(url)
        hosts = [
            unquote(read.hostname or "").encode("idna").decode().lower()
            for read in (parsed, urlparse(url.replace("\\", "/")))
        ]
    except Exception as e:
        raise ValueError(f"Malformed image URL '{url}': {e}") from e

    if parsed.scheme not in ("http", "https"):
        raise ValueError(
            f"Image URL must use http:// or https:// scheme, got: {parsed.scheme}://"
            f"\nRejected URL: {url}"
            f"\nReason: Disallowed schemes (file://, javascript://, data://) pose "
            f"security risks (local file access, XSS, DoS)"
        )

    if not all(hosts):
        raise ValueError(f"Image URL missing domain: {url}")

    if local := next(filter(_is_local, hosts), None):
        raise ValueError(
            f"Image URL host {local!r} is not allowed: it is a private, loopback, or "
            f"link-local address (SSRF risk).\nRejected URL: {url}"
        )
