"""ActionManager at its edges: what it registers, matches and describes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import BaseModel

from lionagi.conversation._mcp import load_mcp_tools
from lionagi.protocols.action.manager import ActionManager, qualified_mcp_name
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.messages.action_request import ActionRequest


class TestActionManagerDictRegistration:
    def test_register_tool_invalid_type(self):
        manager = ActionManager()

        # Test with invalid types
        with pytest.raises(TypeError, match="Must provide a `Tool` object"):
            manager.register_tool(123)

        with pytest.raises(TypeError, match="Must provide a `Tool` object"):
            manager.register_tool(["not", "a", "tool"])


class TestActionManagerMatchToolEdgeCases:
    def test_match_tool_with_dict_input(self):
        manager = ActionManager()

        def test_func(x: int = 1) -> int:
            return x * 2

        manager.register_tool(test_func)

        # Test with dict format
        request_dict = {"function": "test_func", "arguments": {"x": 5}}

        function_calling = manager.match_tool(request_dict)
        assert function_calling.function == "test_func"
        assert function_calling.arguments == {"x": 5}

    def test_match_tool_unsupported_type_error(self):
        manager = ActionManager()

        with pytest.raises(TypeError, match="Unsupported type"):
            manager.match_tool("invalid_input")

    def test_match_tool_unregistered_function_error(self):
        manager = ActionManager()

        request = ActionRequest(content={"function": "nonexistent_func", "arguments": {}})

        with pytest.raises(ValueError, match="Function nonexistent_func is not registered"):
            manager.match_tool(request)


class TestActionManagerSchemaEdgeCases:
    def test_get_tool_schema_with_single_item_list(self):
        manager = ActionManager()

        def test_func():
            return "test"

        manager.register_tool(test_func)

        # Single-item list should be unwrapped to the item
        result = manager.get_tool_schema(["test_func"])
        assert "tools" in result
        # Should be treated as single tool, not list
        assert isinstance(result["tools"], dict)
        assert result["tools"]["function"]["name"] == "test_func"

    def test_get_tool_schema_false_returns_empty_list(self):
        manager = ActionManager()

        result = manager.get_tool_schema(False)
        assert result == []

    def test_get_tool_schema_with_already_schema_dict(self):
        manager = ActionManager()

        schema_dict = {
            "function": {
                "name": "pre_made_schema",
                "description": "Already formatted schema",
            }
        }

        # Internal method should return dict as-is
        result = manager._get_tool_schema(schema_dict)
        assert result == schema_dict

    def test_get_tool_schema_with_tool_object(self):
        manager = ActionManager()

        def test_func():
            return "test"

        tool = Tool(func_callable=test_func)
        manager.register_tool(tool)

        result = manager._get_tool_schema(tool)
        assert isinstance(result, dict)
        assert result["function"]["name"] == "test_func"

    def test_get_tool_schema_unregistered_string_error(self):
        manager = ActionManager()

        with pytest.raises(ValueError, match="Tool unregistered_name is not registered"):
            manager._get_tool_schema("unregistered_name")


class TestActionManagerInitialization:
    def test_init_with_args_and_kwargs(self):

        def func1():
            return "func1"

        def func2():
            return "func2"

        def func3():
            return "func3"

        # Initialize with both positional and keyword tools
        manager = ActionManager(func1, func2, named_tool=func3)

        assert "func1" in manager.registry
        assert "func2" in manager.registry
        assert "func3" in manager.registry
        assert len(manager.registry) == 3

    def test_init_with_none_values_filtered(self):

        def valid_func():
            return "valid"

        # Pass None values that should be filtered out
        manager = ActionManager(valid_func, None, none_tool=None)

        # Only valid_func should be registered
        assert "valid_func" in manager.registry
        assert len(manager.registry) == 1


class TestActionManagerMCPNaming:
    @staticmethod
    def _tool(name: str):
        return SimpleNamespace(
            name=name,
            description=f"Call {name}",
            inputSchema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )

    def test_qualified_name_accepts_provider_limit(self):
        server_name = "a" * 50

        name = qualified_mcp_name(server_name, "request")

        assert name == f"mcp__{server_name}__request"
        assert len(name) == 64

    def test_qualified_name_requires_server_alias(self):
        with pytest.raises(ValueError, match="non-empty server alias"):
            qualified_mcp_name("", "request")

    @pytest.mark.asyncio
    async def test_load_mcp_tools_undecodable_config_is_a_value_error_naming_it(self, tmp_path):
        config = tmp_path / ".mcp.json"
        config.write_bytes(b'{"mcpServers": {"caf\xe9": {"command": "x"}}}')

        with pytest.raises(ValueError, match=str(config)) as raised:
            await load_mcp_tools(config_path=str(config))

        assert not isinstance(raised.value, UnicodeDecodeError)


class TestLoadMCPToolsFunction:
    @pytest.mark.asyncio
    async def test_load_mcp_tools_no_servers_error(self):
        with pytest.raises(ValueError, match="Either provide server_names or config_path"):
            await load_mcp_tools()


class TestActionManagerValidation:
    def test_action_manager_is_manager_subclass(self):
        manager = ActionManager()

        # ActionManager should have basic Manager characteristics
        assert hasattr(manager, "registry")
        assert isinstance(manager.registry, dict)

    def test_registry_tools_are_valid_tools(self):
        manager = ActionManager()

        def test_func(x: int) -> int:
            return x + 1

        # Register different types of tools
        manager.register_tool(test_func)
        tool_obj = Tool(func_callable=lambda: "test")
        manager.register_tool(tool_obj)

        # All registry values should be Tool objects
        for tool in manager.registry.values():
            assert isinstance(tool, Tool)
            assert hasattr(tool, "function")
            assert hasattr(tool, "tool_schema")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
