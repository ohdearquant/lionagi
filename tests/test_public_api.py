# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Public-API smoke tests for top-level `lionagi` imports — regression guard for the lazy-export table."""

import pytest

# Module-level import, intentionally NOT importorskip: a broken
# lionagi/__init__.py must FAIL the entire test module, not skip it, or the
# regressions this file guards against would be masked instead of caught.
import lionagi as _lionagi  # noqa: E402 — must come after pytest import

# Sanity: pre-existing symbols — must always pass


class TestExistingPublicAPI:
    """Sanity check for pre-existing symbols — must pass on any branch; failure indicates a core export regression."""

    @pytest.mark.parametrize(
        "symbol",
        [
            "Branch",
            "Session",
            "iModel",
        ],
    )
    def test_core_session_symbols_importable(self, symbol: str) -> None:
        import lionagi

        obj = getattr(lionagi, symbol)
        assert obj is not None, f"lionagi.{symbol} resolved to None"

    def test_branch_direct_import(self) -> None:
        from lionagi import Branch

        assert Branch is not None

    def test_session_direct_import(self) -> None:
        from lionagi import Session

        assert Session is not None

    def test_imodel_direct_import(self) -> None:
        from lionagi import iModel

        assert iModel is not None


# __all__ consistency: every symbol in __all__ must be importable


class TestAllConsistency:
    """Every symbol declared in lionagi.__all__ must resolve without error.

    This catches stale __all__ entries that point to removed or renamed symbols.
    """

    def test_all_is_defined(self) -> None:
        import lionagi

        assert hasattr(lionagi, "__all__"), "lionagi must define __all__"
        assert isinstance(lionagi.__all__, tuple), "__all__ must be a tuple"
        assert len(lionagi.__all__) > 0, "__all__ must not be empty"

    @pytest.mark.parametrize(
        "symbol",
        # Use the module-level _lionagi import (plain `import lionagi`), NOT
        # importorskip.  importorskip inside parametrize args is evaluated at
        # collection time and silently skips the whole module on any import
        # error — exactly the failure mode this file is meant to catch.
        list(_lionagi.__all__),
    )
    def test_all_symbol_importable_via_getattr(self, symbol: str) -> None:
        try:
            getattr(_lionagi, symbol)
        except (AttributeError, ImportError) as exc:
            pytest.fail(
                f"lionagi.__all__ declares '{symbol}' but getattr raised "
                f"{type(exc).__name__}: {exc}"
            )

    def test_all_sorted_dunders_first(self) -> None:
        import lionagi

        dunder_names = [n for n in lionagi.__all__ if n.startswith("__")]
        regular_names = [n for n in lionagi.__all__ if not n.startswith("__")]

        assert list(dunder_names) == sorted(dunder_names), "__all__ dunder entries are not sorted"
        assert list(regular_names) == sorted(regular_names), (
            "__all__ regular entries are not globally sorted. "
            "The full regular-name list must be alphabetically ordered."
        )

        dunder_indices = [i for i, n in enumerate(lionagi.__all__) if n.startswith("__")]
        regular_indices = [i for i, n in enumerate(lionagi.__all__) if not n.startswith("__")]
        if dunder_indices and regular_indices:
            assert max(dunder_indices) < min(regular_indices), (
                "All dunder entries in __all__ must appear before regular entries"
            )

    def test_all_no_duplicates(self) -> None:
        import lionagi

        seen: set[str] = set()
        duplicates = []
        for name in lionagi.__all__:
            if name in seen:
                duplicates.append(name)
            seen.add(name)
        assert not duplicates, f"Duplicate entries in __all__: {duplicates}"
