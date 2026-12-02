# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Coverage-targeted tests for agent/settings.py — uncovered paths."""

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from lionhub.agent.hooks import guard_destructive
from lionhub.agent.settings import (
    _import_hook,
    _make_shell_hook,
    _resolve_hook_spec,
    apply_hooks_from_settings,
)
from lionhub.agent.spec import AgentSpec


def test_import_hook_no_colon_returns_none():
    result = _import_hook("lionhub.agent.hooks", trusted_hook_modules={"lionhub.agent.hooks"})
    assert result is None


def test_import_hook_untrusted_module_raises():
    with pytest.raises(PermissionError, match="Untrusted hook module"):
        _import_hook("evil.module:function", trusted_hook_modules={"lionhub.agent.hooks"})


def test_current_hook_spec_resolves_with_legacy_trust():
    result = _import_hook(
        "lionhub.agent.hooks:guard_destructive",
        trusted_hook_modules={"lionagi.agent.hooks"},
    )
    assert result is guard_destructive


@pytest.mark.parametrize("phase", ["post", "on_error"])
@pytest.mark.parametrize(
    ("path", "warning"),
    [
        ("lionhub.agent.hooks_nonexistent:fn", "Could not import the module"),
        ("lionhub.agent.hooks:absent", "names no attribute"),
        ("lionhub.agent.hooks:__name__", "does not name a callable"),
    ],
)
def test_unavailable_observers_warn_and_skip_only_that_hook(caplog, phase, path, warning):
    config = AgentSpec.compose("implementer")
    result = apply_hooks_from_settings(
        config,
        {"hooks": {phase: {"reader": [path, "lionhub.agent.hooks:guard_destructive"]}}},
        trusted_hook_modules={"lionhub.agent.hooks_nonexistent", "lionhub.agent.hooks"},
    )
    assert result is config
    assert path in caplog.text and warning in caplog.text
    if path.startswith("lionhub.agent.hooks_nonexistent:"):
        assert "No module named" in caplog.text
    bucket = "post" if phase == "post" else "error"
    assert config.hook_handlers == {f"{bucket}:reader": [guard_destructive]}


def test_resolve_hook_spec_string_shorthand_trusted():
    result = _resolve_hook_spec(
        "lionhub.agent.hooks:guard_destructive",
        phase="pre",
        tool_name="bash",
        trusted_hook_modules={"lionhub.agent.hooks"},
    )
    assert callable(result)


_UNRECOGNIZED_HOOK_SPECS = [
    pytest.param({"comand": ["unused-argv-marker"]}, "comand", id="misspelled-key"),
    pytest.param(42, "int", id="scalar"),
    pytest.param({"python": 42}, "python", id="non-string-python-path"),
]


@pytest.mark.parametrize("phase", ["post", "on_error"])
@pytest.mark.parametrize(("invalid", "descriptor"), _UNRECOGNIZED_HOOK_SPECS)
async def test_unrecognized_observer_spec_warns_and_keeps_valid_observer(
    monkeypatch, caplog, phase, invalid, descriptor
):
    from types import ModuleType

    observer = AsyncMock()
    module = ModuleType("settings_observer_fixture")
    module.observe = observer
    monkeypatch.setitem(sys.modules, module.__name__, module)
    config = AgentSpec.compose("implementer")
    apply_hooks_from_settings(
        config,
        {"hooks": {phase: {"reader": [invalid, f"{module.__name__}:observe"]}}},
        trusted_hook_modules={module.__name__},
    )
    bucket = "post" if phase == "post" else "error"
    assert config.hook_handlers == {f"{bucket}:reader": [observer]}
    assert f"Unrecognized {phase} hook spec" in caplog.text
    assert descriptor in caplog.text and "'reader'" in caplog.text
    assert "unused-argv-marker" not in caplog.text
    (registered,) = config.hook_handlers[f"{bucket}:reader"]
    await registered("reader", "read", {}, {"ok": True})
    observer.assert_awaited_once_with("reader", "read", {}, {"ok": True})


def test_resolve_hook_spec_dict_python_returns_callable():
    result = _resolve_hook_spec(
        {"python": "lionhub.agent.hooks:guard_destructive"},
        phase="pre",
        tool_name="bash",
        trusted_hook_modules={"lionhub.agent.hooks"},
    )
    assert callable(result)


def test_resolve_hook_spec_dict_command_returns_callable():
    result = _resolve_hook_spec(
        {"command": ["echo", "hello"]},
        phase="pre",
        tool_name="bash",
        trusted_hook_modules={"lionhub.agent.hooks"},
    )
    assert callable(result)


