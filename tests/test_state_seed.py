# SPDX-License-Identifier: Apache-2.0

import pytest

from tests._state_seed import seed_progression_session


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [None, "progression", "session"])
async def test_seed_progression_session_preserves_write_order_and_failure(fail):
    calls = []
    saved_progressions = []
    metadata = {"tags": ["test"]}

    class Store:
        async def create_progression(self, progression_id):
            calls.append(("progression", progression_id))
            if fail == "progression":
                raise RuntimeError(fail)
            saved_progressions.append(progression_id)

        async def create_session(self, session):
            calls.append(("session", tuple(session.items())))
            if fail == "session":
                raise RuntimeError(fail)

    write = seed_progression_session(
        Store(), id="seed", metadata=metadata, progression_id="p", invocation_kind=None
    )
    if fail:
        with pytest.raises(RuntimeError, match=fail):
            await write
    else:
        await write

    assert calls[0] == ("progression", "p")
    if fail == "progression":
        assert calls == [("progression", "p")]
        assert saved_progressions == []
    else:
        assert calls[1:] == [
            (
                "session",
                (
                    ("id", "seed"),
                    ("metadata", metadata),
                    ("progression_id", "p"),
                    ("invocation_kind", None),
                ),
            )
        ]
        assert saved_progressions == ["p"]
