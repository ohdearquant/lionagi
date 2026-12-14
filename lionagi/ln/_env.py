# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Credential names shared by environment filters and diagnostic redaction."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping

# Shared sensitive-name patterns for MCP server and coding command environments.
_SENSITIVE_ENV_PATTERNS = frozenset(
    {
        "API_KEY",
        "API_SECRET",
        "API_TOKEN",
        "ACCESS_TOKEN",
        "AUTH_TOKEN",
        "AWS_SECRET",
        "AWS_SESSION_TOKEN",
        "CREDENTIAL",
        "DATABASE_URL",
        "DB_PASSWORD",
        "PASSWORD",
        "PRIVATE_KEY",
        "REFRESH_TOKEN",
        "SECRET_KEY",
        "SERVICE_TOKEN",
        # Every remote Studio's token variable (`li remote`).
        "LIONAGI_REMOTE_",
    }
)

# Exact names from ADR-0041 Amendment 17. GitHub's name is also reported by
# the existing credential metadata API, independently of command filtering.
_GITHUB_TOKEN_NAME = "GITHUB_TOKEN"  # noqa: S105 - variable name only
_THIRD_PARTY_TOKEN_NAMES = frozenset(
    {
        "GH_TOKEN",
        _GITHUB_TOKEN_NAME,
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GITLAB_TOKEN",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        "UV_PUBLISH_TOKEN",
        "CARGO_REGISTRY_TOKEN",
        "NPM_TOKEN",
        "VAULT_TOKEN",
        "VERCEL_TOKEN",
        "CODECOV_TOKEN",
        "SNYK_TOKEN",
        "SONAR_TOKEN",
        "DOPPLER_TOKEN",
        "SLACK_BOT_TOKEN",
    }
)


# CLI providers additionally retain their own login names and screen names
# that coding commands allow. Log output has a broader vocabulary still.
#: A variable whose name has one of these ending a ``_``-separated part, or that ends in
#: ``_KEY``, holds a credential as far as a CLI child is concerned. The part must end there, so
#: ``TOKENIZERS_PARALLELISM``, ``XAUTHORITY`` and ``GIT_AUTHOR_NAME`` are not one, while
#: ``GH_TOKEN``, ``NPMTOKEN`` and ``SSH_AUTH_SOCK`` (the agent that signs in elsewhere) are.
#: ``PAT`` must be a whole part, so ``GITHUB_PAT`` is one and ``COMPAT_MODE`` and ``PATH`` are not.
_CREDENTIAL_NAME_RE = re.compile(
    r"(?i)(?:TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|APIKEY|API_KEY|ACCESS_KEY"
    r"|PRIVATE_KEY|DATABASE_URL|AUTH)(?:_|$)|(?:^|_)PAT(?:_|$)|_KEY$"
)

# "sig" is bounded because it is short enough to sit inside ordinary words
# (assignee, design, signal); the rest are long enough to stand alone.
_SECRET_ENV_KEY_RE = re.compile(
    r"(?i)key|token|secret|password|passwd|credential|auth|signature|bearer"
    r"|(?<![a-z])sig(?![a-z])"
)


def _sensitive_env_name(name: str, patterns: frozenset[str] | None = None) -> bool:
    """Match the shared substrings or a caller's explicit replacement policy."""
    folded = name.upper()
    if patterns is None:
        patterns = _SENSITIVE_ENV_PATTERNS
    return any(pattern in folded for pattern in patterns)


def _scrub_env(
    env: Mapping[str, str],
    *,
    patterns: frozenset[str] | None = None,
    denied: frozenset[str] = frozenset(),
    granted: Collection[str] = (),
) -> dict[str, str]:
    """Copy an environment, comparing uppercase denials and exact-case grants."""
    result = {}
    for name, value in env.items():
        if not isinstance(name, str):
            raise TypeError("parent_env must have string variable names")
        if name in granted or (
            name.upper() not in denied and not _sensitive_env_name(name, patterns)
        ):
            result[name] = value
    return result


def _mcp_server_env(parent: Mapping[str, str], *, granted: Collection[str] = ()) -> dict[str, str]:
    """Filter inheritance before either stdio launcher adds the server's explicit env."""
    return _scrub_env(
        parent, patterns=frozenset(), denied=_THIRD_PARTY_TOKEN_NAMES, granted=granted
    )
