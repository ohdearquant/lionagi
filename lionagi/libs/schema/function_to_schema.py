# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import ast
import inspect
import json
from collections.abc import Iterable
from types import UnionType
from typing import Any, ForwardRef, Literal, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, field_validator

from lionagi.libs.schema.extract_docstring import extract_docstring
from lionagi.libs.validate.common_field_validators import validate_model_to_type

py_json_msp = {
    "str": "string",
    "int": "number",
    "float": "number",
    "list": "array",
    "tuple": "array",
    "bool": "boolean",
    "dict": "object",
    "Dict": "object",
    "None": "null",
    "NoneType": "null",
}
# The generics whose spelling is read. Any other says no more than no annotation.
_GENERICS = frozenset(
    ("Annotated", "Dict", "List", "Optional", "Tuple", "Union", "dict", "list", "tuple")
)
# What `tuple[()]` is given, to tell it from a bare `tuple`.
_NO_ITEMS = ((),)


class FunctionSchema(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        validate_assignment=True,
        extra="forbid",
        arbitrary_types_allowed=True,
        use_enum_values=True,
    )

    name: str
    description: str | None = Field(
        None,
        description=(
            "A description of what the function does, used by the "
            "model to choose when and how to call the function."
        ),
    )
    parameters: dict[str, Any] | None = Field(
        None,
        description=(
            "The parameters the functions accepts, described as a JSON Schema object. "
            "See the guide (https://platform.openai.com/docs/guides/function-calling) "
            "for examples, and the JSON Schema reference for documentation about the "
            "format. Omitting parameters defines a function with an empty parameter list."
        ),
        validation_alias="request_options",
    )
    strict: bool | None = Field(
        None,
        description=(
            "Whether to enable strict schema adherence when generating the function call. "
            "If set to true, the model will follow the exact schema defined in the parameters "
            "field. Only a subset of JSON Schema is supported when strict is true."
        ),
    )

    @field_validator("parameters", mode="before")
    def _validate_parameters(cls, v):
        if v is None:
            return None
        if isinstance(v, dict):
            return v
        try:
            model_type = validate_model_to_type(cls, v)
            return model_type.model_json_schema()
        except Exception:
            raise ValueError(f"Invalid model type: {v}") from None

    def to_dict(self):
        return {"type": "function", "function": self.model_dump()}


def _last_name(node: ast.AST) -> str | None:
    """The last name of `Name` or `a.b.Name`; a call or a subscript can also have attributes."""
    root = node
    while isinstance(root, ast.Attribute):
        root = root.value
    if not isinstance(root, ast.Name):
        return None
    return node.attr if isinstance(node, ast.Attribute) else root.id


def _read_spelling(node: ast.AST) -> tuple[str | None, tuple[Any, ...]]:
    # Inspect the spelling only. Resolving arbitrary annotations can run user code.
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):  # an explicit forward reference can itself be stringized
            return _read_spelling(ast.parse(node.value.strip(), mode="eval").body)
        return ("None", ()) if node.value is None else (None, ())
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return "Union", (node.left, node.right)
    if isinstance(node, ast.Subscript):
        name = _last_name(node.value)
        args = tuple(node.slice.elts) if isinstance(node.slice, ast.Tuple) else (node.slice,)
        if name == "Literal":
            return name, tuple(ast.literal_eval(arg) for arg in args)
        return (name, args or _NO_ITEMS) if name in _GENERICS else (None, ())
    return _last_name(node), ()


