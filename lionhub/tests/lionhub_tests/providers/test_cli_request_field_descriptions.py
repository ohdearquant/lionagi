"""Every field description a CLI request class declares reaches its model."""

import ast
import inspect
import textwrap

import pytest
from pydantic.fields import FieldInfo

from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest
from lionhub.providers.openai.codex import CodexCodeRequest
from lionhub.providers.pi.cli import PiCodeRequest


def _declared_descriptions(model: type) -> dict[str, str]:
    """Map each annotated field to the description its class body declares.

    The ``description=`` keyword is found anywhere inside the field's default
    expression, so it is read the same way whether it is passed to ``Field``
    directly or through a helper that builds ``Field`` keyword arguments. A string
    literal is taken as written and an f-string is evaluated in the model's module.
    A field annotated with a module-level ``Annotated`` alias takes the description
    of the alias's ``Field``, unless its own default declares one.
    """
    namespace = vars(inspect.getmodule(model))
    (class_def,) = ast.parse(textwrap.dedent(inspect.getsource(model))).body
    declared = {}
    for node in class_def.body:
        if not (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)):
            continue
        if isinstance(node.annotation, ast.Name):
            alias = namespace.get(node.annotation.id)
            for metadata in getattr(alias, "__metadata__", ()):
                if isinstance(metadata, FieldInfo) and metadata.description is not None:
                    declared[node.target.id] = metadata.description
        if node.value is None:
            continue
        for call in ast.walk(node.value):
            if not isinstance(call, ast.Call):
                continue
            for keyword in call.keywords:
                if keyword.arg != "description":
                    continue
                if isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                    declared[node.target.id] = keyword.value.value
                elif isinstance(keyword.value, ast.JoinedStr):
                    code = compile(ast.Expression(keyword.value), "<description>", "eval")
                    declared[node.target.id] = eval(code, dict(namespace))
    return declared


@pytest.mark.parametrize(
    "model",
    [ClaudeCodeRequest, CodexCodeRequest, PiCodeRequest],
    ids=lambda model: model.__name__,
)
def test_declared_field_descriptions_reach_the_model(model):
    declared = _declared_descriptions(model)
    assert declared, "the class body parse found no descriptions"

    built = {
        name: field.description
        for name, field in model.model_fields.items()
        if field.description is not None
    }

    assert built == declared
