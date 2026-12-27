# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Whether a call failed because the store of its runs did not take what the call wrote."""

from __future__ import annotations

from lionagi.runtime.runstore import StoreError

__all__ = ("unrecorded", "unrecorded_in")


def unrecorded(error: BaseException) -> bool:
    return unrecorded_in(error) is not None


def unrecorded_in(error: BaseException | None) -> BaseException | None:
    """The failure of a store of runs that *error* is, or carries beside others inside exception groups."""
    if isinstance(error, BaseExceptionGroup):
        return next((e for e in map(unrecorded_in, error.exceptions) if e is not None), None)
    return error if isinstance(error, StoreError) else None
