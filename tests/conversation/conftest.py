import pytest

from lionagi.session import branch as branch_1x

from ._programs import New, Old


@pytest.fixture(params=[Old, New], ids=["1.x", "2"])
def program(request):
    return request.param


@pytest.fixture(autouse=True)
def _default_model_1x(monkeypatch):
    """A 1.x Branch given no model takes a scripted one: the one of the settings is found through lionhub,
    and these tests pass without it."""
    build = branch_1x._build_models

    def built(chat, parse, **given):
        return build(chat or Old().branch.chat_model, parse, **given)

    monkeypatch.setattr(branch_1x, "_build_models", built)