def _read(annotation: Any) -> tuple[str | None, tuple[Any, ...]]:
    """The name of an annotation and what it is given in brackets. No name is no information."""
    if isinstance(annotation, ForwardRef):
        annotation = annotation.__forward_arg__
    if isinstance(annotation, str):
        try:
            annotation = ast.parse(annotation.strip(), mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            return None, ()
    if isinstance(annotation, ast.AST):
        try:
            return _read_spelling(annotation)
        except (SyntaxError, ValueError, RecursionError):
            return None, ()
    if annotation is None:
        return "None", ()
    origin = get_origin(annotation) or annotation
    name = "Union" if origin is UnionType else getattr(origin, "__name__", None)
    empty = _NO_ITEMS if origin is tuple and hasattr(annotation, "__args__") else ()
    return name, get_args(annotation) or empty


def _any_of(schemas: Iterable[dict[str, Any]]) -> dict[str, Any]:
    options: list[dict[str, Any]] = []
    for schema in schemas:
        if not schema:
            return {}
        options += [one for one in schema.get("anyOf", [schema]) if one not in options]
    return options[0] if len(options) == 1 else {"anyOf": options}


def _schema_of(annotation: Any) -> dict[str, Any] | None:
    """The JSON schema of the values an annotation allows: empty where it allows all, None where it cannot be read."""
    name, args = _read(annotation)
    if name == "Annotated" and args:
        return _schema_of(args[0])
    if name == "Union" and args:
        return _any_of(_schema_within(arg) for arg in args)
    if name == "Optional" and args:
        return _any_of([_schema_within(args[0]), {"type": "null"}])
    if name == "Literal" and args:
        kinds = {py_json_msp.get(type(value).__name__) for value in args}
        if None in kinds:  # a value JSON does not have, such as bytes
            return None
        kind = {"type": kinds.pop()} if len(kinds) == 1 else {}
        return {**kind, "enum": list(args)}
    if name in ("tuple", "Tuple") and args and not _is_ellipsis(args[-1]):
        return _fixed_array(() if args == _NO_ITEMS else args)
    if name in ("list", "tuple", "List", "Tuple"):
        return {"type": "array", "items": _schema_within(args[0]) if args else {}}
    if name == "Any":
        return {}
    return {"type": py_json_msp.get(name, name)} if name else None


def _schema_within(annotation: Any) -> dict[str, Any]:
    """The schema of an annotation inside another. One that cannot be read is a string here too, as it is where it
    stands alone."""
    schema = _schema_of(annotation)
    return {"type": "string"} if schema is None else schema


def _fixed_array(places: tuple[Any, ...]) -> dict[str, Any]:
    """An array with one item for each place. What goes where is said in words: `prefixItems` would say it,
    but Gemini takes no such field, and every provider takes a description."""
    count = {"minItems": len(places), "maxItems": len(places)}
    schemas = [_schema_within(place) for place in places]
    schema = {"type": "array", "items": _any_of(schemas) if schemas else {}, **count}
    said = [_in_words(one) for one in schemas]
    if len(set(said)) > 1:
        schema["description"] = "in this order: " + ", ".join(said)
    return schema


def _in_words(schema: dict[str, Any]) -> str:
    if "anyOf" in schema:
        return " or ".join(_in_words(one) for one in schema["anyOf"])
    if "enum" in schema:
        return " or ".join(json.dumps(value) for value in schema["enum"])
    return schema.get("type", "anything")


def _anything() -> dict[str, Any]:
    """Every kind of value JSON has. An empty schema says the same, but Gemini documents a parameter's type as
    required."""
    return {
        "anyOf": [
            {"type": "string"},
            {"type": "number"},
            {"type": "boolean"},
            {"type": "object"},
            {"type": "array", "items": {}},
            {"type": "null"},
        ]
    }


def _is_ellipsis(argument: Any) -> bool:
    return argument is ... or (isinstance(argument, ast.Constant) and argument.value is ...)


def function_to_schema(
    f_,
    style: Literal["google", "rest"] = "google",
    *,
    request_options: dict[str, Any] | None = None,
    strict: bool | None = None,
    func_description: str | None = None,
    parametert_description: dict[str, str] | None = None,
    return_obj: bool = False,
) -> dict:
    """Generate an OpenAI-format function schema from type hints and docstrings.
    func_description/parametert_description override extraction from the docstring."""
    func_name = f_.__name__

    if not func_description or not parametert_description:
        func_desc, params_desc = extract_docstring(f_, style)
        func_description = func_description or func_desc
        parametert_description = parametert_description or params_desc

    sig = inspect.signature(f_)
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "required": [],
    }

    if not request_options:
        for name, param in sig.parameters.items():
            annotated = param.annotation is not inspect.Parameter.empty
            schema = _schema_of(param.annotation) if annotated else None
            if not schema:
                schema = {"type": "string"} if schema is None else _anything()
            param_description = parametert_description.get(name)
            if order := schema.get("description"):
                param_description = f"{param_description} ({order})" if param_description else order

            # Assuming all parameters are required for simplicity
            parameters["required"].append(name)
            parameters["properties"][name] = {
                **schema,
                "description": param_description,
            }
    else:
        parameters = request_options

    params = {
        "name": func_name,
        "description": func_description,
        "parameters": parameters,
    }
    if strict:
        params["strict"] = strict

    if return_obj:
        return FunctionSchema(**params)
    return FunctionSchema(**params).to_dict()
