"""Shared fixtures for the test tree."""

from pathlib import Path

from tests._shared_conftest import (  # noqa: F401
    _keep_the_interpreter_default_sigpipe,
    _remove_test_home,
    _reset_plugin_registry,
    offline_cli_teardown,
    plugin_home,
    write_plugin,
)

pytest_plugins = ["lionagi.testing.pytest_plugin", "tests._shared_hooks"]
