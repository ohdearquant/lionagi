"""Makes the suite's own root impossible to delete: rmtree walks into a folder it may not write to, and stops.

The paths are written down before the lock goes on, so a caller can find and clear the root even if this process hangs
or is killed. Run by tests/test_run_directory_isolation.py.
"""

import json
import os
from pathlib import Path


def test_leave_the_run_directory_unremovable():
    home = Path(os.environ["LIONAGI_HOME"])
    locked = home / "locked"
    locked.mkdir(parents=True, exist_ok=True)
    (locked / "kept").write_text("x")
    Path(os.environ["PROBE_RESULT"]).write_text(
        json.dumps({"lionagi_home": str(home), "locked": str(locked)})
    )
    locked.chmod(0o500)
