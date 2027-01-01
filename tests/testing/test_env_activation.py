# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The scripted model as environment variables choose it."""

import json
import os

import pytest

from lionagi import Branch, iModel
from lionagi.testing import (
    ENV_PROVIDER,
    ENV_SCRIPT_PATH,
    is_scripted_provider_active,
    resolve_script_path,
    scripted_env,
    subprocess_env,
)

ENV_MODEL = "LIONAGI_CHAT_MODEL"
NAMES = (ENV_PROVIDER, ENV_MODEL, ENV_SCRIPT_PATH)


@pytest.fixture(autouse=True)
def _none_is_set(monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(("provider", "active"), [("Scripted", True), ("openai", False)])
def test_it_is_chosen_inside_the_block_and_what_was_set_is_set_again(
    monkeypatch, tmp_path, provider, active
):
    assert not is_scripted_provider_active() and resolve_script_path() is None
    monkeypatch.setenv(ENV_PROVIDER, provider)
    assert is_scripted_provider_active() is active
    before = dict(os.environ)
    path = tmp_path / "script.json"
    with pytest.raises(KeyError), scripted_env(path, "m"):
        assert is_scripted_provider_active() and resolve_script_path() == path
        assert dict(os.environ) == subprocess_env(path, "m", before) == subprocess_env(path, "m")
        raise KeyError
    assert dict(os.environ) == before
    assert subprocess_env(path, "m", {"A": "b"}) == {
        "A": "b",
        **dict(zip(NAMES, ["scripted", "m", str(path)], strict=True)),
    }


async def test_a_scripted_model_reads_the_script_the_environment_names(monkeypatch, tmp_path):
    path = tmp_path / "script.json"
    path.write_text(json.dumps({"responses": [{"type": "text", "content": "from-env"}]}))
    monkeypatch.setenv(ENV_SCRIPT_PATH, str(path))
    branch = Branch(chat_model=iModel(provider="scripted", model="m"))
    assert await branch.chat("Hi") == "from-env"
