"""Tests for lionagi.operations.fields imports, field constants and __all__ exports."""

import pytest


@pytest.mark.parametrize("nullable", [False, True])
def test_a_listable_action_required_takes_the_list_validator_and_its_defaults(nullable):
    from lionagi.adapters.spec_adapters import PydanticSpecAdapter
    from lionagi.ln.types import Operable
    from lionagi.operations.fields import get_default_field

    field = get_default_field("action_required", listable=True, nullable=nullable)
    info = PydanticSpecAdapter.create_field(field)
    model = PydanticSpecAdapter.create_model(Operable((field,)), "ListableActionRequired")

    assert info.annotation == (list[bool] | None if nullable else list[bool])
    assert model().action_required == (None if nullable else [])
    assert model(action_required=[True, True, False]).action_required == [True, False]


@pytest.mark.parametrize("kind", ["action_requests", "action_responses", "instruct", "reason"])
def test_asking_for_a_list_gives_a_list_and_asking_for_one_gives_one(kind):
    from lionagi.operations.fields import get_default_field

    assert get_default_field(kind, listable=True).is_listable
    assert not get_default_field(kind, listable=False).is_listable


class TestImports:
    """Test that all exports are importable."""

    def test_action_request_model_import(self):
        from lionagi.operations.fields import ActionRequestModel

        assert ActionRequestModel is not None
        assert isinstance(ActionRequestModel, type)

    def test_action_response_model_import(self):
        from lionagi.operations.fields import ActionResponseModel

        assert ActionResponseModel is not None
        assert isinstance(ActionResponseModel, type)

    def test_instruct_import(self):
        from lionagi.operations.fields import Instruct

        assert Instruct is not None
        assert isinstance(Instruct, type)

    def test_reason_import(self):
        from lionagi.operations.fields import Reason

        assert Reason is not None
        assert isinstance(Reason, type)

    def test_get_default_field_import(self):
        from lionagi.operations.fields import get_default_field

        assert get_default_field is not None
        assert callable(get_default_field)

    def test_action_requests_field_import(self):
        from lionagi.operations.fields import ACTION_REQUESTS_FIELD

        assert ACTION_REQUESTS_FIELD is not None

    def test_action_responses_field_import(self):
        from lionagi.operations.fields import ACTION_RESPONSES_FIELD

        assert ACTION_RESPONSES_FIELD is not None

    def test_action_required_field_import(self):
        from lionagi.operations.fields import ACTION_REQUIRED_FIELD

        assert ACTION_REQUIRED_FIELD is not None

    def test_instruct_field_import(self):
        from lionagi.operations.fields import INSTRUCT_FIELD

        assert INSTRUCT_FIELD is not None

    def test_list_instruct_field_model_import(self):
        from lionagi.operations.fields import LIST_INSTRUCT_FIELD_MODEL

        assert LIST_INSTRUCT_FIELD_MODEL is not None

    def test_reason_field_import(self):
        from lionagi.operations.fields import REASON_FIELD

        assert REASON_FIELD is not None

    def test_multiple_imports_same_object(self):
        import lionagi.operations.fields as fields_module

        first = fields_module.ActionRequestModel
        second = fields_module.ActionRequestModel
        assert first is second


class TestExports:
    """Test __all__ exports."""

    def test_all_exports_present(self):
        import lionagi.operations.fields as fields_module

        for name in fields_module.__all__:
            assert hasattr(fields_module, name), f"Missing: {name}"
            assert getattr(fields_module, name) is not None

    def test_all_exports_list(self):
        from lionagi.operations.fields import __all__

        expected = {
            "ACTION_REQUESTS_FIELD",
            "ACTION_RESPONSES_FIELD",
            "ACTION_REQUIRED_FIELD",
            "INSTRUCT_FIELD",
            "LIST_INSTRUCT_FIELD_MODEL",
            "REASON_FIELD",
            "ActionRequestModel",
            "ActionResponseModel",
            "Instruct",
            "Reason",
            "get_default_field",
        }
        assert set(__all__) == expected


class TestErrorHandling:
    """Test error handling for invalid imports."""

    def test_invalid_attribute_raises_attribute_error(self):
        import lionagi.operations.fields as fields_module

        with pytest.raises(AttributeError) as exc_info:
            _ = fields_module.NonExistentAttribute

        assert "has no attribute" in str(exc_info.value)

    def test_invalid_attribute_error_message(self):
        import lionagi.operations.fields as fields_module

        with pytest.raises(AttributeError) as exc_info:
            _ = fields_module.InvalidField

        error_msg = str(exc_info.value)
        assert "lionagi.operations.fields" in error_msg
        assert "InvalidField" in error_msg


class TestFieldGeneration:
    """Test dynamic field generation using get_default_field."""

    @pytest.mark.parametrize(
        ("constant", "name", "base", "listable"),
        [
            ("ACTION_REQUESTS_FIELD", "action_requests", "ActionRequestModel", True),
            ("ACTION_RESPONSES_FIELD", "action_responses", "ActionResponseModel", True),
            ("ACTION_REQUIRED_FIELD", "action_required", "bool", False),
            ("INSTRUCT_FIELD", "instruct_model", "Instruct", False),
            ("LIST_INSTRUCT_FIELD_MODEL", "instruct_model", "Instruct", True),
            ("REASON_FIELD", "reason", "Reason", False),
        ],
    )
    def test_field_constants_have_explicit_golden_shape(self, constant, name, base, listable):
        import lionagi.operations.fields as fields
        from lionagi.adapters.spec_adapters import PydanticSpecAdapter

        field = getattr(fields, constant)
        expected = bool if base == "bool" else getattr(fields, base)
        if listable:
            expected = list[expected]
        info = PydanticSpecAdapter.create_field(field)

        assert field.name == name
        assert field.is_listable is listable
        assert field.is_nullable is True
        assert info.annotation == expected | None
        assert info.default is None
        assert info.default_factory is None
        assert not info.is_required()

    def test_all_field_constants_created(self):
        from lionagi.operations.fields import (
            ACTION_REQUESTS_FIELD,
            ACTION_REQUIRED_FIELD,
            ACTION_RESPONSES_FIELD,
            INSTRUCT_FIELD,
            LIST_INSTRUCT_FIELD_MODEL,
            REASON_FIELD,
        )

        for field in [
            ACTION_REQUESTS_FIELD,
            ACTION_RESPONSES_FIELD,
            ACTION_REQUIRED_FIELD,
            INSTRUCT_FIELD,
            LIST_INSTRUCT_FIELD_MODEL,
            REASON_FIELD,
        ]:
            assert field is not None

    def test_classes_and_functions_are_correct_types(self):
        from lionagi.operations.fields import (
            ActionRequestModel,
            ActionResponseModel,
            Instruct,
            Reason,
            get_default_field,
        )

        assert isinstance(ActionRequestModel, type)
        assert isinstance(ActionResponseModel, type)
        assert isinstance(Instruct, type)
        assert isinstance(Reason, type)
        assert callable(get_default_field)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
