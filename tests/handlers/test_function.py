"""A function as a runtime handler (lionagi ADR-0157 D13): its signature is the
spec the model reads and every call is held to, a call runs it with the validated fields by name, and
what cannot be called by name is refused when the handler is built."""

import asyncio
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, Field

from lionagi.handlers import function_handler
from lionagi.runtime import Actor, Kind, Message, Profile, RunRequest, render_guidance
from lionagi.runtime.actor import DEFAULT_HANDLERS
from lionagi.runtime.spec import spec_name

# A warning a handler raises fails the test. A resource another module left open and that a garbage
# collection finalizes during one of these tests reports as an unraisable warning here too; it is not
# this module's, and these tests open no connection, socket or file of their own.
pytestmark = [
    pytest.mark.filterwarnings("error"),
    pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning"),
]


def scripted(*turns: str):
    it = iter(turns)

    async def backend(messages: list[Message]) -> str:
        return next(it)

    return backend


def results(store, *handlers, turns):
    """The results of a scripted run over `handlers`, by alias."""
    actor = Actor("f", store=store)
    for handler in handlers:
        actor.register(handler)
    names = {h.name for h in handlers} | {h.name for h in DEFAULT_HANDLERS}
    profile = Profile(name="f", specs=frozenset(names), system="x")
    run = asyncio.run(
        actor.run(profile, RunRequest(inputs=("go",), max_turns=len(turns)), scripted(*turns))
    )
    return {e.alias: e.content for e in run.record if e.kind is Kind.RESULT}


def forecast(city: str, days: int = 3, unit: str = "c") -> str:
    """The weather for a city.

    The days run from today.
    """
    return f"{city}:{days}:{unit}"


async def slow_add(a: int, b: int) -> int:
    await asyncio.sleep(0)
    return a + b


def test_a_function_s_parameters_become_its_spec():
    handler = function_handler(forecast)
    spec = handler.spec
    assert handler.name == spec_name(spec) == "forecast"
    assert {n: f.is_required() for n, f in spec.model_fields.items()} == {
        "city": True,
        "days": False,
        "unit": False,
    }
    assert spec(city="Oslo").days == 3
    guidance = render_guidance(spec)
    assert guidance.splitlines() == [
        "forecast: The weather for a city.",
        "  city: str",
        "  days: int = 3",
        "  unit: str = 'c'",
    ]
    assert handler.effect == "write" and handler.requires == frozenset()


def test_a_scripted_run_calls_the_function_with_its_validated_arguments(store):
    r = results(
        store,
        function_handler(forecast),
        function_handler(slow_add),
        turns=(
            '<lact f1>forecast(city="Oslo")</lact>'
            '<lact f2>forecast(city="Rome", days="5", unit="f")</lact>'
            "<lact a>slow_add(a=2, b=40)</lact>",
            "done",
        ),
    )
    assert r["f1"].ok and r["f1"].value == "Oslo:3:c"  # the defaults reach the call
    assert r["f2"].ok and r["f2"].value == "Rome:5:f"  # "5" validated to the int the spec names
    assert r["a"].ok and r["a"].value == 42  # an async function is awaited


def test_an_argument_the_signature_does_not_name_or_a_missing_one_is_invalid(store):
    calls = []

    def note(text: str) -> str:
        calls.append(text)
        return text

    r = results(
        store,
        function_handler(note),
        turns=(
            '<lact x>note(text="a", txet="b")</lact><lact y>note()</lact>'
            '<lact z>note(text="c")</lact>',
            "done",
        ),
    )
    assert r["x"].ok is False and r["x"].reason == "invalid" and "txet" in r["x"].error
    assert r["y"].ok is False and r["y"].reason == "invalid" and "text" in r["y"].error
    assert r["z"].ok and calls == ["c"]  # neither refused call ran the function


def test_a_function_that_raises_is_a_failed_result_naming_the_error(store):
    def boom(n: int) -> int:
        raise LookupError(f"no row {n}")

    r = results(store, function_handler(boom), turns=("<lact b>boom(n=7)</lact>", "done"))
    assert r["b"].ok is False and r["b"].reason == "failed"
    assert r["b"].error == "LookupError: no row 7"


def test_a_function_that_yields_gives_the_list(store):
    def days(n: int):
        yield from range(n)

    async def nights(n: int):
        for i in range(n):
            yield i

    got = results(
        store,
        function_handler(days),
        function_handler(nights),
        turns=["<lact a>days(n=2)</lact><lact b>nights(n=3)</lact>", 'OUT{answer: "done"}'],
    )
    assert (got["a"].value, got["b"].value) == ([0, 1], [0, 1, 2])


def test_an_annotated_field_carries_its_description_and_an_unannotated_one_takes_anything():
    def tag(
        label: Annotated[str, Field(description="what the tag says", max_length=8)],
        payload=None,
    ) -> None:
        """Tag a thing."""

    spec = function_handler(tag).spec
    assert render_guidance(spec).splitlines() == [
        "tag: Tag a thing.",
        "  label: str  # what the tag says; at most 8 long",
        "  payload: Any = None",
    ]
    assert spec(label="x", payload={"any": [1]}).payload == {"any": [1]}
    with pytest.raises(ValueError, match="at most 8"):
        spec(label="x" * 9)


