"""Writes down the constants as lionagi bound them, from inside a suite that loaded tests/conftest.py.

A file and not a print, so the answer survives pytest's output capture. Run by tests/test_run_directory_isolation.py.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from lionagi import _paths


def test_report_bound_paths():
    child_home = subprocess.run(
        [sys.executable, "-c", "from pathlib import Path; print(Path.home())"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    Path(os.environ["PROBE_RESULT"]).write_text(
        json.dumps(
            {
                "lionagi_home": str(_paths.LIONAGI_HOME),
                "runs_root": str(_paths.RUNS_ROOT),
                "env_lionagi_home": os.environ["LIONAGI_HOME"],
                "home": str(Path.home()),
                "child_home": child_home,
            }
        )
    )
