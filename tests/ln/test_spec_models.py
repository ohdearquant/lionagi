"""End to end: Spec → FieldInfo → Model → Validation."""

import math
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from lionagi.ln.types import Operable, Spec, Undefined, Unset, _pydantic


class TestCreateField:
    def test_basic_field(self):
        spec = Spec(str, name="username")
        field_info = _pydantic.create_field(spec)

        assert field_info is not None
        assert field_info.annotation == str

    def test_field_with_default(self):
        spec = Spec(str, name="username", default="anonymous")
        field_info = _pydantic.create_field(spec)

        assert field_info.default == "anonymous"

    def test_a_default_without_a_truth_value(self):
        class Array:
            def __bool__(self):
                raise ValueError("the truth value of an array is ambiguous")

        array = Array()
        spec = Spec(Any, name="weights", default=array)

        assert _pydantic.create_field(spec).default is array

    def test_field_with_default_factory(self):
        spec = Spec(list, name="tags", default_factory=list)
        field_info = _pydantic.create_field(spec)

        assert field_info.default_factory is not None
        assert callable(field_info.default_factory)

    def test_nullable_field(self):
        spec = Spec(str, name="bio", nullable=True)
        field_info = _pydantic.create_field(spec)

        # Nullable fields should have default=None
        assert field_info.default is None
        assert field_info.annotation == str | None

    def test_listable_field(self):
        spec = Spec(str, name="tags", listable=True)
        field_info = _pydantic.create_field(spec)

        assert field_info.annotation == list[str]


class TestCreateModel:
    def test_basic_model_creation(self):
        specs = [
            Spec(str, name="username"),
            Spec(int, name="age"),
        ]
        operable = Operable(specs, name="User")

        UserModel = _pydantic.create_model(operable, "UserModelBasic")

        assert issubclass(UserModel, BaseModel)
        assert "username" in UserModel.model_fields
        assert "age" in UserModel.model_fields

    def test_model_with_defaults(self):
        specs = [
            Spec(str, name="username", default="anonymous"),
            Spec(int, name="age", default=0),
        ]
        operable = Operable(specs)

        UserModel = _pydantic.create_model(operable, "UserModelDefaults")
        instance = UserModel()

        assert instance.username == "anonymous"
        assert instance.age == 0

    def test_model_with_nullable_fields(self):
        specs = [
            Spec(str, name="username"),
            Spec(str, name="bio", nullable=True),
        ]
        operable = Operable(specs)

        UserModel = _pydantic.create_model(operable, "UserModelNullable")
        instance = UserModel(username="alice")

        assert instance.username == "alice"
        assert instance.bio is None

    def test_model_validation(self):
        specs = [
            Spec(str, name="username"),
            Spec(int, name="age"),
        ]
        operable = Operable(specs)

        UserModel = _pydantic.create_model(operable, "UserModelValidation")

        # Valid data
        user = UserModel(username="alice", age=30)
        assert user.username == "alice"
        assert user.age == 30

        # Invalid data
        with pytest.raises(ValidationError):
            UserModel(username="alice", age="not_an_int")

    def test_model_with_include(self):
        specs = [
            Spec(str, name="username"),
            Spec(int, name="age"),
            Spec(str, name="email"),
        ]
        operable = Operable(specs)

        UserModel = _pydantic.create_model(
            operable, "UserModelInclude", include={"username", "age"}
        )

        assert "username" in UserModel.model_fields
        assert "age" in UserModel.model_fields
        assert "email" not in UserModel.model_fields

    def test_model_with_exclude(self):
        specs = [
            Spec(str, name="username"),
            Spec(int, name="age"),
            Spec(str, name="password"),
        ]
        operable = Operable(specs)

        UserModel = _pydantic.create_model(operable, "UserModelExclude", exclude={"password"})

        assert "username" in UserModel.model_fields
        assert "age" in UserModel.model_fields
        assert "password" not in UserModel.model_fields


