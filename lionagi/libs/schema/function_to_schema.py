# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import ast
import inspect
from typing import Any, Literal

from pydantic import Field, field_validator

from lionagi.libs.schema.extract_docstring import extract_docstring
from lionagi.libs.validate.common_field_validators import validate_model_to_type
from lionagi.models import SchemaModel

py_json_msp = {
    "str": "string",
    "int": "number",
    "float": "number",
    "list": "array",
    "tuple": "array",
    "bool": "boolean",
    "dict": "object",
}


class FunctionSchema(SchemaModel):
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
        dict_ = super().to_dict()
        return {"type": "function", "function": dict_}


def _postponed_type(annotation: str) -> str:
    # Inspect the spelling only. Resolving arbitrary annotations can run user code.
    text = annotation.strip()
    if text in py_json_msp:
        return py_json_msp[text]
    try:
        node = ast.parse(text, mode="eval").body
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # An explicit forward reference can itself be stringized.
            text = node.value.strip()
            node = ast.parse(text, mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return "string"

    if isinstance(node, ast.Name) and text.isidentifier():
        return py_json_msp.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        # Only follow plain names. A call or subscript can also have attributes.
        root = node.value
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name):
            return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        if node.value.id in ("list", "dict", "tuple"):
            return py_json_msp[node.value.id]
    return "string"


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
            param_type = "string"
            if isinstance(param.annotation, str):
                param_type = _postponed_type(param.annotation)
            elif param.annotation is not inspect.Parameter.empty:
                param_type = py_json_msp.get(param.annotation.__name__, param.annotation.__name__)
            param_description = parametert_description.get(name)

            # Assuming all parameters are required for simplicity
            parameters["required"].append(name)
            parameters["properties"][name] = {
                "type": param_type,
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
