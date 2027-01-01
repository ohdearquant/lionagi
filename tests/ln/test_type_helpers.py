"""``is_pydantic_model_class``. What it loads is in ``tests/test_lazy_names.py``."""

from typing import Optional

import pytest
from pydantic import BaseModel

from lionagi.ln import is_pydantic_model_class


class Example(BaseModel):
    value: int = 1


class RefusesSubclassChecks(type):
    def __subclasscheck__(cls, subclass):
        raise TypeError("no subclass check")


class WithoutClass:
    @property
    def __class__(self):
        raise TypeError("no class")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (BaseModel, True),
        (Example, True),
        (Example(), False),
        (int, False),
        (type("ModelFieldsOnly", (), {"model_fields": {}}), False),
        (None, False),
        ("Example", False),
        (list[Example], False),
        (Optional[Example], False),
        (WithoutClass(), False),
    ],
    ids=range(10),
)
def test_only_a_class_made_from_base_model_is_one(value, expected):
    assert is_pydantic_model_class(value) is expected


def test_a_check_that_is_refused_is_a_no(monkeypatch):
    monkeypatch.setattr("pydantic.BaseModel", RefusesSubclassChecks("Refuses", (), {}))
    assert is_pydantic_model_class(Example) is False
