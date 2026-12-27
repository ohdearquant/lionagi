"""Representative callers retain their old serialized bytes and type results."""

import importlib

import pytest
from pydantic import BaseModel


def test_pydantic_class_callers_keep_classes_instances_and_rejections():
    from lionagi.adapters.spec_adapters._pydantic_model import build_model_type
    from lionagi.libs.validate.common_field_validators import validate_model_to_type

    class Choice(BaseModel):
        answer: int = 3

    assert validate_model_to_type(None, Choice) is Choice
    assert validate_model_to_type(None, Choice()) is Choice
    with pytest.raises(ValueError, match="BaseModel subclass or instance"):
        validate_model_to_type(None, {"answer": 3})
    assert issubclass(build_model_type(base_type=Choice), Choice)


def test_optional_dependency_probe_matches_find_spec():
    from lionagi.ln import is_import_installed

    for name in ("json", "lionagi", "lionagi_nonexistent_dependency_3583"):
        assert is_import_installed(name) == (importlib.util.find_spec(name) is not None)
