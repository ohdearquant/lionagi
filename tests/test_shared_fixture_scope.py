"""The repository test configuration applies to the core test tree."""

import os
from pathlib import Path

from lionagi.config import settings


def test_shared_isolation_and_fixtures(scripted_branch):
    assert Path(os.environ["HOME"]).name.startswith("lionagi-tests-home-")
    assert Path(os.environ["CODEX_HOME"]).name.startswith("lionagi-tests-codex-")
    home = Path(os.environ["LIONAGI_HOME"])
    if os.environ.get("LIONAGI_TEST_HOME"):
        assert home == Path(os.environ["LIONAGI_TEST_HOME"])
    else:
        assert home.name.startswith("lionagi-tests-")
    assert settings._dotenv_files == ()
    assert "LIONAGI_AGENT_DEPTH" not in os.environ
    assert "LIONAGI_MAX_SUBAGENTS" not in os.environ
    assert scripted_branch.messages == ()


async def test_shared_async_marker():
    assert True
