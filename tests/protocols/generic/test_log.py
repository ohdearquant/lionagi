import json

import pytest

from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.log import Log


class TestLog:
    def test_create_from_dict(self):
        data = {"content": {"key": "value"}}
        log = Log.from_dict(data)
        assert log.content == data["content"]
        assert log._immutable is True

    def test_create_from_element(self):
        class TestElement(Element):
            field: str = "value"

        element = TestElement()
        log = Log.create(element)
        assert "field" in log.content
        assert log._immutable is False

    def test_immutability(self):
        log = Log.from_dict({"content": {"key": "value"}})

        with pytest.raises(AttributeError):
            log.content = {"new": "value"}

        with pytest.raises(AttributeError):
            log.new_field = "value"

    def test_invalid_creation(self):
        # Test invalid content type
        with pytest.raises(ValueError):
            Log(content="invalid")

        # Test invalid from_dict input
        with pytest.raises(ValueError):
            Log.from_dict("invalid")
