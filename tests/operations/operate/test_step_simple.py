"""Coverage tests for Step.request_operative and Step utility methods."""

import pytest
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from lionagi.models import FieldModel
from lionagi.operations.operate.step import Operative, Step


class TestStepBasicFunctionality:
    """Test basic Step functionality that should work."""

    def test_request_operative_basic(self):
        """Test basic request operative creation."""
        operative = Step.request_operative()

        assert isinstance(operative, Operative)
        assert operative.name is not None

    def test_request_operative_with_name(self):
        """Test request operative with custom name."""
        operative = Step.request_operative(operative_name="test_name")

        assert operative.name == "test_name"

    def test_request_operative_with_max_retries(self):
        """Test request operative with max retries."""
        operative = Step.request_operative(max_retries=5)

        assert operative.max_retries == 5

    def test_request_operative_with_auto_retry_parse_false(self):
        """Test request operative with auto_retry_parse disabled."""
        operative = Step.request_operative(auto_retry_parse=False)

        assert operative.auto_retry_parse is False

    def test_request_operative_with_auto_retry_parse_true(self):
        """Test request operative with auto_retry_parse enabled."""
        operative = Step.request_operative(auto_retry_parse=True)

        assert operative.auto_retry_parse is True

    def test_request_operative_with_reason_field(self):
        """Test request operative with reason field enabled."""
        operative = Step.request_operative(reason=True)

        assert isinstance(operative, Operative)

    def test_request_operative_with_actions_field(self):
        """Test request operative with actions field enabled."""
        operative = Step.request_operative(actions=True)

        assert isinstance(operative, Operative)

    def test_request_operative_with_reason_and_actions(self):
        """Test request operative with both reason and actions."""
        operative = Step.request_operative(reason=True, actions=True)

        assert isinstance(operative, Operative)

    def test_request_operative_with_field_models(self):
        """Test request operative with custom field models."""
        field_model = FieldModel(field="test_field", description="Test")
        operative = Step.request_operative(field_models=[field_model])

        assert isinstance(operative, Operative)

    def test_request_operative_with_base_type(self):
        """Test request operative with custom base type."""

        class CustomBase(BaseModel):
            test_field: str = "test"

        operative = Step.request_operative(base_type=CustomBase)

        assert isinstance(operative, Operative)


class TestStepParameterProcessing:
    """Test parameter processing edge cases."""

    @pytest.mark.parametrize(
        "name",
        [
            "config_dict",
            "doc",
            "exclude_fields",
            "field_descriptions",
            "frozen",
            "new_model_name",
            "parameter_fields",
            "request_params",
        ],
    )
    def test_an_argument_1x_ignored_is_refused_by_name(self, name):
        with pytest.raises(TypeError, match=f"no longer accepts '{name}'"):
            Step.request_operative(**{name: None})

    def test_request_operative_none_field_models(self):
        """Test that None field_models is handled."""
        operative = Step.request_operative(field_models=None)

        assert isinstance(operative, Operative)


class TestStepUtilityMethods:
    """Test Step as utility class."""

    def test_step_instantiation(self):
        """Test that Step can be instantiated."""
        step = Step()

        assert isinstance(step, Step)

    def test_step_static_methods_callable(self):
        """Test that Step static methods are callable."""
        assert callable(Step.request_operative)
        assert callable(Step.respond_operative)


class TestStepEdgeCases:
    """Test edge cases and error conditions."""

    def test_request_operative_single_field_model(self):
        """Test request operative with single field model."""
        field1 = FieldModel(field="unique_field", description="Single Field")

        operative = Step.request_operative(field_models=[field1])

        assert isinstance(operative, Operative)

    def test_request_operative_reason_already_in_field_models(self):
        """Test adding reason when it's already in field_models."""
        from lionagi.operations.fields import REASON_FIELD

        operative = Step.request_operative(field_models=[REASON_FIELD], reason=True)

        assert isinstance(operative, Operative)

    def test_request_operative_actions_already_in_field_models(self):
        """Test adding actions when already in field_models."""
        from lionagi.operations.fields import ACTION_REQUESTS_FIELD

        operative = Step.request_operative(field_models=[ACTION_REQUESTS_FIELD], actions=True)

        assert isinstance(operative, Operative)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
