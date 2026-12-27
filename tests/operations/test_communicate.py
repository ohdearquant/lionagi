import pytest
from pydantic import BaseModel

from lionagi.operations.communicate.communicate import prepare_communicate_kw


class SomeModel(BaseModel):
    data: str = "default"


@pytest.mark.asyncio
async def test_capped_parse_retries_limit_endpoint_calls(monkeypatch):
    from lionagi.ln import AlcallParams
    from lionagi.operations.parse.parse import parse
    from lionagi.testing import TestBranch

    monkeypatch.setattr(
        "lionagi.operations._defaults._PARSE_CALL",
        AlcallParams(retry_initial_delay=0, throttle_period=0),
    )
    branch = TestBranch.from_text(["not valid JSON"] * 10, log_config={"auto_save_on_exit": False})
    with pytest.warns(UserWarning, match="num_parse_retries"):
        kw = prepare_communicate_kw(branch, num_parse_retries=10, response_format=SomeModel)
    with pytest.raises(ValueError, match="Failed to parse response"):
        await parse(branch, "not valid JSON", kw["parse_param"])
    assert len(TestBranch.calls(branch)) == 6  # Initial parse call plus five retries.
