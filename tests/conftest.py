"""Shared fixtures for the test tree."""

from pathlib import Path

from tests._shared_conftest import (  # noqa: F401
    _keep_the_interpreter_default_sigpipe,
    _remove_test_home,
    _reset_plugin_registry,
    anthropic_endpoint_config,
    anthropic_imodel,
    base_imodel,
    ensure_fake_lionagi,
    mock_streaming_response,
    mock_sync_response,
    offline_cli_teardown,
    openai_endpoint_config,
    plugin_home,
    write_plugin,
)

# These modules test the 1.x classes with the providers of `lionhub`, which are on the release/1.x
# branch. They leave with those classes.
collect_ignore = [
    line.removeprefix("tests/")
    for line in (Path(__file__).parent / "hub_dependent_modules.txt").read_text().splitlines()
    if line and not line.startswith("#")
]
assert len(collect_ignore) == 101, "no module is added to tests/hub_dependent_modules.txt"

pytest_plugins = ["lionagi.testing.pytest_plugin", "tests._shared_hooks"]
