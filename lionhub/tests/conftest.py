"""Shared fixtures for the hub test tree."""

from tests._shared_conftest import (  # noqa: F401
    _contain_the_frontend_dist_variable,
    _keep_the_interpreter_default_sigpipe,
    _no_child_env_notice,
    _no_child_sandbox_by_default,
    _outside_any_agent,
    _reset_plugin_registry,
    anthropic_endpoint_config,
    anthropic_imodel,
    base_imodel,
    ensure_fake_lionagi,
    mock_streaming_response,
    mock_sync_response,
    mod_paths,
    offline_cli_teardown,
    openai_endpoint_config,
    plugin_home,
    reject_next_cli_task,
    write_plugin,
)

pytest_plugins = ["lionagi.testing.pytest_plugin", "tests._shared_hooks"]

# Down here because the shared conftest redirects the home before anything imports lionagi. Loaded
# for every test so that _no_child_env_notice finds it.
import lionhub.providers._cli_subprocess  # noqa: E402, F401
