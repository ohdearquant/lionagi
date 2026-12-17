# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for `li doctor` — environment/install preflight checks."""

from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi.service.connections.registry import _NO_CATALOG_REASON
from lionhub.serve.cli.doctor import (
    _STUDIO_READINESS_URL_DEFAULT,
    _check_core_deps,
    _check_imports,
    _check_lionagi_home,
    _check_python,
    _check_studio_daemon,
    _check_version,
    _looks_editable,
    _readiness_verdict,
    add_doctor_subparser,
    collect_checks,
    run_doctor,
)


def _doctor_args(*args):
    parser = argparse.ArgumentParser()
    add_doctor_subparser(parser.add_subparsers(required=True))
    return parser.parse_args(["doctor", *args])


def test_plain_doctor_sends_no_account_probe(monkeypatch, capsys):
    from lionhub.serve.cli import doctor

    async def unexpected_probe(name):
        pytest.fail("plain doctor attempted an account probe")

    monkeypatch.setattr(doctor, "_probe_anthropic_account", unexpected_probe)
    monkeypatch.setattr(
        doctor, "collect_checks", lambda: {"python": {"status": "ok", "detail": "ready"}}
    )
    assert doctor.run_doctor(_doctor_args("--json")) == 0
    assert json.loads(capsys.readouterr().out) == {"python": {"status": "ok", "detail": "ready"}}


@pytest.fixture
def operator_terminal(monkeypatch):
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)


def test_account_probe_refuses_without_an_interactive_terminal(monkeypatch, capsys):
    import sys

    from lionhub.serve.cli import doctor

    async def unexpected_probe(name):
        pytest.fail("the probe ran without a terminal")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(doctor, "_probe_anthropic_account", unexpected_probe)
    assert doctor.run_doctor(_doctor_args("--probe-anthropic-account", "primary")) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "only from an interactive terminal" in captured.err


@pytest.mark.usefixtures("operator_terminal")
def test_account_probe_uses_only_the_explicit_operator_mode(monkeypatch, capsys):
    from lionhub.providers.anthropic.messages import _AccountProbeResult
    from lionhub.serve.cli import doctor

    async def probe(name):
        return _AccountProbeResult(name, "probe-attempt", 200, None, True)

    monkeypatch.setattr(doctor, "_probe_anthropic_account", probe)
    monkeypatch.setattr(doctor, "collect_checks", lambda: pytest.fail("probe ran ordinary checks"))
    assert doctor.run_doctor(_doctor_args("--probe-anthropic-account", "primary", "--json")) == 0
    assert json.loads(capsys.readouterr().out) == {
        "attempt_id": "probe-attempt",
        "account": "primary",
        "http_status": 200,
        "provider_error_type": None,
        "cleared": True,
    }


@pytest.mark.usefixtures("operator_terminal")
def test_nonbilling_account_probe_reports_the_refusal_code(monkeypatch, capsys):
    from lionagi.service.accounts._types import AccountRoutingError, RouterErrorCode
    from lionhub.serve.cli import doctor

    async def probe(name):
        raise AccountRoutingError(
            RouterErrorCode.PROBE_BLOCK_NOT_BILLING, account=name, block_reason="ceiling_exceeded"
        )

    monkeypatch.setattr(doctor, "_probe_anthropic_account", probe)
    assert doctor.run_doctor(_doctor_args("--probe-anthropic-account", "primary", "--json")) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "Account probe refused "
        "(probe_block_not_billing account=primary block_reason=ceiling_exceeded).\n"
    )


def test_account_probe_selects_its_endpoint_from_the_composed_catalog(monkeypatch):
    import warnings

    from lionagi.ln.concurrency import run_async
    from lionagi.service.connections import compose_provider_catalog, match_endpoint
    from lionhub.providers import get_provider_manifest
    from lionhub.serve.cli import doctor

    catalog = compose_provider_catalog(get_provider_manifest())
    endpoint_class = type(match_endpoint("anthropic", "messages", provider_catalog=catalog))
    probed = []

    async def probe_blocked_account(self, name):
        probed.append((type(self), name))
        return "probed"

    monkeypatch.setattr(endpoint_class, "probe_blocked_account", probe_blocked_account)
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        result = run_async(doctor._probe_anthropic_account("primary"))

    assert result == "probed"
    assert probed == [(endpoint_class, "primary")]
    assert [w for w in record if _NO_CATALOG_REASON in str(w.message)] == []


