"""A required value in a ``models.yaml`` that is present but null is refused like an absent one."""

from __future__ import annotations

import pytest

from lionhub.providers._model_data import ModelDataError, ProviderModels

_ACCESSORS = ("section", "strings", "string_map", "records")


@pytest.mark.parametrize("accessor", _ACCESSORS)
def test_a_required_value_set_to_null_is_refused_naming_the_key(accessor: str) -> None:
    data = ProviderModels({"families": None}, "models.yaml.agy")

    with pytest.raises(ModelDataError, match=r"models\.yaml\.agy\.families: expected "):
        getattr(data, accessor)("families", required=True)


@pytest.mark.parametrize("accessor", _ACCESSORS)
def test_a_required_value_that_is_absent_is_refused_as_missing(accessor: str) -> None:
    data = ProviderModels({}, "models.yaml.agy")

    with pytest.raises(ModelDataError, match=r"models\.yaml\.agy\.families: missing"):
        getattr(data, accessor)("families", required=True)


@pytest.mark.parametrize(
    ("accessor", "empty"),
    [
        ("strings", ()),
        ("string_map", {}),
        ("records", ()),
    ],
)
def test_an_optional_value_absent_or_null_reads_as_empty(accessor: str, empty: object) -> None:
    absent = ProviderModels({}, "models.yaml.agy")
    null = ProviderModels({"families": None}, "models.yaml.agy")

    assert getattr(absent, accessor)("families") == empty
    assert getattr(null, accessor)("families") == empty


def test_an_optional_section_absent_or_null_reads_as_an_empty_section() -> None:
    absent = ProviderModels({}, "models.yaml.agy").section("families")
    null = ProviderModels({"families": None}, "models.yaml.agy").section("families")

    assert absent.keys() == ()
    assert null.keys() == ()


def test_a_required_value_that_is_present_still_reads() -> None:
    data = ProviderModels(
        {
            "families": {"pro": ["gemini-pro"]},
            "names": ["a"],
            "aliases": {"a": "b"},
            "rows": [{"name": "a"}],
        },
        "models.yaml.agy",
    )

    assert data.section("families", required=True).strings("pro", required=True) == ("gemini-pro",)
    assert data.strings("names", required=True) == ("a",)
    assert data.string_map("aliases", required=True) == {"a": "b"}
    assert data.records("rows", required=True)[0].string("name") == "a"
