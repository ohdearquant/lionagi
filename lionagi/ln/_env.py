# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The environment of this process without credentials, for a program it starts."""

from __future__ import annotations

from collections.abc import Collection, Mapping

# A name that has one of these in it is one of a credential.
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
        # The token of a remote Studio, as lionagi 1.x names it.
        "LIONAGI_REMOTE_",
    }
)

# These have none of them in it.
_THIRD_PARTY_TOKEN_NAMES = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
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


def _scrub_env(
    env: Mapping[str, str], patterns: Collection[str] = _SENSITIVE_ENV_PATTERNS
) -> dict[str, str]:
    return {
        name: value
        for name, value in env.items()
        if name.upper() not in _THIRD_PARTY_TOKEN_NAMES
        and not any(pattern in name.upper() for pattern in patterns)
    }
