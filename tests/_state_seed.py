# SPDX-License-Identifier: Apache-2.0
"""Opt-in helpers for state-backed test data."""


async def seed_progression_session(db, /, **session):
    """Create a progression, then its session, on the caller's existing store handle."""
    await db.create_progression(session["progression_id"])
    await db.create_session(session)
