# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for `li stats host`: load average and memory pressure, read in process."""

from __future__ import annotations

import argparse
import errno
import json
import os
import subprocess
import sys
from datetime import datetime

import pytest

from lionhub.serve.cli import _host_load
from lionhub.serve.cli._host_load import (
    PRESSURE_LEVELS,
    REASON_UNRECOGNIZED,
    REASON_UNSUPPORTED_PLATFORM,
    host_load,
    load_average,
    memory_pressure,
)
from lionhub.serve.cli.machine import REASON_UNREADABLE, MachineError
from lionhub.serve.cli.stats import machine_result, run_stats

WRAPPER_KEYS = {"available", "value", "reason_code", "detail"}

on_darwin = pytest.mark.skipif(sys.platform != "darwin", reason="the pressure level is darwin's")


@pytest.fixture
def darwin_reads(monkeypatch):
    """Pretend to be darwin and hand back the raw level the test sets."""
    answer: dict[str, object] = {"raw": 1}

    def fake_read(name: str) -> int:
        assert name == "kern.memorystatus_vm_pressure_level"
        raw = answer["raw"]
        if isinstance(raw, BaseException):
            raise raw
        return raw  # type: ignore[return-value]

    monkeypatch.setattr(_host_load, "_platform", lambda: "darwin")
    monkeypatch.setattr(_host_load, "_read_sysctl_int", fake_read)
    return answer


# ── load average ─────────────────────────────────────────────────────────────


@pytest.mark.skipif(not hasattr(os, "getloadavg"), reason="no load average on this platform")
def test_load_average_carries_the_three_windows():
    wrapper = load_average()
    assert set(wrapper) == WRAPPER_KEYS
    assert wrapper["available"] is True
    value = wrapper["value"]
    assert set(value) == {"one_minute", "five_minutes", "fifteen_minutes"}
    assert all(isinstance(v, float) and v >= 0 for v in value.values())


def test_load_average_follows_the_order_getloadavg_returns(monkeypatch):
    monkeypatch.setattr(os, "getloadavg", lambda: (1.5, 2.5, 3.5))
    assert load_average()["value"] == {
        "one_minute": 1.5,
        "five_minutes": 2.5,
        "fifteen_minutes": 3.5,
    }


def test_a_python_without_getloadavg_says_so_rather_than_reporting_zero(monkeypatch):
    monkeypatch.delattr(os, "getloadavg", raising=False)
    wrapper = load_average()
    assert wrapper["available"] is False
    assert wrapper["value"] is None
    assert wrapper["reason_code"] == REASON_UNSUPPORTED_PLATFORM


def test_a_refused_load_average_read_is_unreadable(monkeypatch):
    def refuse():
        raise OSError("Load average was unobtainable")

    monkeypatch.setattr(os, "getloadavg", refuse)
    wrapper = load_average()
    assert wrapper["available"] is False
    assert wrapper["reason_code"] == REASON_UNREADABLE
    assert "unobtainable" in wrapper["detail"]


# ── memory pressure ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("raw", "level"), [(1, "normal"), (2, "warning"), (4, "critical")])
def test_each_kernel_level_is_named(darwin_reads, raw, level):
    darwin_reads["raw"] = raw
    wrapper = memory_pressure()
    assert wrapper["available"] is True
    assert wrapper["value"] == {"level": level, "raw": raw}


@pytest.mark.parametrize("raw", [0, 3, 8, -1])
def test_a_level_the_kernel_does_not_define_is_not_guessed(darwin_reads, raw):
    # 3 sits between warning and critical numerically and is still no level:
    # the values are notification bits, not a scale.
    darwin_reads["raw"] = raw
    wrapper = memory_pressure()
    assert wrapper["available"] is False
    assert wrapper["value"] is None
    assert wrapper["reason_code"] == REASON_UNRECOGNIZED
    assert str(raw) in wrapper["detail"]


def test_a_refused_sysctl_read_is_unreadable_with_the_kernels_reason(darwin_reads):
    darwin_reads["raw"] = OSError(errno.EPERM, os.strerror(errno.EPERM))
    wrapper = memory_pressure()
    assert wrapper["available"] is False
    assert wrapper["reason_code"] == REASON_UNREADABLE
    assert os.strerror(errno.EPERM) in wrapper["detail"]


