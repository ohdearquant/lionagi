# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from .nested import deep_update, get_target_container, nget, npop, nset

__all__ = [
    "get_target_container",
    "nget",
    "nset",
    "npop",
    "deep_update",
]