class TestEndToEnd:
    def test_spec_to_model_to_instance(self):
        # Step 1: Define specs
        specs = [
            Spec(str, name="name"),
            Spec(int, name="age"),
            Spec(str, name="email", nullable=True),
            Spec(list, name="tags", default_factory=list, listable=False),
        ]

        # Step 2: Create operable
        operable = Operable(specs, name="Person")

        # Step 3: Generate model
        PersonModel = _pydantic.create_model(operable, "PersonModel")

        # Step 4: Create instance
        person = PersonModel(name="Alice", age=30)

        # Step 5: Validate
        assert person.name == "Alice"
        assert person.age == 30
        assert person.email is None
        assert person.tags == []

    def test_operable_create_model_integration(self):
        specs = [
            Spec(str, name="username"),
            Spec(int, name="score", default=0),
        ]
        operable = Operable(specs, name="Player")

        # Use Operable's create_model method
        PlayerModel = operable.create_model(model_name="PlayerModel")

        assert issubclass(PlayerModel, BaseModel)
        player = PlayerModel(username="player1")
        assert player.username == "player1"
        assert player.score == 0

    def test_complex_types(self):
        specs = [
            Spec(dict[str, int], name="scores"),
            Spec(list[str], name="tags"),
        ]
        operable = Operable(specs)

        DataModel = _pydantic.create_model(operable, "DataModel")
        instance = DataModel(scores={"a": 1, "b": 2}, tags=["tag1", "tag2"])

        assert instance.scores == {"a": 1, "b": 2}
        assert instance.tags == ["tag1", "tag2"]


# callable default becomes default_factory


def test_a_field_uses_callable_metadata_as_default_factory():
    """A callable passed as default= to Spec becomes default_factory in FieldInfo."""
    factory = lambda: "computed"  # noqa: E731
    spec = Spec(str, name="result", default=factory, nullable=True)
    field_info = _pydantic.create_field(spec)

    # The callable must land in default_factory, not default
    assert field_info.default_factory is factory
    # A model built from this field should produce the factory's value
    specs = [spec]
    operable = Operable(specs)
    ResultModel = _pydantic.create_model(operable, "ResultModel")
    instance = ResultModel()
    assert instance.result == "computed"


