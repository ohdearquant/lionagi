import pytest
from pydantic import BaseModel

from tests.conversation._programs import New


class SomeModel(BaseModel):
    data: str = "default"


async def test_more_than_five_retries_are_five():
    made = New(*["not valid JSON"] * 10)
    with pytest.warns(UserWarning, match="num_parse_retries"), pytest.raises(ValueError):
        await made.branch.communicate("one", num_parse_retries=10, response_format=SomeModel)
    assert len(made.sent) == 7  # as in 1.x: the answer, and six to repair it
