# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The settings file of the user is read and written under one lock, so that no writer loses what another wrote."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

from lionagi.plugins._user_settings import (
    locked_user_settings,
    read_user_settings,
    user_settings_path,
)


def _write(name, hold=0.0):
    with locked_user_settings() as settings:
        time.sleep(hold)
        settings.setdefault("plugins", {})[name] = {"enabled": False}


def test_writers_that_meet_wait_for_each_other(plugin_home):
    """Without the lock the first would write back what it read before the others wrote."""
    names = {"one", "two", "three"}
    start = threading.Barrier(len(names))
    writers = [
        threading.Thread(target=lambda name=name: (start.wait(5), _write(name, hold=0.05)))
        for name in names
    ]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(5)
    assert set(read_user_settings()["plugins"]) == names


def test_a_writer_that_saw_no_file_does_not_empty_the_one_that_is_there_by_now(
    plugin_home, monkeypatch
):
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    _write("one")
    _write("two")
    assert set(read_user_settings()["plugins"]) == {"one", "two"}


def test_settings_that_did_not_change_are_not_written(plugin_home):
    _write("one")
    before = user_settings_path().stat().st_mtime_ns
    _write("one")
    assert user_settings_path().stat().st_mtime_ns == before


def test_the_plugins_are_imported_on_windows_which_has_no_fcntl():
    script = """
import sys
import lionagi.plugins
for name in [name for name in sys.modules if name.startswith("lionagi.plugins")]:
    del sys.modules[name]
sys.platform = "win32"
sys.modules["fcntl"] = None
import lionagi.plugins._user_settings as settings
assert settings._fcntl is None
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
