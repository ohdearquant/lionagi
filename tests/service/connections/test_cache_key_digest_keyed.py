# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The response cache's credential digests are keyed per process and cannot be searched offline."""

from __future__ import annotations

import hashlib
import hmac
import os
import subprocess
import sys
import warnings

import pytest
from pydantic import SecretStr

from lionagi.service.connections import endpoint as endpoint_mod
from lionagi.service.connections.endpoint import _cache_key_digest, _cache_key_headers


def _unkeyed(value: object) -> str:
    """What an offline search computes for a guessed value: a plain SHA-256 of its repr."""
    return hashlib.sha256(repr(value).encode()).hexdigest()[:16]


def test_digest_is_stable_within_a_process_and_separates_credentials():
    assert _cache_key_digest("pw-1234") == _cache_key_digest("pw-1234")
    assert _cache_key_digest(SecretStr("pw-1234")) == _cache_key_digest("pw-1234")
    assert _cache_key_digest("pw-1234") != _cache_key_digest("pw-1235")
    assert _cache_key_digest("pw-1234").startswith("hmac-sha256:")


def test_digest_of_a_short_secret_is_not_the_plain_hash():
    secret = "hunter2"
    digest = _cache_key_digest(secret)
    assert digest.removeprefix("hmac-sha256:") != _unkeyed(secret)
    expected = hmac.new(
        endpoint_mod._CACHE_KEY_HMAC_KEY, repr(secret).encode(), hashlib.sha256
    ).hexdigest()[:16]
    assert digest == "hmac-sha256:" + expected


def test_digest_depends_on_the_process_key(monkeypatch):
    secret = "hunter2"
    before = _cache_key_digest(secret)
    other_key = os.urandom(32)
    monkeypatch.setattr(endpoint_mod, "_CACHE_KEY_HMAC_KEY", other_key)
    after = _cache_key_digest(secret)
    assert after != before
    assert (
        after
        == "hmac-sha256:"
        + (hmac.new(other_key, repr(secret).encode(), hashlib.sha256).hexdigest()[:16])
    )


def test_each_process_draws_its_own_key():
    probe = (
        "from lionagi.service.connections import endpoint as e; "
        "print(len(e._CACHE_KEY_HMAC_KEY), e._cache_key_digest('hunter2'))"
    )
    outputs = [
        subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True, check=True, timeout=120
        ).stdout.split()
        for _ in range(2)
    ]
    assert [size for size, _ in outputs] == ["32", "32"]
    assert outputs[0][1] != outputs[1][1]
    assert outputs[0][1] != _cache_key_digest("hunter2")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_draws_its_own_key():
    parent = _cache_key_digest("hunter2")
    read_fd, write_fd = os.pipe()
    with warnings.catch_warnings():
        # Python 3.12 and later warn when a process with threads forks; the child below
        # runs no thread and exits at once.
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            os.write(write_fd, _cache_key_digest("hunter2").encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    try:
        child = os.read(read_fd, 256).decode()
    finally:
        os.close(read_fd)
        os.waitpid(pid, 0)
    assert child.startswith("hmac-sha256:")
    assert child != parent
    assert _cache_key_digest("hunter2") == parent


def test_credential_header_keys_hold_no_secret_text_and_no_plain_hash():
    secret = "pw-1234"
    keyed = _cache_key_headers({"Authorization": f"Bearer {secret}", "Accept": "json"})
    assert keyed["Accept"] == "json"
    assert secret not in keyed["Authorization"]
    assert _unkeyed(f"Bearer {secret}") not in keyed["Authorization"]
    pairs = _cache_key_headers([("Authorization", f"Bearer {secret}")])
    assert pairs == [("Authorization", keyed["Authorization"])]