def test_a_parameter_named_like_a_pydantic_method_is_a_field_and_raises_no_warning(store):
    def save(json: str, copy: bool = False, model_name: str = "m") -> str:
        return f"{json}|{copy}|{model_name}"

    handler = function_handler(save)  # filterwarnings("error") turns a warning into a failure
    assert list(handler.spec.model_fields) == ["json", "copy", "model_name"]
    r = results(store, handler, turns=('<lact s>save(json="{}", copy=true)</lact>', "done"))
    assert r["s"].ok and r["s"].value == "{}|True|m"


def star(*names: str) -> None: ...


def double_star(**options: Any) -> None: ...


def positional(a: int, /, b: int) -> None: ...


def private(_hidden: int) -> None: ...


def settings(model_config: dict) -> None: ...


def unresolved(a: "NoSuchType") -> None: ...  # noqa: F821


@pytest.mark.parametrize(
    ("fn", "words"),
    [
        (star, "'names' collects extra positional arguments"),
        (double_star, "'options' collects extra keyword arguments"),
        (positional, "'a' is positional-only"),
        (private, "'_hidden' cannot be a field"),
        (settings, "'model_config' cannot be a field"),
        (unresolved, "cannot be resolved: NameError"),
        (forecast.__class__, "takes a function or a method"),
        ("forecast", "takes a function or a method"),
        (lambda x: x, "must be a Python identifier, not '<lambda>'"),
    ],
    ids=[
        "args",
        "kwargs",
        "positional-only",
        "underscore",
        "model-config",
        "forward-ref",
        "class",
        "not-callable",
        "lambda",
    ],
)
def test_what_cannot_be_called_by_name_is_refused_when_the_handler_is_built(fn, words):
    with pytest.raises(TypeError, match=words.replace("(", r"\(").replace(")", r"\)")):
        function_handler(fn)


def test_a_name_given_names_the_spec_and_must_be_an_identifier():
    assert function_handler(lambda x: x, name="echo").name == "echo"
    assert function_handler(forecast, name="weather").name == "weather"
    for bad in ("two words", "class", "", "1st"):
        with pytest.raises(TypeError, match="must be a Python identifier"):
            function_handler(forecast, name=bad)


class Forecast(BaseModel):
    """The weather, asked with a spec of its own."""

    city: str = Field(min_length=2)
    days: int = 1


def test_a_spec_given_is_the_spec_and_its_fields_must_fit_the_function(store):
    handler = function_handler(forecast, spec=Forecast)
    assert handler.spec is Forecast and handler.name == "forecast"
    r = results(
        store,
        handler,
        turns=('<lact a>forecast(city="Oslo")</lact><lact b>forecast(city="O")</lact>', "done"),
    )
    # the spec's own default reaches the call, and its own constraint refuses before the call
    assert r["a"].ok and r["a"].value == "Oslo:1:c"
    assert r["b"].ok is False and r["b"].reason == "invalid"

    class Wider(BaseModel):
        city: str
        country: str

    class Narrower(BaseModel):
        days: int

    with pytest.raises(TypeError, match=r"fields forecast does not take: \['country'\]"):
        function_handler(forecast, spec=Wider)
    with pytest.raises(
        TypeError, match=r"requires parameters Narrower has no field for: \['city'\]"
    ):
        function_handler(forecast, spec=Narrower)
    with pytest.raises(TypeError, match="must be a pydantic model class"):
        function_handler(forecast, spec=dict)


def test_a_spec_given_with_a_name_is_said_under_that_name_and_left_unchanged():
    handler = function_handler(forecast, spec=Forecast, name="weather")
    assert handler.name == "weather" and issubclass(handler.spec, Forecast)
    assert handler.spec is not Forecast and spec_name(Forecast) == "forecast"
    assert render_guidance(handler.spec).splitlines()[0] == (
        "weather: The weather, asked with a spec of its own."
    )


def test_effect_and_requires_reach_the_handler_and_a_bad_effect_is_refused():
    handler = function_handler(forecast, effect="read", requires=["net"])
    assert handler.effect == "read" and handler.requires == frozenset({"net"})
    with pytest.raises(ValueError, match="handler effect 'loud'"):
        function_handler(forecast, effect="loud")


def test_a_method_and_a_callable_object_build_from_their_own_parameters(store):
    class Counter:
        def __init__(self) -> None:
            self.total = 0

        def add(self, n: int) -> int:
            self.total += n
            return self.total

        def __call__(self, step: int = 1) -> int:
            return self.add(step)

    counter = Counter()
    by_method = function_handler(counter.add)
    by_object = function_handler(counter, name="tick")
    assert list(by_method.spec.model_fields) == ["n"]
    assert list(by_object.spec.model_fields) == ["step"]
    r = results(
        store, by_method, by_object, turns=("<lact a>add(n=5)</lact><lact t>tick()</lact>", "done")
    )
    assert r["a"].value == 5 and r["t"].value == 6


def test_building_a_handler_registers_nothing(store):
    actor = Actor("f", store=store)
    before = set(actor.handlers)
    handler = function_handler(forecast)
    assert set(actor.handlers) == before
    actor.register(handler)
    assert set(actor.handlers) == before | {"forecast"}
