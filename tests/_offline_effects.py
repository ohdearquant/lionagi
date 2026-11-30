# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Keep process, signal and networking calls inside the test doubles."""

import asyncio
import os
import socket
import subprocess


def forbid_external_effects(monkeypatch, forbid):
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, forbid)
    for name in ("create_subprocess_exec", "create_subprocess_shell"):
        monkeypatch.setattr(asyncio, name, forbid)
    for name in ("kill", "killpg", "system"):
        monkeypatch.setattr(os, name, forbid, raising=False)
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, forbid)
    monkeypatch.setattr(socket, "create_connection", forbid)
