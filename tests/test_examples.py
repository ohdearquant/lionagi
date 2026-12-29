"""Every program in `examples/` that needs no model runs to its end."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NEEDS_A_MODEL = {"one_chat.py"}  # tests/conversation/test_one_chat_example.py runs it
PROGRAMS = sorted({p.name for p in (ROOT / "examples").glob("*.py")} - NEEDS_A_MODEL)


def test_there_are_programs_to_run():
    assert "without_a_model.py" in PROGRAMS


@pytest.mark.parametrize("name", PROGRAMS)
def test_an_example_runs(name, tmp_path):
    env = {
        **{k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")},
        "PYTHONPATH": str(ROOT),
        "PYTHONWARNINGS": "error::DeprecationWarning:__main__",
    }
    ran = subprocess.run(
        [sys.executable, str(ROOT / "examples" / name)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip()


def test_the_hook_of_the_example_keeps_one_file(capsys, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples"))
    import without_a_model

    # a copy, since the run deletes from it and the module stays imported
    monkeypatch.setattr(without_a_model, "FILES", dict(without_a_model.FILES))
    asyncio.run(without_a_model.main())
    out = capsys.readouterr().out
    assert "deleted notes.txt" in out and "refused: the plan stays" in out
    assert without_a_model.FILES == {"plan.txt": "ship it"}
    assert "double completed 42" in out and "fail failed None" in out


def test_the_readme_lists_every_example():
    text = (ROOT / "examples" / "README.md").read_text(encoding="utf-8")
    listed = {p.name for p in (ROOT / "examples").glob("*.py") if f"(./{p.name})" in text}
    assert listed == {*PROGRAMS, *NEEDS_A_MODEL}
