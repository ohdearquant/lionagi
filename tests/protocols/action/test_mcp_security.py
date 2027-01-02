"""What an MCP server may be started with: nothing that the configuration does not allow."""

import dataclasses
import os

import pytest

from lionagi.protocols.action.mcp_config import (
    MCPSecurityConfig,
    _server_env,
    _validate_command,
    _validate_transport,
    _validate_url,
)

LISTED = MCPSecurityConfig(
    allow_commands=True,
    command_allowlist=frozenset({"node", "python"}),
    allow_urls=True,
    url_allowlist=frozenset({"api.example.com"}),
)
PLAIN = MCPSecurityConfig(
    allow_urls=True, url_allowlist=frozenset({"http://gpu-box", "localhost", "::1"})
)


def test_nothing_is_allowed_that_is_not_said():
    config = MCPSecurityConfig()
    assert (config.allow_commands, config.allow_urls, config.filter_sensitive_env) == (
        False,
        False,
        True,
    )
    assert config.command_allowlist is config.url_allowlist is None and config.env_denylist_patterns
    assert MCPSecurityConfig.trusted() == MCPSecurityConfig(allow_commands=True, allow_urls=True)
    with pytest.raises(dataclasses.FrozenInstanceError):
        config.allow_commands = True


@pytest.mark.parametrize(
    ("config", "left"),
    [
        (MCPSecurityConfig(), {"PATH", "CUSTOM_NAME"}),
        (MCPSecurityConfig(env_denylist_patterns=frozenset({"CUSTOM"})), None),
        (MCPSecurityConfig(filter_sensitive_env=False), ...),
    ],
    ids=["default", "own-patterns", "off"],
)
def test_which_variables_a_server_inherits(monkeypatch, config, left):
    env = dict.fromkeys(
        ["PATH", "CUSTOM_NAME", "OPENAI_API_KEY", "openai_api_key", "AWS_SECRET_ACCESS_KEY"]
        + ["DATABASE_URL"],
        "value",
    )
    left = {*env} if left is ... else left or {*env} - {"CUSTOM_NAME"}
    monkeypatch.setattr(os, "environ", {**env, "gh_token": "value"})  # which no pattern has
    assert _server_env((), config) == dict.fromkeys(left, "value")
    named = ["OPENAI_API_KEY", "gh_token", "NOT_SET"]
    assert _server_env(named, config).keys() == {*left, *named[:2]}


@pytest.mark.parametrize(
    ("check", "value", "config", "refused"),
    [
        (_validate_command, "node", MCPSecurityConfig.trusted(), None),
        (_validate_command, "/usr/bin/node", MCPSecurityConfig.trusted(), None),
        (_validate_command, "node", LISTED, None),
        (_validate_command, "bash", LISTED, (ValueError, "' not in allowlist")),
        (_validate_command, "/usr/bin/node", LISTED, (ValueError, "bare command name 'node'")),
        (_validate_command, "bin\\node", LISTED, (ValueError, "not in allowlist")),
        (_validate_command, "/bin/bash", LISTED, (ValueError, "' not in allowlist")),
        (_validate_url, "https://a.com/mcp", MCPSecurityConfig.trusted(), None),
        (_validate_url, "wss://a.com/mcp", MCPSecurityConfig.trusted(), (ValueError, "an https")),
        (_validate_url, "http://localhost:3000/mcp", MCPSecurityConfig.trusted(), None),
        (_validate_url, "http://127.0.0.1/mcp", MCPSecurityConfig.trusted(), None),
        (_validate_url, "http://10.0.0.7/mcp", MCPSecurityConfig.trusted(), (ValueError, "<host>")),
        (
            _validate_url,
            "http://localhost.a.com",
            MCPSecurityConfig.trusted(),
            (ValueError, "<host"),
        ),
        (_validate_url, "https://", MCPSecurityConfig.trusted(), (ValueError, "an https")),
        (_validate_url, 5, MCPSecurityConfig.trusted(), (ValueError, "an https")),
        (_validate_url, "https://api.example.com/mcp", LISTED, None),
        (_validate_url, "http://api.example.com/mcp", LISTED, (ValueError, "add 'http://api.exam")),
        (_validate_url, "http://gpu-box:3000/mcp", PLAIN, None),
        (_validate_url, "https://gpu-box/mcp", PLAIN, (ValueError, "not in allowlist")),
        (_validate_url, "http://localhost:3000/mcp", PLAIN, None),
        (_validate_url, "http://[::1]:3000/mcp", PLAIN, None),
        (_validate_url, "https://evil.example.org", LISTED, (ValueError, "not in allowlist")),
        (_validate_url, "https://api.example.com@evil.org", LISTED, (ValueError, "no user")),
    ],
)
def test_which_commands_and_addresses_are_refused(check, value, config, refused):
    if refused is None:
        check(value, config, "${IT}")
    else:
        with pytest.raises(refused[0], match=refused[1]) as error:
            check(value, config, "${IT}")
        assert str(value) not in str(error.value)


def test_the_entry_that_allows_plain_http_to_another_machine_is_told_and_works():
    url = "http://GPU-box:3000/mcp"
    with pytest.raises(ValueError, match="add 'http://gpu-box' to url_allowlist"):
        _validate_url(url, MCPSecurityConfig(allow_urls=True), url)
    _validate_url(url, PLAIN, url)


@pytest.mark.parametrize(
    ("server", "config", "refused"),
    [
        ({"command": "/bin/sh"}, MCPSecurityConfig(), "allow_commands=False.*'/bin/sh'"),
        ({"command": "/bin/sh"}, MCPSecurityConfig(allow_urls=True), "allow_commands=False"),
        ({"command": "/bin/sh"}, MCPSecurityConfig(allow_commands=True), None),
        ({"url": "http://a.com"}, MCPSecurityConfig(), "allow_urls=False.*'http://a.com'"),
        (
            {"url": "http://a.com", "command": "x"},
            MCPSecurityConfig(allow_commands=True),
            "allow_urls",
        ),
        ({"url": "http://a.com", "command": "x"}, MCPSecurityConfig(allow_urls=True), None),
    ],
)
def test_which_transports_are_refused(server, config, refused):
    if refused is None:
        _validate_transport(server, config)
    else:
        with pytest.raises(PermissionError, match=refused):
            _validate_transport(server, config)
