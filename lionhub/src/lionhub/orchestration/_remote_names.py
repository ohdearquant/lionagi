# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The names a run on a remote host is recorded under on the caller's machine.

This module imports nothing, so the scheduler, ``li kill`` and ``li remote`` share these
names without loading the remote-run record or anything it imports.
"""

__all__ = ("KILL_ACTOR", "REMOTE_ACTOR", "REMOTE_SKILL")

#: The skill of the invocations row ``li remote run`` keeps for a run on another host.
REMOTE_SKILL = "remote"
#: The actor of a status change ``li remote`` makes to such a row.
REMOTE_ACTOR = "li_remote"
#: The actor of a status change ``li kill`` makes to such a row.
KILL_ACTOR = "li_kill"
