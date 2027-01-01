# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import inspect
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.errors import PydanticInvalidForJsonSchema
from pydantic.json_schema import GenerateJsonSchema

from lionagi.libs.schema.extract_docstring import extract_docstring
from lionagi.libs.validate.common_field_validators import validate_model_to_type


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


class _Said(GenerateJsonSchema):
    """Without titles, which only repeat the names. A type or a default that JSON has no word for is left out."""

    def field_title_should_be_set(self, schema: Any) -> bool:
        return False

    def generate_inner(self, schema: Any) -> dict[str, Any]:
        try:
            return super().generate_inner(schema)
        except (PydanticInvalidForJsonSchema, ValueError):
            return {}

    def default_schema(self, schema: Any) -> dict[str, Any]:
        try:
            told = super().default_schema(schema)
            json.dumps(told.get("default"), allow_nan=False)
            return told
        except Exception:  # the default is the caller's own, and its `repr` may raise anything
            return self.generate_inner(schema["schema"])

    def emit_warning(self, kind: Any, detail: str) -> None:
        pass


def _parameters(f_: Any, said: dict[str, str], spec: type[BaseModel] | None) -> dict[str, Any]:
    """The JSON schema of what a call of the function is validated against, with what is *said* of each parameter."""
    if spec is None:
        from lionagi.handlers import function_handler

        spec = function_handler(f_, name="arguments").spec
    try:
        schema = spec.model_json_schema(schema_generator=_Said)
    except Exception as e:  # a type of the caller's own writes its schema, and may raise anything
        raise TypeError(
            f"No JSON schema can be made of the parameters of {f_.__name__!r}: {e}"
        ) from e
    for name, one in schema.get("properties", {}).items():
        if text := said.get(name):
            one["description"] = text
    return {
        "required": [],
        **{k: v for k, v in schema.items() if k not in ("title", "description")},
    }


def _ask_for_all(schema: dict[str, Any]) -> None:
    """Makes every field of the schema a required one, as the providers that hold a model to a schema want it.

    They have no form for a mapping whose keys are not known, as `dict[str, int]`. It stays what it is: closed, it would
    take an empty one alone."""
    for form in (schema, *schema.get("$defs", {}).values()):
        if "properties" in form:
            form |= {"required": [*form["properties"]], "additionalProperties": False}
            for one in form["properties"].values():
                one.pop("default", None)


def function_to_schema(
    f_,
    style: Literal["google", "rest"] = "google",
    *,
    request_options: dict[str, Any] | None = None,
    strict: bool | None = None,
    func_description: str | None = None,
    parametert_description: dict[str, str] | None = None,
    return_obj: bool = False,
    _spec: type[BaseModel] | None = None,  # the model of the signature, where it is made already
) -> dict:
    """Generate an OpenAI-format function schema from type hints and docstrings.
    func_description/parametert_description override extraction from the docstring."""
    func_name = f_.__name__

    if not func_description or not parametert_description:
        func_desc, params_desc = extract_docstring(f_, style)
        func_description = func_description or func_desc
        parametert_description = parametert_description or params_desc

    parameters = request_options or f_
    if inspect.isclass(parameters) and issubclass(parameters, BaseModel):
        parameters = parameters.model_json_schema()
    elif not request_options:
        parameters = _parameters(f_, parametert_description, _spec)
    if strict and parameters is not request_options:  # a given schema is told as it was written
        _ask_for_all(parameters)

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