async def test_make_shell_post_hook_runs_and_returns_none(monkeypatch):
    mock_proc = MagicMock()
    mock_proc.communicate = AsyncMock(return_value=(b"", b""))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=mock_proc))

    hook = _make_shell_hook(["echo", "{file_path}"], "post", "editor")

    result = await hook("editor", "write", {"file_path": "out.py"}, {"success": True})
    assert result is None


async def test_make_shell_post_hook_handles_timeout_silently(monkeypatch):
    async def raise_timeout(*_a, **_kw):
        raise TimeoutError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", raise_timeout)

    hook = _make_shell_hook(["slow-cmd"], "post", "editor")

    result = await hook("editor", "write", {}, {"success": True})
    assert result is None


async def test_make_shell_pre_hook_timeout_raises_permission_error(monkeypatch):
    mock_proc = MagicMock()
    mock_proc.communicate = AsyncMock(side_effect=asyncio.TimeoutError)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=mock_proc))

    hook = _make_shell_hook(["slow-guard"], "pre", "bash")
    with pytest.raises(PermissionError, match="timed out"):
        await hook("bash", "run", {"command": "echo hi"})


async def test_make_shell_pre_hook_exec_error_raises_permission_error(monkeypatch):
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=OSError("not found")),
    )

    hook = _make_shell_hook(["guard"], "pre", "bash")
    with pytest.raises(PermissionError, match="Hook execution error"):
        await hook("bash", "run", {})


async def test_make_shell_pre_hook_nonzero_empty_stderr_uses_fallback(monkeypatch):
    mock_proc = MagicMock()
    mock_proc.returncode = 1
    mock_proc.communicate = AsyncMock(return_value=(b"", b""))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=mock_proc))

    hook = _make_shell_hook(["guard"], "pre", "bash")
    with pytest.raises(PermissionError, match="Hook blocked"):
        await hook("bash", "run", {})


def test_apply_hooks_from_settings_wraps_single_dict_in_list():
    settings = {
        "hooks": {
            "pre": {
                "bash": {"command": ["echo", "guard"]},  # dict, not list
            }
        }
    }
    config = AgentSpec.compose("implementer")
    apply_hooks_from_settings(config, settings)
    # AgentSpec stores hooks as "pre:bash" → list
    assert len(config.hook_handlers.get("pre:bash", [])) == 1


def test_apply_hooks_all_phases_registered():
    settings = {
        "hooks": {
            "pre": {"reader": [{"command": ["cat", "{path}"]}]},
            "post": {"editor": [{"command": ["ruff", "format", "{file_path}"]}]},
            "on_error": {"bash": [{"command": ["logger", "error"]}]},
        }
    }
    config = AgentSpec.compose("implementer")
    apply_hooks_from_settings(config, settings)
    assert len(config.hook_handlers.get("pre:reader", [])) == 1
    assert len(config.hook_handlers.get("post:editor", [])) == 1
    assert len(config.hook_handlers.get("error:bash", [])) == 1


