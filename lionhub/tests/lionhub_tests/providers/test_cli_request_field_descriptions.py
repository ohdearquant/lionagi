"""Every literal field description a CLI request class declares reaches its model."""

import ast
import inspect
import textwrap

import pytest

from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest
from lionhub.providers.openai.codex import CodexCodeRequest
from lionhub.providers.pi.cli import PiCodeRequest


def _declared_descriptions(model: type) -> dict[str, str]:
    """Map each annotated field to the literal ``description=`` in its class body.

    The keyword is found anywhere inside the field's default expression, so it is
    read the same way whether it is passed to ``Field`` directly or through a
    helper that builds ``Field`` keyword arguments.
    """
    (class_def,) = ast.parse(textwrap.dedent(inspect.getsource(model))).body
    declared = {}
    for node in class_def.body:
        if not (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            continue
        for call in ast.walk(node.value):
            if not isinstance(call, ast.Call):
                continue
            for keyword in call.keywords:
                if (
                    keyword.arg == "description"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                ):
                    declared[node.target.id] = keyword.value.value
    return declared


@pytest.mark.parametrize(
    ("model", "minimum"),
    [(ClaudeCodeRequest, 5), (CodexCodeRequest, 25), (PiCodeRequest, 15)],
    ids=lambda value: getattr(value, "__name__", str(value)),
)
def test_declared_field_descriptions_reach_the_model(model, minimum):
    declared = _declared_descriptions(model)
    assert len(declared) >= minimum, "the class body parse found too few descriptions"

    built = {name: model.model_fields[name].description for name in declared}

    assert built == declared
