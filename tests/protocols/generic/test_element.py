from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from lionagi.protocols.generic import element as element_mod
from lionagi.protocols.generic.element import ID, Element, validate_order


def test_UUID_creation():
    id_type = uuid4()
    assert isinstance(id_type, UUID)


def test_UUID_validation():
    uuid_str = "123e4567-e89b-42d3-a456-426614174000"
    id_type = ID.get_id(uuid_str)
    assert str(id_type) == uuid_str


def test_element_creation():
    element = Element()
    assert isinstance(element.id, UUID)
    assert isinstance(element.created_at, float)
    assert isinstance(element.metadata, dict)


def test_element_metadata_validation():
    element = Element(metadata={"key": "value"})
    assert element.metadata == {"key": "value"}


def test_element_timestamp(monkeypatch):
    # A moving clock: created_at must be stamped fresh from the clock at each
    # construction and advance between instances — the freshness/ordering property,
    # not merely equality to a chosen value.
    t0 = datetime(2024, 6, 1, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2024, 6, 1, 12, 0, 5, tzinfo=UTC)
    monkeypatch.setattr(element_mod, "now_utc", lambda: t0)
    first = Element()
    monkeypatch.setattr(element_mod, "now_utc", lambda: t1)
    second = Element()
    assert first.created_at == t0.timestamp()
    assert second.created_at == t1.timestamp()
    assert second.created_at > first.created_at


def test_element_equality():
    element1 = Element()
    element2 = Element()
    assert element1 != element2
    assert element1 == element1


def test_to_dict_and_to_json_take_include_and_exclude():
    element = Element()
    for mode in ("python", "json"):
        assert element.to_dict(mode=mode, include={"id"}) == {"id": str(element.id)}
    assert set(element.to_dict(exclude={"metadata"})) == {"id", "created_at"}


def test_element_to_dict():
    element = Element()
    element_dict = element.to_dict()
    assert isinstance(element_dict, dict)
    assert "id" in element_dict
    assert "created_at" in element_dict
    assert "metadata" in element_dict


def test_validate_order():
    element1 = Element()
    element2 = Element()
    order = validate_order([element1, element2])
    assert len(order) == 2
    assert order[0] == element1.id
    assert order[1] == element2.id


def test_id_class():
    element = Element()
    assert ID.get_id(element) == element.id
    assert ID.is_id(element.id) is True
    assert ID.is_id("invalid") is False


def test_element_from_dict():
    element = Element()
    element_dict = element.to_dict()
    new_element = Element.from_dict(element_dict)
    assert new_element.id == element.id
    assert new_element.created_at == element.created_at
    assert new_element.metadata == element.metadata


def test_invalid_UUID_validation():
    with pytest.raises(ValueError):
        UUID("invalid-uuid")


def test_element_metadata_class_mismatch():
    with pytest.raises(ValueError):
        Element(metadata={"lion_class": "invalid.class"})


def test_element_invalid_timestamp():
    with pytest.raises(ValueError):
        Element(created_at="invalid-timestamp")


def test_validate_order_invalid_input():
    with pytest.raises(ValueError):
        validate_order([1, 2, 3])


def test_element_hash():
    element = Element()
    assert hash(element) == hash(element.id)


def test_element_bool():
    element = Element()
    assert bool(element) is True


def test_element_class_name():
    assert Element.class_name() == "Element"
    assert Element.class_name(full=True) == "lionagi.protocols.generic.element.Element"


def test_element_from_dict_accepts_db_node_metadata_without_mutating_input():
    import uuid

    from lionagi.protocols.generic.element import Element

    original_data = {
        "id": str(uuid.uuid4()),
        "created_at": 1700000000.0,
        "node_metadata": {
            "lion_class": "lionagi.protocols.generic.element.Element",
            "a": 1,
            "b": "hello",
        },
    }
    original_node_metadata = dict(original_data["node_metadata"])

    elem = Element.from_dict(original_data)

    assert elem.metadata.get("a") == 1
    assert elem.metadata.get("b") == "hello"
    assert "lion_class" not in elem.metadata
    assert original_data["node_metadata"] == original_node_metadata


@pytest.mark.parametrize("key", ["metadata", "node_metadata"])
@pytest.mark.parametrize("metadata", [5, 0, "", "not a mapping", [1]])
def test_saved_metadata_that_is_no_mapping_is_refused(key, metadata):
    with pytest.raises(ValueError, match="^saved metadata must be a mapping, got (int|str|list)$"):
        Element.from_dict({key: metadata})
    assert Element.from_dict({key: None}).metadata == Element.from_dict({key: {}}).metadata == {}