class TestEdgeCases:
    def test_empty_operable(self):
        operable = Operable([])
        EmptyModel = _pydantic.create_model(operable, "EmptyModel")

        assert issubclass(EmptyModel, BaseModel)
        instance = EmptyModel()
        assert instance is not None

    def test_spec_without_name(self):
        specs = [
            Spec(str, name="valid"),
            Spec(int),  # No name
        ]
        operable = Operable(specs)

        with pytest.raises(
            ValueError,
            match="Pydantic model fields require a string name.*index 1",
        ):
            _pydantic.create_model(operable, "TestModel")

    def test_empty_string_name_is_not_collapsed_into_absence(self):
        def reject_bad(value):
            if value == "bad":
                raise ValueError("bad value")
            return value

        operable = Operable((Spec(str, name="", validator=reject_bad),))

        model_type = _pydantic.create_model(operable, "EmptyNameModel")

        assert tuple(model_type.model_fields) == ("",)
        assert model_type.model_validate({"": "value"}).model_dump() == {"": "value"}
        with pytest.raises(ValidationError, match="bad value"):
            model_type.model_validate({"": "bad"})

    def test_unresolved_specs_materialize_as_required_any_fields(self):
        operable = Operable(
            (
                Spec(Undefined, name="missing"),
                Spec(Unset, name="unresolved"),
            )
        )

        model_type = _pydantic.create_model(
            operable,
            "UnresolvedAnyFields",
        )
        marker = object()
        instance = model_type(missing={"nested": True}, unresolved=marker)

        for field in model_type.model_fields.values():
            assert field.annotation is Any
            assert field.is_required()
        with pytest.raises(ValidationError):
            model_type()
        assert instance.missing == {"nested": True}
        assert instance.unresolved is marker

    def test_unresolved_base_identity_is_preserved_in_model_cache_keys(self):
        class CacheBase(BaseModel):
            pass

        undefined = Operable((Spec(Undefined, name="value"),))
        unresolved = Operable((Spec(Unset, name="value"),))

        first = _pydantic.create_model(
            undefined,
            "UnresolvedCacheModel",
            base_type=CacheBase,
        )
        repeated = _pydantic.create_model(
            undefined,
            "UnresolvedCacheModel",
            base_type=CacheBase,
        )
        distinct = _pydantic.create_model(
            unresolved,
            "UnresolvedCacheModel",
            base_type=CacheBase,
        )

        assert repeated is first
        assert distinct is not first

    def test_model_cache_distinguishes_bool_and_int_defaults(self):
        class CacheBase(BaseModel):
            pass

        boolean = Operable((Spec(int, name="value", default=True),))
        integer = Operable((Spec(int, name="value", default=1),))

        boolean_model = _pydantic.create_model(
            boolean,
            "TypedDefaultCacheModel",
            base_type=CacheBase,
        )
        integer_model = _pydantic.create_model(
            integer,
            "TypedDefaultCacheModel",
            base_type=CacheBase,
        )

        assert boolean_model is not integer_model
        assert boolean_model.model_fields["value"].default is True
        assert integer_model.model_fields["value"].default == 1
        assert type(integer_model.model_fields["value"].default) is int

    def test_model_cache_distinguishes_signed_zero_defaults(self):
        class CacheBase(BaseModel):
            pass

        positive = Operable((Spec(float, name="value", default=0.0),))
        negative = Operable((Spec(float, name="value", default=-0.0),))
        positive_model = _pydantic.create_model(
            positive,
            "SignedZeroCacheModel",
            base_type=CacheBase,
        )
        negative_model = _pydantic.create_model(
            negative,
            "SignedZeroCacheModel",
            base_type=CacheBase,
        )

        assert positive_model is not negative_model
        assert math.copysign(1.0, positive_model.model_fields["value"].default) == 1.0
        assert math.copysign(1.0, negative_model.model_fields["value"].default) == -1.0

    def test_model_cache_keys_base_models_by_identity(self):
        class EqualModelMeta(type(BaseModel)):
            def __eq__(cls, other):
                return isinstance(other, EqualModelMeta)

            def __hash__(cls):
                return 1

        class AlphaBase(BaseModel, metaclass=EqualModelMeta):
            pass

        class BetaBase(BaseModel, metaclass=EqualModelMeta):
            pass

        fields = Operable((Spec(int, name="value"),))
        alpha = _pydantic.create_model(
            fields,
            "IdentityBaseCacheModel",
            base_type=AlphaBase,
        )
        beta = _pydantic.create_model(
            fields,
            "IdentityBaseCacheModel",
            base_type=BetaBase,
        )

        assert alpha is not beta
        assert issubclass(alpha, AlphaBase)
        assert issubclass(beta, BetaBase)

    def test_model_cache_keys_concrete_spec_types(self):
        class CacheBase(BaseModel):
            pass

        class RenamedSpec(Spec):
            @property
            def name(self):
                return "renamed"

        ordinary = Operable((Spec(int, name="value"),))
        renamed = Operable((RenamedSpec(int, name="value"),))
        ordinary_model = _pydantic.create_model(
            ordinary,
            "SpecIdentityCacheModel",
            base_type=CacheBase,
        )
        renamed_model = _pydantic.create_model(
            renamed,
            "SpecIdentityCacheModel",
            base_type=CacheBase,
        )

        assert ordinary_model is not renamed_model
        assert tuple(ordinary_model.model_fields) == ("value",)
        assert tuple(renamed_model.model_fields) == ("renamed",)

    def test_model_cache_constructs_one_class_under_concurrency(self, monkeypatch):
        class CacheBase(BaseModel):
            pass

        original = _pydantic._build_model
        build_calls = []

        def slow_build(*args, **kwargs):
            build_calls.append(None)
            time.sleep(0.05)
            return original(*args, **kwargs)

        monkeypatch.setattr(_pydantic, "_build_model", slow_build)
        fields = Operable((Spec(int, name="value"),))
        barrier = Barrier(2)

        def materialize():
            barrier.wait()
            return _pydantic.create_model(
                fields,
                "ConcurrentIdentityCacheModel",
                base_type=CacheBase,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = tuple(pool.map(lambda _: materialize(), range(2)))

        assert first is second
        assert len(build_calls) == 1

    def test_unresolved_listable_nullable_projection(self):
        operable = Operable((Spec(Unset, name="items", listable=True, nullable=True),))

        model_type = _pydantic.create_model(
            operable,
            "UnresolvedNullableList",
        )

        assert model_type(items=[1, "two"]).items == [1, "two"]
        assert model_type(items=None).items is None