# _looks_editable


def test_looks_editable_true_under_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    pkg_dir = tmp_path / "src" / "lionagi"
    pkg_dir.mkdir(parents=True)
    module_file = pkg_dir / "__init__.py"
    module_file.write_text("")
    assert _looks_editable(str(module_file)) is True


def test_looks_editable_false_without_pyproject(tmp_path: Path) -> None:
    module_file = tmp_path / "lonely" / "__init__.py"
    module_file.parent.mkdir(parents=True)
    module_file.write_text("")
    assert _looks_editable(str(module_file)) is False


def test_looks_editable_false_for_none() -> None:
    assert _looks_editable(None) is False


# _check_version


def test_check_version_ok_when_import_succeeds() -> None:
    result = _check_version()
    assert result["status"] in ("ok", "warn")
    assert "lionagi" in result["detail"]


def test_check_version_ok_for_non_editable_wheel_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wheel install (site-packages, no pyproject.toml above) is healthy: ok, not warn."""
    import lionagi

    wheel_pkg = tmp_path / "site-packages" / "lionagi"
    wheel_pkg.mkdir(parents=True)
    monkeypatch.setattr(lionagi, "__file__", str(wheel_pkg / "__init__.py"))

    result = _check_version()

    assert result["status"] == "ok"
    assert "editable" not in result["detail"]


def test_check_version_fail_on_broken_import(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def _broken_import(name, *args, **kwargs):
        if name == "lionagi":
            raise ImportError("simulated broken install")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _broken_import)
    result = _check_version()
    assert result["status"] == "fail"
    assert "simulated broken install" in result["detail"]


# _check_python


def test_check_python_warns_outside_venv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.prefix", "/usr")
    monkeypatch.setattr("sys.base_prefix", "/usr")
    result = _check_python()
    assert result["status"] == "warn"
    assert "virtualenv" in result["detail"]


def test_check_python_ok_inside_venv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.prefix", "/venv")
    monkeypatch.setattr("sys.base_prefix", "/usr")
    result = _check_python()
    assert result["status"] == "ok"


# _check_imports


def test_check_imports_all_ok_on_healthy_install() -> None:
    results = _check_imports()
    assert all(r["status"] == "ok" for r in results.values())


def test_check_imports_reports_broken_module(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    real_import_module = importlib.import_module

    def _broken(name, *args, **kwargs):
        if name == "lionagi.operations":
            raise ImportError("root cause: missing dependency 'frobnicator'")
        return real_import_module(name, *args, **kwargs)

    monkeypatch.setattr("lionhub.serve.cli.doctor.importlib.import_module", _broken)
    results = _check_imports()
    assert results["lionagi.operations"]["status"] == "fail"
    assert "frobnicator" in results["lionagi.operations"]["detail"]
    assert results["lionagi"]["status"] == "ok"


# _check_core_deps


def test_check_core_deps_all_ok() -> None:
    results = _check_core_deps()
    assert set(results) == {"pydantic", "httpx", "sqlalchemy", "aiosqlite", "psutil"}
    assert all(r["status"] == "ok" for r in results.values())


def test_check_core_deps_reports_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    real_import_module = importlib.import_module

    def _broken(name, *args, **kwargs):
        if name == "pydantic":
            raise ModuleNotFoundError("No module named 'pydantic'")
        return real_import_module(name, *args, **kwargs)

    monkeypatch.setattr("lionhub.serve.cli.doctor.importlib.import_module", _broken)
    results = _check_core_deps()
    assert results["pydantic"]["status"] == "fail"
    assert results["httpx"]["status"] == "ok"


# _check_studio_daemon


def test_check_studio_daemon_unreachable_is_warn_not_fail(monkeypatch) -> None:
    import urllib.error

    url = "http://studio.example.test/api/admin/readiness"

    def _offline(request, *, timeout):
        assert request.full_url == url
        assert timeout == 0.5
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("urllib.request.urlopen", _offline)
    result = _check_studio_daemon(url=url, timeout=0.5)
    assert result["status"] == "warn"
    assert url in result["detail"]


def test_studio_default_target_is_readiness_not_the_composite_report() -> None:
    """The composite report walks the recent session page, so its cost grows with
    stored message volume and it can stop answering entirely while every other
    route serves. Pointing this check back at it reports a working daemon as
    unreachable, so the endpoint choice is pinned here deliberately."""
    assert _STUDIO_READINESS_URL_DEFAULT.endswith("/api/admin/readiness")


# _readiness_verdict
# Readiness answers 200 for all three of its states, so these assert the verdict
# is taken from the body. A code-only check would pass every one of them.


def test_readiness_verdict_healthy_is_ok() -> None:
    body = json.dumps({"status": "healthy", "detail": "store answered"}).encode()
    result = _readiness_verdict("http://x/api/admin/readiness", body)
    assert result["status"] == "ok"
    assert "store answered" in result["detail"]


@pytest.mark.parametrize("state", ["slow", "unavailable"])
def test_readiness_verdict_degraded_store_is_warn(state: str) -> None:
    body = json.dumps({"status": state, "detail": "d"}).encode()
    result = _readiness_verdict("http://x/api/admin/readiness", body)
    assert result["status"] == "warn"
    assert state in result["detail"]


def test_readiness_verdict_malformed_body_is_unknown() -> None:
    result = _readiness_verdict("http://x/api/admin/readiness", b"<html>not json</html>")
    assert result["status"] == "unknown"


def test_readiness_verdict_missing_status_key_is_unknown() -> None:
    body = json.dumps({"detail": "no status field"}).encode()
    result = _readiness_verdict("http://x/api/admin/readiness", body)
    assert result["status"] == "unknown"


@pytest.mark.parametrize(
    "body",
    [
        {"status": "brand-new-state"},
        # "unhealthy" is explained only by a scheduler that is not ready
        {"status": "unhealthy", "detail": "d"},
        {"status": "unhealthy", "detail": "d", "scheduler": {"ready": True}},
    ],
)
def test_readiness_verdict_unrecognised_status_is_unknown(body: dict) -> None:
    """An unknown verdict has established nothing, so it must not read as a pass."""
    result = _readiness_verdict("http://x/api/admin/readiness", json.dumps(body).encode())
    assert result["status"] == "unknown"


@pytest.mark.parametrize("state", ["healthy", "unhealthy"])
def test_readiness_verdict_stalled_scheduler_beside_a_healthy_store_is_warn(state: str) -> None:
    """A store that answers reads says nothing about whether the scheduler fires.

    A current daemon folds the scheduler into its status as "unhealthy"; an older one
    reported "healthy" beside the same scheduler field.
    """
    body = json.dumps(
        {
            "status": state,
            "detail": "store answered",
            "scheduler": {
                "ready": False,
                "status": "stalled",
                "detail": "no scheduler tick has completed for 900s",
            },
        }
    ).encode()
    result = _readiness_verdict("http://x/api/admin/readiness", body)
    assert result["status"] == "warn"
    assert "stalled" in result["detail"]
    assert "900s" in result["detail"]


@pytest.mark.parametrize(
    "scheduler",
    [
        {"ready": True, "status": "healthy", "detail": "last scheduler tick completed 3s ago"},
        {"ready": True, "status": "offline", "detail": "scheduler was not started in this process"},
    ],
)
def test_readiness_verdict_advancing_or_unstarted_scheduler_is_ok(scheduler: dict) -> None:
    body = json.dumps(
        {"status": "healthy", "detail": "store answered", "scheduler": scheduler}
    ).encode()
    result = _readiness_verdict("http://x/api/admin/readiness", body)
    assert result["status"] == "ok"


# _check_lionagi_home


def test_check_lionagi_home_ok_when_writable(tmp_path: Path) -> None:
    home = tmp_path / "dot-lionagi"
    result = _check_lionagi_home(home=home)
    assert result["status"] == "ok"
    assert (home / "runs").is_dir()


def test_check_default_lionagi_home_does_not_create_missing_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lionagi._paths

    home = tmp_path / "missing-home"
    monkeypatch.setattr(lionagi._paths, "LIONAGI_HOME", home)
    result = _check_lionagi_home()
    assert result["status"] == "warn"
    assert "did not create it" in result["detail"]
    assert not home.exists()


def test_check_lionagi_home_fail_when_not_writable(tmp_path: Path) -> None:
    home = tmp_path / "readonly-home"
    home.mkdir()
    home.chmod(0o500)
    try:
        result = _check_lionagi_home(home=home)
        assert result["status"] == "fail"
    finally:
        home.chmod(0o700)


# collect_checks / run_doctor


def test_collect_checks_shape() -> None:
    checks = collect_checks()
    assert "lionagi_version" in checks
    assert "python" in checks
    assert "studio_daemon" in checks
    assert "lionagi_home" in checks
    assert any(k.startswith("import:") for k in checks)
    assert any(k.startswith("dep:") for k in checks)
    assert "code_identity" in checks
    for result in checks.values():
        assert set(result) == {"status", "detail"}
        # `unknown` is a status in its own right: a check that could not be run
        # has not passed, and collapsing it into `warn` would say it had.
        assert result["status"] in ("ok", "warn", "fail", "unknown")


def test_run_doctor_json_output(capsys: pytest.CaptureFixture) -> None:
    rc = run_doctor(SimpleNamespace(json=True))
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    assert "lionagi_version" in payload
    assert rc in (0, 1)


def test_run_doctor_text_output(capsys: pytest.CaptureFixture) -> None:
    rc = run_doctor(SimpleNamespace(json=False))
    captured = capsys.readouterr()
    assert "lionagi_version:" in captured.out
    assert rc in (0, 1)


@pytest.mark.parametrize(
    ("error", "status", "detail"),
    [
        (
            ModuleNotFoundError("No module named 'fastmcp'", name="fastmcp"),
            "warn",
            'pip install "lionagi[mcp]"',
        ),
        (
            ModuleNotFoundError("No module named 'mcp'", name="mcp"),
            "fail",
            "ModuleNotFoundError: No module named 'mcp'",
        ),
        (
            ImportError("cannot import FastMCP"),
            "fail",
            "ImportError: cannot import FastMCP",
        ),
    ],
    ids=["missing-extra", "missing-transitive-dependency", "broken-import"],
)
def test_run_doctor_reports_mcp_extra(
    error: ImportError,
    status: str,
    detail: str,
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    real_import_module = importlib.import_module

    def import_module(name, *args, **kwargs):
        if name == "fastmcp":
            raise error
        return real_import_module(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", import_module)
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", tmp_path / "lionagi")
    monkeypatch.setattr(
        "lionhub.serve.cli.doctor._check_studio_daemon",
        lambda: {"status": "warn", "detail": "offline"},
    )

    run_doctor(SimpleNamespace(json=True))

    check = json.loads(capsys.readouterr().out)["extra:mcp"]
    assert check["status"] == status
    assert detail in check["detail"]


def test_run_doctor_exits_nonzero_on_hard_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "lionhub.serve.cli.doctor.collect_checks",
        lambda: {"fake": {"status": "fail", "detail": "boom"}},
    )
    rc = run_doctor(SimpleNamespace(json=False))
    assert rc == 1


def test_run_doctor_exits_zero_when_only_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "lionhub.serve.cli.doctor.collect_checks",
        lambda: {"fake": {"status": "warn", "detail": "meh"}},
    )
    rc = run_doctor(SimpleNamespace(json=False))
    assert rc == 0
