# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Importing a module of lionagi registers nothing for the process (ADR-0165 D1)."""

import json
import logging
import subprocess
import sys

PROGRAM = """
import importlib, json, pkgutil, sys
import lionagi
from lionagi.ln import _utils
from lionagi.plugins.registry import PluginRegistry


def registered():
    return [
        sorted(_utils._ALLOWED_MODULE_PREFIXES),
        PluginRegistry._records,
        PluginRegistry._settings,
        len(PluginRegistry._modules),
    ]


before, modules, failed = registered(), 0, []
for found in pkgutil.walk_packages(lionagi.__path__, "lionagi.", onerror=failed.append):
    if found.name.endswith(".__main__"):
        continue  # it is a program, and runs
    try:
        importlib.import_module(found.name)
        modules += 1
    except ImportError as error:
        failed.append(f"{found.name}: {error}")
after = registered()
if "control" in sys.argv:
    _utils.register_type_prefix("control.")
    PluginRegistry.list_plugins()
    after = registered()
print(json.dumps([modules, failed, before == after], default=repr))
"""


def _run(*args):
    out = subprocess.run(
        [sys.executable, "-c", PROGRAM, *args], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout.splitlines()[-1])


def test_importing_every_module_leaves_what_is_kept_for_the_process_as_it_was():
    modules, failed, same = _run()
    assert modules > 100 and failed == []
    assert same
    assert not _run("control")[2]


def test_the_level_of_the_logger_is_left_to_the_program():
    program = "import logging, lionagi; print(logging.getLogger('lionagi').level)"
    out = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )
    assert out.stdout.split() == [str(logging.NOTSET)]
