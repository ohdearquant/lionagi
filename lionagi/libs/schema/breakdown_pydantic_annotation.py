from typing import Any, get_args, get_origin

from pydantic import BaseModel

from lionagi.ln import is_pydantic_model_class


def breakdown_pydantic_annotation(
    model: type[BaseModel],
    max_depth: int | None = None,
    current_depth: int = 0,
) -> dict[str, Any]:
    """What each field of `model` holds, its inherited fields too: a type as it is, and a model as a dict of what its
    fields hold. A model that holds itself is given in full once, and as the class inside that."""
    if not is_pydantic_model_class(model):
        raise TypeError("Input must be a Pydantic model")
    return _fields(model, max_depth, current_depth, (), set())


def _fields(
    model: type[BaseModel],
    max_depth: int | None,
    depth: int,
    within: tuple[type[BaseModel], ...],
    holds_itself: set[type[BaseModel]],
) -> dict[str, Any]:
    if max_depth is not None and depth >= max_depth:
        raise RecursionError("Maximum recursion depth reached")
    within = (*within, model)

    def shown(held: Any) -> Any:
        if not is_pydantic_model_class(held):
            return held
        if held in within:
            holds_itself.add(held)
        if held in holds_itself:
            return held
        return _fields(held, max_depth, depth + 1, within, holds_itself)

    out: dict[str, Any] = {}
    for name, field in model.model_fields.items():
        held = field.annotation
        if get_origin(held) is list:
            # `typing.List` with nothing in brackets has list as its origin and no arguments
            out[name] = [shown(get_args(held)[0]) if get_args(held) else Any]
        else:
            out[name] = shown(held)
    return out
