"""A Python function as a runtime handler (lionagi ADR-0157 D9 and Amendment 3).

The function's parameters become its spec: the fields the model is told about and every call is
validated against. A call runs the function with the validated fields passed by name, and what it
returns is the command's result; a function that raises fails the command with its error, as any
handler does.
"""

from __future__ import annotations

import inspect
import keyword
import typing
import warnings
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import BaseModel, ConfigDict, create_model

from lionagi.runtime.actor import Context, Effect, Handler
from lionagi.runtime.spec import Spec

__all__ = ("function_handler",)

_REFUSED_KINDS = {
    inspect.Parameter.POSITIONAL_ONLY: "is positional-only",
    inspect.Parameter.VAR_POSITIONAL: "collects extra positional arguments (*args)",
    inspect.Parameter.VAR_KEYWORD: "collects extra keyword arguments (**kwargs)",
}

# pydantic reads a field of this name as the model's settings, so it cannot carry an argument
_SETTINGS = "model_config"

# a parameter may share a name with a method of pydantic's BaseModel, such as `json` or `copy`: the
# field holds the argument and the request object is read only for its fields, so pydantic's warning
# about the shadowed method says nothing a caller can act on
_SHADOWED = r'Field name ".*" in ".*" shadows an attribute in parent "BaseModel"'


def function_handler(
    fn: Callable[..., Any],
    *,
    spec: Spec | None = None,
    name: str | None = None,
    effect: Effect = "write",
    requires: Iterable[str] = (),
) -> Handler:
    """A `Handler` that runs `fn`, for an actor to `register`.

    Without `spec`, the spec is a pydantic model built from `fn`'s signature: one field per
    parameter, its annotation the field's type (`Any` when it has none, and an `Annotated` type
    carries its `Field`, a description included), required when the parameter has no default and
    optional with that default when it has one. The spec refuses an argument the signature does not
    name. Its name is `name`, else the function's own name, and its description the first line of
    the function's docstring.

    With `spec`, that pydantic model is the spec. Each of its fields must be a parameter `fn` takes
    by name, and each parameter `fn` requires must be one of its fields. With `name` too, the spec
    is a subclass of it said under that name, and the model given is left as it is.

    A call passes every field of the validated request by name. A function that is not async runs
    on the event loop, as any handler does; one that blocks for long should be async or hand its
    work to a thread itself. `effect` and `requires` are the handler's (ADR-0152/C6 and the actor's
    privileges).

    Raises:
        TypeError: `fn` is not callable or is a class; a parameter is positional-only, `*args` or
            `**kwargs`; a parameter's name starts with an underscore or is `model_config`, which
            pydantic does not read as a field; an annotation cannot be resolved; the name is not a
            Python identifier; or `spec` and `fn` do not match as above.
    """
    if inspect.isclass(fn) or not callable(fn):
        raise TypeError(f"function_handler takes a function or a method, not {fn!r}")
    parameters = _parameters(fn)
    if spec is None:
        spec = _spec_from(fn, parameters, name if name is not None else _own_name(fn))
    else:
        if not (isinstance(spec, type) and issubclass(spec, BaseModel)):
            raise TypeError(f"spec must be a pydantic model class, not {spec!r}")
        _check_against(fn, spec, parameters)
        if name is not None:
            spec = _named(spec, name)
    fields = tuple(spec.model_fields)

    def call(request: BaseModel, ctx: Context) -> Any:
        return fn(**{field: getattr(request, field) for field in fields})

    return Handler(spec, call, frozenset(requires), effect)


def _label(fn: Callable[..., Any]) -> str:
    return getattr(fn, "__qualname__", None) or repr(fn)


def _own_name(fn: Callable[..., Any]) -> str:
    found = getattr(fn, "__name__", None)
    if not isinstance(found, str):
        raise TypeError(f"{fn!r} has no name of its own; pass name=")
    return found


def _check_name(name: str) -> str:
    if not (isinstance(name, str) and name.isidentifier() and not keyword.iskeyword(name)):
        raise TypeError(f"a handler's name must be a Python identifier, not {name!r}; pass name=")
    return name


def _parameters(fn: Callable[..., Any]) -> list[tuple[inspect.Parameter, Any]]:
    """Each parameter of `fn` with its resolved annotation, `Any` where it has none."""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError) as e:
        raise TypeError(f"{_label(fn)} has no signature to build a spec from: {e}") from e
    for parameter in signature.parameters.values():
        why = _REFUSED_KINDS.get(parameter.kind)
        if why is not None:
            raise TypeError(
                f"{_label(fn)}: parameter {parameter.name!r} {why}; a handler is called with its "
                "arguments by name, so each parameter must be one a caller can name"
            )
        if parameter.name.startswith("_") or parameter.name == _SETTINGS:
            raise TypeError(
                f"{_label(fn)}: parameter {parameter.name!r} cannot be a field of a pydantic model; "
                "rename it"
            )
    owner = fn if inspect.isroutine(fn) else type(fn).__call__
    try:
        hints = typing.get_type_hints(owner, include_extras=True)
    except Exception as e:  # a forward reference to a name that does not exist, or a bad annotation
        raise TypeError(
            f"the annotations of {_label(fn)} cannot be resolved: {type(e).__name__}: {e}"
        ) from e
    return [(p, hints.get(p.name, Any)) for p in signature.parameters.values()]


def _spec_from(
    fn: Callable[..., Any], parameters: list[tuple[inspect.Parameter, Any]], name: str
) -> Spec:
    fields: dict[str, Any] = {
        p.name: (annotation, ... if p.default is inspect.Parameter.empty else p.default)
        for p, annotation in parameters
    }
    doc = inspect.getdoc(fn)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=_SHADOWED, category=UserWarning)
        model = create_model(
            _check_name(name),
            __config__=ConfigDict(extra="forbid", protected_namespaces=()),
            __doc__=doc,
            __module__=getattr(fn, "__module__", None) or __name__,
            **fields,
        )
    model.__spec_name__ = name
    return model


def _check_against(
    fn: Callable[..., Any], spec: Spec, parameters: list[tuple[inspect.Parameter, Any]]
) -> None:
    """Refuse a spec whose fields `fn` cannot take, or that leaves out a parameter it requires."""
    taken = {p.name for p, _ in parameters}
    required = {p.name for p, _ in parameters if p.default is inspect.Parameter.empty}
    extra = sorted(set(spec.model_fields) - taken)
    if extra:
        raise TypeError(f"{spec.__name__} has fields {_label(fn)} does not take: {extra}")
    missing = sorted(required - set(spec.model_fields))
    if missing:
        raise TypeError(
            f"{_label(fn)} requires parameters {spec.__name__} has no field for: {missing}"
        )


def _named(spec: Spec, name: str) -> Spec:
    """A subclass of `spec` said under `name`; `spec` itself is not changed."""
    model = create_model(
        spec.__name__, __base__=spec, __doc__=spec.__doc__, __module__=spec.__module__
    )
    model.__spec_name__ = _check_name(name)
    return model
