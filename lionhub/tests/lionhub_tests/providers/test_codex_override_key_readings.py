# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A config override key is read two ways, and the permission profile's refusals check both.

The command-line layer splits a key at every ``.``, the way codex's loader is documented to read
it. The key-path reader reads it as a TOML dotted key, where a part may be quoted, spaced around
its dots or written with escapes. A guarded key (``sandbox_mode``, ``default_permissions``,
``permissions.*``, ``profile``, ``sandbox_workspace_write.*``) named by either reading is refused.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lionagi._errors import CLIInputRefusedError
from lionhub.providers.openai import codex as codex_module
from lionhub.providers.openai.codex import CodexCodeRequest
from tests._provider_cli_fixtures import sandbox_on as sandbox_on

from .test_codex_profile_layers import passing_binary as passing_binary


def _home(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text("")
    return {"CODEX_HOME": str(home)}


def _plain(cwd: Path, env: dict[str, str], **kw):
    request = CodexCodeRequest(prompt="hi", repo=cwd, env=env, **kw)
    return codex_module._plain_request(request)


def _gate(cwd: Path, env: dict[str, str], **kw):
    return codex_module._gate_a_profiled_launch(_plain(cwd, env, **kw), Path(cwd), env)


GUARDED_KEYS = [
    pytest.param('"sandbox_mode"', "workspace-write", id="quoted-sandbox_mode"),
    pytest.param('"default_permissions"', "wide", id="quoted-default_permissions"),
    pytest.param("permissions . wide . network . enabled", True, id="spaced-permissions-path"),
    pytest.param(
        "sandbox_workspace_write . writable_roots", ["/tmp/x"], id="spaced-writable_roots"
    ),
    pytest.param('"sandbox\\u005fmode"', "workspace-write", id="unicode-escaped-part"),
]


@pytest.mark.parametrize(("key", "value"), GUARDED_KEYS)
def test_a_guarded_key_written_the_other_way_is_refused(
    tmp_path, sandbox_on, passing_binary, key, value
):
    with pytest.raises(CLIInputRefusedError, match="nothing else may set its sandbox"):
        _gate(tmp_path, _home(tmp_path), config_overrides={key: value})


def test_a_quoted_key_that_names_nothing_guarded_is_not_refused(
    tmp_path, sandbox_on, passing_binary
):
    assert _gate(tmp_path, _home(tmp_path), config_overrides={'"model"': "gpt-x"}) is None


def test_the_sandbox_off_refusal_reads_a_quoted_key_too(tmp_path, sandbox_on):
    plain = _plain(
        tmp_path, _home(tmp_path), config_overrides={'"sandbox_mode"': "danger-full-access"}
    )
    with pytest.raises(CLIInputRefusedError, match="danger-full-access"):
        codex_module._refuse_sandbox_off_while_confined(plain, tmp_path)


def test_the_decoded_reading_is_the_toml_one_and_only_where_it_differs(tmp_path, sandbox_on):
    plain = _plain(
        tmp_path,
        _home(tmp_path),
        config_overrides={
            "model": "gpt-x",
            '"sandbox_mode"': "workspace-write",
            "permissions . wide . network . enabled": True,
        },
    )
    decoded = codex_module._command_line_layer_decoded(plain)
    assert decoded == {
        "sandbox_mode": "workspace-write",
        "permissions": {"wide": {"network": {"enabled": True}}},
    }