def test_a_c_library_without_sysctlbyname_is_unreadable(darwin_reads):
    darwin_reads["raw"] = AttributeError("dlsym(RTLD_DEFAULT, sysctlbyname): symbol not found")
    wrapper = memory_pressure()
    assert wrapper["available"] is False
    assert wrapper["reason_code"] == REASON_UNREADABLE


def test_another_platform_is_not_read_and_not_reported_as_normal(monkeypatch):
    def must_not_read(name: str) -> int:
        raise AssertionError(f"read {name} on a platform that does not publish it")

    monkeypatch.setattr(_host_load, "_platform", lambda: "linux")
    monkeypatch.setattr(_host_load, "_read_sysctl_int", must_not_read)
    wrapper = memory_pressure()
    assert wrapper["available"] is False
    assert wrapper["value"] is None
    assert wrapper["reason_code"] == REASON_UNSUPPORTED_PLATFORM
    assert "linux" in wrapper["detail"]


@on_darwin
def test_the_live_kernel_answers_a_level_this_code_names():
    wrapper = memory_pressure()
    assert wrapper["available"] is True, wrapper
    assert wrapper["value"]["level"] in PRESSURE_LEVELS.values()
    assert PRESSURE_LEVELS[wrapper["value"]["raw"]] == wrapper["value"]["level"]


@on_darwin
def test_the_sysctl_reader_raises_the_kernels_errno_for_a_name_it_does_not_have():
    with pytest.raises(OSError) as caught:
        _host_load._read_sysctl_int("kern.no_such_counter_for_this_test")
    assert caught.value.errno == errno.ENOENT


# ── the whole read ───────────────────────────────────────────────────────────


def test_the_read_starts_no_process(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the host read started a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    for name in ("fork", "posix_spawn", "posix_spawnp", "system", "execv", "execvp"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, refuse)
    load = host_load()
    assert set(load["load_average"]) == WRAPPER_KEYS
    assert set(load["memory_pressure"]) == WRAPPER_KEYS
    if sys.platform == "darwin":
        assert load["load_average"]["available"] is True
        assert load["memory_pressure"]["available"] is True


def test_host_load_says_when_and_where_it_was_read():
    load = host_load()
    assert set(load) == {"read_at", "platform", "cpu_count", "load_average", "memory_pressure"}
    assert datetime.fromisoformat(load["read_at"]).utcoffset() is not None
    assert load["platform"] == sys.platform
    assert load["cpu_count"] == os.cpu_count()
    json.dumps(load)


# ── `li stats host` ──────────────────────────────────────────────────────────


def _host_args(*, as_json: bool = False) -> argparse.Namespace:
    return argparse.Namespace(stats_command="host", json=as_json)


def test_the_printout_names_each_figure(monkeypatch, darwin_reads, capsys):
    monkeypatch.setattr(os, "getloadavg", lambda: (1.25, 2.5, 3.75))
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    darwin_reads["raw"] = 2
    assert run_stats(_host_args()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("read at")
    assert lines[1].split() == ["platform", "darwin", "(12", "CPUs)"]
    assert lines[2].split()[2:5] == ["1.25", "2.50", "3.75"]
    assert lines[3].split() == ["memory", "pressure", "warning", "(2)"]


def test_the_printout_says_why_a_figure_is_missing(monkeypatch, capsys):
    monkeypatch.setattr(_host_load, "_platform", lambda: "linux")
    assert run_stats(_host_args()) == 0
    out = capsys.readouterr().out
    pressure = next(line for line in out.splitlines() if line.startswith("memory pressure"))
    assert f"unavailable ({REASON_UNSUPPORTED_PLATFORM})" in pressure
    assert "normal" not in pressure


def test_json_prints_the_same_object_the_machine_channel_returns(darwin_reads, capsys):
    assert run_stats(_host_args(as_json=True)) == 0
    printed = json.loads(capsys.readouterr().out)
    answered = machine_result(["host"])
    assert set(printed) == set(answered)
    assert printed["memory_pressure"] == answered["memory_pressure"]


def test_the_machine_channel_refuses_an_argument_rather_than_ignoring_it():
    with pytest.raises(MachineError) as caught:
        machine_result(["host", "--since", "1h"])
    assert caught.value.kind == "invalid_input"