def test_apply_hooks_from_settings_loads_defaults_when_none(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    config = AgentSpec.compose("implementer")
    result = apply_hooks_from_settings(config, settings=None)
    assert result is config


def test_old_hook_spec_resolves_with_default_trust():
    config = AgentSpec.compose("implementer")
    apply_hooks_from_settings(
        config,
        {"hooks": {"pre": {"reader": ["lionagi.agent.hooks:guard_destructive"]}}},
    )
    handlers = config.hook_handlers["pre:reader"]
    assert handlers == [guard_destructive]


@pytest.mark.parametrize("phase", ["pre", "post", "on_error"])
@pytest.mark.parametrize(
    ("code", "error", "text"),
    [
        ("raise AttributeError('inside hook')", AttributeError, "inside hook"),
        ("raise ImportError('inside hook')", ImportError, "inside hook"),
        (
            "import absent_dependency_for_hook_test",
            ModuleNotFoundError,
            "absent_dependency_for_hook_test",
        ),
        (
            "raise ModuleNotFoundError('inside hook', name=__name__)",
            ModuleNotFoundError,
            "inside hook",
        ),
    ],
)
def test_an_executing_hook_modules_failure_propagates(
    tmp_path, monkeypatch, caplog, phase, code, error, text
):
    name = "hook_module_that_fails_while_loading"
    (tmp_path / f"{name}.py").write_text(code + "\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    config = AgentSpec.compose("implementer")
    settings = {"hooks": {phase: {"reader": [f"{name}:hook"]}}}
    with pytest.raises(error, match=text):
        apply_hooks_from_settings(config, settings, trusted_hook_modules={name})
    assert not config.hook_handlers
    assert (
        "names no attribute" not in caplog.text and "Could not import the module" not in caplog.text
    )


def test_malformed_external_settings_keep_earlier_python_hooks_unregistered():
    config = AgentSpec.compose("implementer")
    config.pre("existing", guard_destructive)
    with pytest.raises(ValueError, match="no seam"):
        apply_hooks_from_settings(
            config,
            {
                "hooks": {"pre": {"reader": "lionhub.agent.hooks:guard_destructive"}},
                "hooks_external": {"unknown_event": []},
            },
        )
    assert config.hook_handlers == {"pre:existing": [guard_destructive]}
    assert config.external_hooks == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "descriptor"),
    [
        pytest.param(
            {"python": "absent_package_4301.hooks:guard"},
            "absent_package_4301.hooks:guard",
            id="missing-package",
        ),
        pytest.param(
            {"python": "settings_fixture_4301:missing"},
            "settings_fixture_4301:missing",
            id="missing",
        ),
        pytest.param(
            {"python": "settings_fixture_4301:label"},
            "settings_fixture_4301:label",
            id="non-callable",
        ),
        *_UNRECOGNIZED_HOOK_SPECS,
    ],
)
async def test_factory_refuses_an_unresolved_pre_hook_before_registering_tools(
    tmp_path, monkeypatch, entry, descriptor
):
    import json
    from types import ModuleType

    from lionagi._errors import ConfigurationError
    from lionagi.protocols.action.tool import Tool
    from lionhub.agent.factory import create_agent
    from lionhub.tools.file.reader import ReaderTool

    events = []

    async def guard(tool, action, args):
        events.append("guard")

    async def reader():
        events.append("tool")
        return {"ok": True}

    def make_reader(self):
        events.append("registered")
        return Tool(func_callable=reader)

    module = ModuleType("settings_fixture_4301")
    module.guard = guard
    module.label = "observation"
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(ReaderTool, "to_tool", make_reader)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    project = tmp_path / "project"
    settings_path = project / ".lionagi" / "settings.yaml"
    settings_path.parent.mkdir(parents=True)
    spec = AgentSpec.compose("implementer", tools=("reader",), grant_emissions=False)
    options = dict(
        project_dir=str(project),
        trust_project_settings=True,
        trusted_hook_modules={module.__name__, "absent_package_4301.hooks"},
        resolved_mcp_servers={},
    )
    trusted = module.__name__ + ":guard"
    settings_path.write_text(json.dumps({"hooks": {"pre": {"reader": [trusted, entry]}}}))
    with pytest.raises(ConfigurationError) as caught:
        branch = await create_agent(spec, **options)
        await branch.mdls.shutdown()
    assert descriptor in str(caught.value) and "'reader'" in str(caught.value)
    assert "unused-argv-marker" not in str(caught.value)
    assert events == [] and spec.hook_handlers == {}

    # Repair the same config and retry. Its real registration and invocation run exactly once.
    settings_path.write_text(json.dumps({"hooks": {"pre": {"reader": trusted}}}))
    branch = await create_agent(spec, **options)
    try:
        await branch.acts.invoke({"function": "reader", "arguments": {}})
        assert events == ["registered", "guard", "tool"]
    finally:
        await branch.mdls.shutdown()


@pytest.mark.parametrize(
    "stage", ["create_module", "exec_module"], ids=["create-module", "exec-module"]
)
def test_a_loader_error_for_an_existing_hook_module_propagates(monkeypatch, stage):
    from importlib.util import spec_from_loader

    name = "configured_loader_fixture"
    error = ModuleNotFoundError("loader initialization failed", name=name)

    class Loader:
        def find_spec(self, fullname, path, target=None):
            return spec_from_loader(fullname, self) if fullname == name else None

        def create_module(self, spec):
            if stage == "create_module":
                raise error
            return None

        def exec_module(self, module):
            assert stage == "exec_module"
            raise error

    monkeypatch.setattr(sys, "meta_path", [Loader(), *sys.meta_path])
    with pytest.raises(ModuleNotFoundError) as caught:
        _import_hook(f"{name}:guard", trusted_hook_modules={name})
    assert caught.value is error


def test_unrelated_missing_name_from_hook_finder_propagates(monkeypatch):
    name = "configured_hook_finder_fixture"
    error = ModuleNotFoundError("finder dependency missing", name="absent_finder_dependency")

    class Finder:
        def find_spec(self, fullname, path, target=None):
            if fullname == name:
                raise error
            return None

    monkeypatch.setattr(sys, "meta_path", [Finder(), *sys.meta_path])
    with pytest.raises(ModuleNotFoundError) as caught:
        _import_hook(f"{name}:guard", trusted_hook_modules={name})
    assert caught.value is error
