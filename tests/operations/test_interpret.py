import pytest

from lionagi.testing import LionAGIMockFactory


def make_mocked_branch_for_interpret():
    return LionAGIMockFactory.create_mocked_branch(
        name="BranchForTests_Interpret",
        user="tester_fixture",
        response="mocked_response_string",
        model="gpt-4.1-mini",
    )


@pytest.mark.asyncio
async def test_interpret_basic():
    """branch.interpret() calls communicate() with skip_validation and returns the response."""
    branch = make_mocked_branch_for_interpret()

    refined_prompt = await branch.interpret(
        text="User's raw input", domain="some_domain", style="concise"
    )
    assert refined_prompt == "mocked_response_string"
    assert len(branch.messages) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("given", "sent"), [({}, 0.1), ({"temperature": 0.7}, 0.7)])
async def test_interpret_asks_at_a_low_temperature_unless_told_another(given, sent):
    branch = make_mocked_branch_for_interpret()
    await branch.interpret("User's raw input", **given)
    assert branch.chat_model.invoke.call_args.kwargs["temperature"] == sent
