from collections.abc import Callable, Iterable
from typing import Any, TypeVar

R = TypeVar("R")
T = TypeVar("T")

__all__ = ("lcall",)


def _one_function(func: Any) -> Callable[..., Any]:
    if callable(func):
        return func
    held = list(func) if isinstance(func, Iterable) else []
    if len(held) == 1 and callable(held[0]):
        return held[0]
    raise ValueError("func must be callable, or an iterable that holds exactly one callable")


def _as_items(input_: Any, **options: bool) -> list[Any]:
    """The items the function is called with. A model is one of them, also when no option is set."""
    from pydantic import BaseModel

    if any(on for name, on in options.items() if name != "flatten_tuple_set"):
        from ._to_list import to_list

        return to_list(input_, **options)
    if isinstance(input_, BaseModel):
        return [input_]
    try:
        return list(input_)
    except TypeError:
        return [input_]


def _as_answer(
    out: list[Any], *, flatten: bool, dropna: bool, unique: bool, flatten_tuple_set: bool
) -> list[Any]:
    """What the function gave, each as it is when no option is set."""
    if not (flatten or dropna or unique):
        return out
    from ._to_list import to_list

    return to_list(
        out, flatten=flatten, dropna=dropna, unique=unique, flatten_tuple_set=flatten_tuple_set
    )


def lcall(
    input_: Iterable[T] | T,
    func: Callable[[T], R] | Iterable[Callable[[T], R]],
    /,
    *args: Any,
    input_flatten: bool = False,
    input_dropna: bool = False,
    input_unique: bool = False,
    input_use_values: bool = False,
    input_flatten_tuple_set: bool = False,
    output_flatten: bool = False,
    output_dropna: bool = False,
    output_unique: bool = False,
    output_flatten_tuple_set: bool = False,
    **kwargs: Any,
) -> list[R]:
    """Sync map of func over input with optional input/output flatten/dropna/unique transforms."""
    func = _one_function(func)
    output = {
        "flatten": output_flatten,
        "dropna": output_dropna,
        "unique": output_unique,
        "flatten_tuple_set": output_flatten_tuple_set,
    }
    _as_answer([], **output)  # options that do not go together are refused before the first call
    items = _as_items(
        input_,
        flatten=input_flatten,
        dropna=input_dropna,
        unique=input_unique,
        flatten_tuple_set=input_flatten_tuple_set,
        use_values=input_use_values,
    )
    out: list[Any] = []
    for item in items:
        try:
            out.append(func(item, *args, **kwargs))
        except InterruptedError:
            return out
    return _as_answer(out, **output)
