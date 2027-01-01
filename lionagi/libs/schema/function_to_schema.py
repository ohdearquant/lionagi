# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import inspect
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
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

    def handle_invalid_for_json_schema(self, schema: Any, error_info: str) -> dict[str, Any]:
        return {}

    def emit_warning(self, kind: Any, detail: str) -> None:
        pass


def _parameters(f_: Any, said: dict[str, str], strict: bool | None) -> dict[str, Any]:
    """The JSON schema of what a call of the function is validated against, with what is *said* of each parameter.

    A *strict* one asks for every field, as the providers that hold a model to a schema want it."""
    from lionagi.handlers import function_handler

    spec = function_handler(f_, name="arguments").spec
    schema = spec.model_json_schema(schema_generator=_Said)
    for name, one in schema["properties"].items():
        if text := said.get(name):
            one["description"] = text
    if strict:
        for form in (schema, *schema.get("$defs", {}).values()):
            if "properties" in form:
                form |= {"required": [*form["properties"]], "additionalProperties": False}
                for one in form["properties"].values():
                    one.pop("default", None)
    return {
        "required": [],
        **{k: v for k, v in schema.items() if k not in ("title", "description")},
    }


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

    if not request_options and inspect.isclass(f_) and issubclass(f_, BaseModel):
        request_options = f_
    parameters = request_options or _parameters(f_, parametert_description, strict)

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
