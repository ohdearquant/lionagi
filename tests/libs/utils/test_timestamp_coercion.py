# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Timestamp coercion preserves epoch precedence and normalizes naive ISO values."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from lionagi.ln import _utils


def test_a_datetime_keeps_its_zone_and_one_without_is_utc():
    naive = datetime(2025, 1, 1, 12)
    aware = naive.replace(tzinfo=timezone(timedelta(hours=5)))
    assert _utils.coerce_created_at(aware) is aware
    assert _utils.coerce_created_at(naive) == naive.replace(tzinfo=UTC)


@pytest.mark.parametrize("value", [1704067200.5, "1704067200.5"])
def test_a_number_is_seconds_since_the_epoch(value):
    assert _utils.coerce_created_at(value) == datetime(2024, 1, 1, 0, 0, 0, 500000, tzinfo=UTC)
    assert _utils.coerce_created_at(1704067200) == datetime(2024, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "told"), [("not-a-date", "neither timestamp nor ISO"), ([1, 2], "got list")]
)
def test_what_is_no_date_is_refused(value, told):
    with pytest.raises(ValueError, match=told):
        _utils.coerce_created_at(value)


@pytest.mark.parametrize("value", [True, False])
def test_boolean_is_not_an_epoch(value):
    with pytest.raises(ValueError, match="bool"):
        _utils.coerce_created_at(value)


@pytest.mark.parametrize("value", ["2025-01-01", "2025-01-01T00:00:00"])
def test_naive_iso_string_is_utc(value):
    assert _utils.coerce_created_at(value) == datetime(2025, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize("suffix", ["Z", "z", "+00:00", ""])
@pytest.mark.parametrize("fraction", ["", ".1", ".12", ".123", ".1234", ".123456", ".1234567"])
def test_every_length_of_fraction_and_both_forms_of_z_are_read(suffix, fraction):
    assert _utils.coerce_created_at(f"2025-01-01T00:00:00{fraction}{suffix}") == datetime(
        2025, 1, 1, microsecond=int((fraction[1:] + "000000")[:6]), tzinfo=UTC
    )


def test_compact_numeric_string_keeps_epoch_precedence():
    assert _utils.coerce_created_at("20250101") == datetime.fromtimestamp(20250101, tz=UTC)


@pytest.mark.parametrize("value", ["1e300", "inf", "-inf", "nan", "-1e300"])
def test_out_of_range_numeric_string_raises_value_error(value):
    with pytest.raises(ValueError):
        _utils.coerce_created_at(value)


@pytest.mark.parametrize("exception", [OverflowError, OSError])
def test_platform_range_error_is_normalized(monkeypatch, exception):
    class RangeLimitedDatetime(datetime):
        @classmethod
        def fromtimestamp(cls, value, tz=None):
            raise exception("outside platform range")

    monkeypatch.setattr(_utils, "datetime", RangeLimitedDatetime)
    with pytest.raises(ValueError):
        _utils.coerce_created_at("1e300")
