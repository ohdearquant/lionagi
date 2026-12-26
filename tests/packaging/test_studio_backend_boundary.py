# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Local schedule validation and export with the Studio application's imports refused.

ADR-0138 names this test as the proof that they need no backend. Every command runs
as its own process through the command line, with a ``sitecustomize`` on its path that
refuses the application's modules and records, as the process exits, what it refused
and loaded. The commands are ``schedule validate`` and ``schedule export``, human and
machine, over valid and invalid cron, interval, command, flow and playbook
declarations, then over populated declaration-managed and legacy rows, including an
export that is partial because one legacy row cannot convert. Validation must leave
no file behind, a database included, and export must leave the rows as they were.
The Studio URL points at a closed port, so a command that needed the daemon fails.

It has two arms.

- Source arm, the default: the checkout's own packages, run as
  ``python -m lionhub.serve.cli``.
- Installed arm: when ``LIONAGI_STUDIO_WHEEL`` names a built wheel and
  ``LIONAGI_STUDIO_WHEEL_PYTHON`` the interpreter of a new environment that wheel was
  installed into with the ``studio`` extra, the commands run through that
  environment's ``li`` console script, from a directory outside the checkout, with no
  checkout path on ``sys.path``. ``lionagi`` and ``lionhub`` must load from that
  environment, and every package file on disk must hash to the digest the wheel's
  RECORD gives it. CI's ``core-install`` job runs it.

Four more tests run in the same two arms (ADR-0136 Amendment 5 G4).

- The daemon with no attachment, with the application blocked, answers ``/health`` and
  gives the normal missing-route 404 for every GET path the attached application adds. No
  command starts the daemon without the application, so this test builds it with the
  daemon's factory in a subprocess.
- With the application selected, every old ``lionagi.studio`` path in the frozen
  inventory (``tests/test_studio_frozen_inventory.py``) is the same module as its
  destination, and the three kept parents load from their own files.
- With the application selected, each launch surface serves it on a free loopback port:
  ``li studio --no-frontend``, ``li studio --no-open`` (the daemon behind the hosted page,
  with no browser opened) and ``python -m lionagi_studio``. Each answers ``/health``,
  answers every GET path the application adds when the request carries the admission
  token, refuses one that does not, and stops on an interrupt. ``li studio --dev`` needs
  the frontend's toolchain and ``li studio --docker`` a container image, so neither runs
  here.
- For each manifest failure (missing, malformed, another attachment protocol, versions
  that exclude this lionagi), ``li studio --no-frontend`` refuses a copy of the application
  whose manifest fails that way before it serves, with the refusal's words. The copy is in
  a temporary directory placed first on that one process's path; nothing is written into
  the environment under test.

The 1.x wheel bundles the application, so both arms refuse its imports with a
meta-path blocker rather than rely on its absence. The 2.0 arm, with the application
physically absent, remains a release check.
"""

from __future__ import annotations

import contextlib
import csv
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Iterator
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WHEEL_ENV = "LIONAGI_STUDIO_WHEEL"
WHEEL_PYTHON_ENV = "LIONAGI_STUDIO_WHEEL_PYTHON"
# The top-level packages the wheel ships (pyproject.toml, tool.hatch.build.targets.wheel).
WHEEL_PACKAGES = ("lionagi", "lionhub", "lionagi_studio")
# Nothing listens on the discard port, so a command that called the daemon would fail.
CLOSED_STUDIO_URL = "http://127.0.0.1:9"
REPORTS_ENV = "LIONAGI_BOUNDARY_REPORTS"
SELECTED_ENV = "LIONAGI_BOUNDARY_SELECTED"
# The daemon's admission token in the processes that serve requests.
TOKEN = "boundary-token"

GUARD = """
import atexit, importlib.abc, json, os, sys

_BLOCKED = (
    "apps.studio",
    "lionagi_studio",
    "lionagi.studio.app",
    "lionagi.studio.routes",
    "lionhub.orchestration.scheduler.routes",
)
_refused = []


def _matches(name, prefixes):
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


class _RefuseApplication(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if _matches(fullname, _BLOCKED):
            _refused.append(fullname)
            raise ImportError("blocked application import: " + fullname)
        return None


# A process run with the application selected keeps the report and drops the refusal.
if os.environ.get("LIONAGI_BOUNDARY_SELECTED") != "1":
    sys.meta_path.insert(0, _RefuseApplication())


def _report():
    origins = {}
    for name in ("lionagi", "lionhub", "lionagi_studio"):
        module = sys.modules.get(name)
        if module is not None:
            origins[name] = getattr(module, "__file__", None)
    record = {
        "refused": _refused,
        "loaded": sorted(n for n in sys.modules if _matches(n, _BLOCKED + ("fastapi",))),
        "origins": origins,
        "path": sys.path,
        "prefix": sys.prefix,
    }
    target = os.path.join(os.environ["LIONAGI_BOUNDARY_REPORTS"], str(os.getpid()) + ".json")
    with open(target, "w") as stream:
        json.dump(record, stream)


atexit.register(_report)
"""

CONTROL = """
try:
    import apps.studio
except ModuleNotFoundError as exc:
    print("APPS missing:" + str(exc.name))
except ImportError:
    print("APPS refused")
else:
    print("APPS imported")
try:
    import lionagi_studio
except ImportError:
    print("STUDIO refused")
else:
    print("STUDIO imported")
"""

ROWS = """
import asyncio, json, sys
from pathlib import Path

from lionhub.state.db import StateDB


async def main(mode):
    async with StateDB() as db:
        if mode == "seed":
            from lionhub.orchestration.schedule.declaration import (
                apply_schedule_set,
                parse_schedule_set,
            )

            manifest = Path(sys.argv[2])
            doc = parse_schedule_set(manifest.read_text(), source=str(manifest))
            result = await apply_schedule_set(db, doc, manifest.parent)
            plan = [(e.qualified_name, e.action, e.detail) for e in result.plan]
            assert all(action == "CREATE" for _, action, _ in plan), plan
            for row in json.loads(sys.argv[3]):
                await db.create_schedule(row)
        rows = await db.list_schedules(limit=1_000_000)
        print(json.dumps(sorted(rows, key=lambda r: r["id"]), sort_keys=True, default=str))


asyncio.run(main(sys.argv[1]))
"""

DISK = """
import base64, hashlib, json
from importlib import metadata
from pathlib import Path

packages = ("lionagi", "lionhub", "lionagi_studio")
dist = metadata.distribution("lionagi")
on_disk = {}
for entry in dist.files or ():
    if entry.hash is not None and str(entry).split("/", 1)[0] in packages:
        data = Path(entry.locate()).read_bytes()
        digest = hashlib.sha256(data).digest()
        on_disk[str(entry)] = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
site = Path(dist.locate_file("")).resolve()
unlisted = sorted(
    path.relative_to(site).as_posix()
    for top in packages
    for path in (site / top).rglob("*.py")
    if path.relative_to(site).as_posix() not in on_disk
)
print(json.dumps({"on_disk": on_disk, "unlisted": unlisted, "site": str(site)}))
"""

HEADER = """\
apiVersion: lionagi.io/v1alpha1
kind: ScheduleSet
metadata:
  name: {name}
  project: boundary
schedules:
"""
CRON = '      cron:\n        expression: "0 2 * * *"\n        timezone: America/New_York\n'
EVERY = "      every: 1h\n"
AGENT = "      kind: agent\n      profile: reviewer\n      prompt: review the latest changes\n"
# Each kind once valid and once refused at resolution, with the refusal's words.
DECLARATIONS = {
    "cron": {
        "valid": (CRON, AGENT),
        "invalid": (CRON.replace('"0 2', '"61 2'), AGENT),
        "trigger": "cron",
        "target": "agent",
        "refusal": "trigger.cron.expression is invalid",
    },
    "interval": {
        "valid": (EVERY, AGENT),
        "invalid": ("      every: soon\n", AGENT),
        "trigger": "every",
        "target": "agent",
        "refusal": "trigger.every must be a strict positive duration",
    },
    "command": {
        "valid": (EVERY, '      kind: command\n      executable: "true"\n'),
        "invalid": (EVERY, "      kind: command\n      executable: bin/true\n"),
        "trigger": "every",
        "target": "command",
        "refusal": "must not contain path separators",
    },
    "flow": {
        "valid": (EVERY, "      kind: flow\n      file: flows/nightly.yaml\n"),
        "invalid": (EVERY, "      kind: flow\n      file: flows/oversized.yaml\n"),
        "trigger": "every",
        "target": "flow",
        "refusal": "failed validation",
    },
    "playbook": {
        "valid": (EVERY, "      kind: playbook\n      name: health-audit\n"),
        "invalid": (EVERY, '      kind: playbook\n      name: "two words"\n'),
        "trigger": "every",
        "target": "playbook",
        "refusal": "contains characters not allowed",
    },
}
KINDS = sorted(DECLARATIONS)


def _member(name: str, trigger: str, target: str) -> str:
    return f"  {name}:\n    trigger:\n{trigger}    target:\n{target}    execution:\n      cwd: .\n"


def _legacy_rows(cwd: Path) -> list[dict]:
    """Two rows made before schedule sets existed: one converts, one cannot."""
    row = {
        "trigger_type": "cron",
        "effective_timezone": "America/New_York",
        "action_kind": "agent",
        "action_agent": "reviewer",
        "action_prompt": "check things",
        "action_cwd": str(cwd),
        "enabled": 1,
    }
    return [
        {**row, "id": "legacy-ready", "name": "legacy/nightly", "cron_expr": "0 2 * * *"},
        {
            **row,
            "id": "legacy-blocked",
            "name": "legacy/chained",
            "cron_expr": "0 3 * * *",
            # A chained follow-up has no declaration form, so this row blocks the export.
            "on_success": {"prompt": "notify done"},
        },
    ]


def _installed_arm() -> tuple[Path, Path] | None:
    """The wheel and interpreter of the installed arm, or None for the source arm."""
    wheel = os.environ.get(WHEEL_ENV)
    python = os.environ.get(WHEEL_PYTHON_ENV)
    if not wheel and not python:
        return None
    assert wheel and python, f"the installed arm needs both {WHEEL_ENV} and {WHEEL_PYTHON_ENV}"
    return Path(wheel), Path(python)


def _wheel_record(wheel: Path) -> dict[str, str]:
    """Each package file the wheel's RECORD lists, with its digest."""
    with zipfile.ZipFile(wheel) as archive:
        schema = "lionhub/state/schema.sql"
        assert archive.read(schema) == (ROOT / "lionhub/src" / schema).read_bytes()
        prefix = "lionagi_studio/builtin_playbooks/"
        templates = {
            name.removeprefix(prefix): archive.read(name)
            for name in archive.namelist()
            if name.startswith(prefix) and name.endswith(".playbook.yaml")
        }
        examples = (ROOT / "examples" / "playbooks").glob("*.playbook.yaml")
        assert templates == {path.name: path.read_bytes() for path in examples}
        (record,) = [name for name in archive.namelist() if name.endswith(".dist-info/RECORD")]
        lines = archive.read(record).decode().splitlines()
    digests = {}
    for row in csv.reader(lines):
        path, digest = row[0], row[1]
        if digest and path.split("/", 1)[0] in WHEEL_PACKAGES:
            digests[path] = digest.split("=", 1)[1]
    return digests


def _files(*roots: Path) -> list[str]:
    return sorted(str(path) for root in roots for path in root.rglob("*") if path.is_file())


def _report_lines(text: str) -> tuple[list[list[str]], str]:
    """The (status, qualified name) of each export report line, and its summary line."""
    lines = text.splitlines()
    return [line.split()[:2] for line in lines[:-1]], lines[-1]


class _Runner:
    """Runs one process of the arm under test and reads back what its guard recorded."""

    def __init__(self, *, mode: str, interpreter: str, base: Path, work: Path):
        self.mode = mode
        self.interpreter = interpreter
        self.base = base
        self.work = work
        self.home = base / "home"
        self.state = base / "state"
        self.reports = base / "reports"
        self.logs = base / "logs"
        guard_dir = base / "guard"
        for directory in (self.home, self.state, self.reports, self.logs, guard_dir):
            directory.mkdir()
        (guard_dir / "sitecustomize.py").write_text(GUARD)
        if mode == "source":
            self.cli = [interpreter, "-m", "lionhub.serve.cli"]
            # The application's source root is on the path, as the wheel installs it: the
            # guard refuses it unless the process runs with the application selected.
            path = [guard_dir, ROOT, ROOT / "lionhub" / "src", ROOT / "apps/studio/backend/src"]
        else:
            console_script = Path(interpreter).parent / "li"
            assert console_script.is_file() and os.access(console_script, os.X_OK), console_script
            self.cli = [str(console_script)]
            path = [guard_dir]
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("LIONAGI_") and key != "PYTHONPATH"
        }
        self.env.update(
            HOME=str(self.home),
            LIONAGI_HOME=str(self.state),
            LIONAGI_SCHEDULER_COMMAND_ALLOWLIST="true",
            LIONAGI_STUDIO_URL=CLOSED_STUDIO_URL,
            PYTHONPATH=os.pathsep.join(str(entry) for entry in path),
        )
        self.count = 0

    def _process_env(
        self,
        reports: Path,
        *,
        selected: bool,
        extra_path: Path | None,
        extra_env: dict[str, str] | None,
    ) -> dict[str, str]:
        env = {**self.env, **(extra_env or {}), REPORTS_ENV: str(reports)}
        if selected:
            env[SELECTED_ENV] = "1"
        if extra_path is not None:
            # Only this process sees the extra entry, ahead of everything else.
            env["PYTHONPATH"] = os.pathsep.join((str(extra_path), env["PYTHONPATH"]))
        return env

    def _next_reports(self) -> Path:
        self.count += 1
        reports = self.reports / str(self.count)
        reports.mkdir()
        return reports

    def report_of(self, argv: list[str], reports: Path, stderr: str) -> dict:
        """What the guard of one finished process recorded."""
        written = list(reports.iterdir())
        # One record per process proves the guard was loaded into it.
        assert len(written) == 1, (argv, written, stderr)
        report = json.loads(written[0].read_text())
        if self.mode == "installed":
            root = ROOT.resolve()
            for entry in report["path"]:
                where = Path(entry or self.work).resolve()
                assert where != root and root not in where.parents, (argv, entry)
        return report

    def run(
        self,
        argv: list[str],
        *,
        selected: bool = False,
        extra_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str, dict]:
        reports = self._next_reports()
        result = subprocess.run(
            argv,
            cwd=self.work,
            env=self._process_env(
                reports, selected=selected, extra_path=extra_path, extra_env=extra_env
            ),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        report = self.report_of(argv, reports, result.stderr)
        return result.returncode, result.stdout, result.stderr, report

    def start(
        self, argv: list[str], *, selected: bool = False, extra_env: dict[str, str] | None = None
    ) -> tuple[subprocess.Popen[bytes], Path, Path]:
        """Start a process that keeps running, its output going to a log file.

        Returns the process, its reports directory (``report_of`` reads it once the process
        stops) and its log.
        """
        reports = self._next_reports()
        log = self.logs / f"{self.count}.log"
        with log.open("wb") as stream:
            process = subprocess.Popen(
                argv,
                cwd=self.work,
                env=self._process_env(
                    reports, selected=selected, extra_path=None, extra_env=extra_env
                ),
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        return process, reports, log

    def li(self, *args: str) -> tuple[int, str, str]:
        code, out, err, report = self.run([*self.cli, *args])
        assert report["refused"] == [], (args, report["refused"])
        assert report["loaded"] == [], (args, report["loaded"])
        assert set(report["origins"]) == {"lionagi", "lionhub"}, (args, report["origins"])
        if self.mode == "installed":
            prefix = Path(report["prefix"]).resolve()
            for name, origin in report["origins"].items():
                where = Path(origin).resolve()
                assert prefix in where.parents, (name, where, prefix)
                assert ROOT.resolve() not in where.parents, (name, where)
        return code, out, err

    def python(self, script: str, *args: str, selected: bool = False) -> tuple[int, str, str, dict]:
        return self.run([self.interpreter, "-c", script, *args], selected=selected)


def test_fresh_wheel_schedule_validate_and_export_without_backend() -> None:
    installed = _installed_arm()
    if installed is None:
        mode = "source"
        interpreter = sys.executable
        scratch = ROOT / ".leg-scratch"
        scratch.mkdir(exist_ok=True)
        base = Path(tempfile.mkdtemp(prefix="studio-backend-boundary-", dir=scratch))
    else:
        mode = "installed"
        wheel, wheel_python = installed
        assert wheel.is_file(), wheel
        interpreter = str(wheel_python)
        base = Path(tempfile.mkdtemp(prefix="studio-backend-boundary-"))
        # Run outside the checkout, so nothing under it is importable from the cwd.
        assert ROOT.resolve() not in base.resolve().parents, base
    try:
        work = base / "work"
        (work / "flows").mkdir(parents=True)
        (work / "flows" / "nightly.yaml").write_text("workers: 2\n")
        (work / "flows" / "oversized.yaml").write_text("workers: 999\n")
        runner = _Runner(mode=mode, interpreter=interpreter, base=base, work=work)
        agents = runner.home / ".lionagi" / "agents"
        agents.mkdir(parents=True)
        (agents / "reviewer.md").write_text(
            "---\nmodel: anthropic/claude-sonnet-5\n---\nReview the latest changes.\n"
        )
        for kind, case in DECLARATIONS.items():
            for verdict in ("valid", "invalid"):
                (work / f"{verdict}-{kind}.yaml").write_text(
                    HEADER.format(name=f"{verdict}-{kind}") + _member(kind, *case[verdict])
                )
        managed = work / "managed.yaml"
        managed.write_text(
            HEADER.format(name="managed")
            + "".join(_member(kind, *DECLARATIONS[kind]["valid"]) for kind in KINDS)
        )

        # The guard refuses the application: the controls that the checks below rely on.
        code, out, err, report = runner.python(CONTROL)
        assert code == 0, err
        if mode == "source":
            assert out.splitlines() == ["APPS refused", "STUDIO refused"], out
            assert report["refused"] == ["apps.studio", "lionagi_studio"], report
        else:
            # The wheel ships no top-level `apps`: the import fails on `apps` itself.
            assert out.splitlines() == ["APPS missing:apps", "STUDIO refused"], out
            assert report["refused"] == ["lionagi_studio"], report

        # Validation: every kind, valid and invalid, human and machine, and no file left.
        untouched = _files(runner.home, runner.state, work)
        for kind, case in DECLARATIONS.items():
            valid = str(work / f"valid-{kind}.yaml")
            code, out, err = runner.li("schedule", "validate", valid)
            assert (code, out) == (0, f"VALID  boundary/valid-{kind}  1 schedule(s)\n"), (
                kind,
                code,
                out,
                err,
            )
            code, out, err = runner.li("--machine", "schedule", "validate", valid)
            data = json.loads(out)["data"]
            assert code == 0 and data["valid"] is True, (kind, code, out, err)
            assert data["owner_key"] == f"boundary/valid-{kind}"
            assert list(data["schedules"]) == [kind], data
            resolved = data["schedules"][kind]
            assert resolved["trigger"]["kind"] == case["trigger"], resolved
            assert resolved["target"]["kind"] == case["target"], resolved

            invalid = str(work / f"invalid-{kind}.yaml")
            code, out, err = runner.li("schedule", "validate", invalid)
            assert (code, out) == (1, ""), (kind, code, out, err)
            assert f"INVALID  boundary/{kind}  " in err and case["refusal"] in err, (kind, err)
            code, out, err = runner.li("--machine", "schedule", "validate", invalid)
            data = json.loads(out)["data"]
            assert code == 0 and data["valid"] is False, (kind, code, out, err)
            assert [error["name"] for error in data["errors"]] == [f"boundary/{kind}"], data
            assert case["refusal"] in data["errors"][0]["message"], data
            assert data["schedules"] == {}, data
        assert _files(runner.home, runner.state, work) == untouched
        assert not any(runner.state.iterdir()), list(runner.state.iterdir())

        # Populated rows: one declaration-managed set and two legacy rows, one unconvertible.
        code, out, err, report = runner.python(
            ROWS, "seed", str(managed), json.dumps(_legacy_rows(work))
        )
        assert code == 0, err
        assert report["refused"] == [] and report["loaded"] == [], report
        seeded = json.loads(out)
        assert (
            sorted((row["managed_by"] or "") for row in seeded) == [""] * 2 + ["declaration"] * 5
        ), [(row["name"], row["managed_by"]) for row in seeded]

        managed_report = base / "managed-report.txt"
        code, managed_yaml, err = runner.li("schedule", "export", "--report", str(managed_report))
        assert code == 0, (code, err)
        document = yaml.safe_load(managed_yaml)
        assert document["metadata"]["project"] == "boundary", document
        assert sorted(document["schedules"]) == KINDS, document
        assert _report_lines(managed_report.read_text()) == (
            [["READY", f"boundary/{kind}"] for kind in KINDS],
            "5 ready, 0 blocked",
        )
        code, out, err = runner.li("--machine", "schedule", "export")
        data = json.loads(out)["data"]
        assert code == 0, (code, err)
        assert data["documents"] == [{"project": "boundary", "yaml": managed_yaml}], data
        assert (data["ready_count"], data["blocked_count"]) == (5, 0), data
        assert [(line["qualified_name"], line["status"]) for line in data["report"]] == [
            (f"boundary/{kind}", "READY") for kind in KINDS
        ], data

        legacy_report = base / "legacy-report.txt"
        code, legacy_yaml, err = runner.li(
            "schedule", "export", "--legacy", "--report", str(legacy_report)
        )
        # A partial export still writes its document and report, and says so by exit code.
        assert code == 2, (code, err)
        document = yaml.safe_load(legacy_yaml)
        assert document["metadata"]["project"] == "legacy", document
        assert list(document["schedules"]) == ["nightly"], document
        assert _report_lines(legacy_report.read_text()) == (
            [["BLOCKED", "legacy/chained"], ["READY", "legacy/nightly"]],
            "1 ready, 1 blocked",
        )
        code, out, err = runner.li("--machine", "schedule", "export", "--legacy")
        data = json.loads(out)["data"]
        assert code == 0, (code, err)
        assert data["documents"] == [{"project": "legacy", "yaml": legacy_yaml}], data
        assert (data["ready_count"], data["blocked_count"]) == (1, 1), data
        assert [(line["qualified_name"], line["status"]) for line in data["report"]] == [
            ("legacy/chained", "BLOCKED"),
            ("legacy/nightly", "READY"),
        ], data

        # Export reads the rows and leaves every column of every row as it was.
        code, out, err, report = runner.python(ROWS, "read")
        assert code == 0, err
        assert json.loads(out) == seeded

        if installed is not None:
            # Every package file on disk is the one in the wheel this run was handed, not
            # an earlier build or a release of the same version.
            code, out, err, report = runner.python(DISK)
            assert code == 0, err
            disk = json.loads(out)
            assert Path(report["prefix"]).resolve() in Path(disk["site"]).parents, disk["site"]
            assert disk["on_disk"], "the installed distribution lists no package files"
            assert disk["on_disk"] == _wheel_record(installed[0])
            assert disk["unlisted"] == [], disk["unlisted"]
    finally:
        shutil.rmtree(base, ignore_errors=True)


# The GET paths with no path parameter, of the daemon with the application attached and alone.
APP_ROUTES = """
import json
from lionagi_studio.app import create_app
from lionhub.serve.daemon.app import create_daemon_app


def paths(app):
    return sorted(
        route.path
        for route in app.routes
        if "GET" in (getattr(route, "methods", None) or ()) and "{" not in route.path
    )


print(json.dumps({"attached": paths(create_app()), "alone": paths(create_daemon_app())}))
"""

# The daemon with no attachment, run through its lifespan, asked for each probed path.
DAEMON = """
import json, os, sys
from fastapi.testclient import TestClient
from lionhub.serve.daemon.app import create_daemon_app

probes = json.loads(sys.argv[1])
os.environ["LIONAGI_STUDIO_AUTH_TOKEN"] = sys.argv[2]
bearer = {"Authorization": "Bearer " + sys.argv[2]}
app = create_daemon_app()
served = sorted(
    route.path for route in app.routes if "GET" in (getattr(route, "methods", None) or ())
)
# The daemon answers only a loopback Host, the address it listens on.
with TestClient(app, base_url="http://127.0.0.1:8765") as client:
    health = client.get("/health").status_code
    answers = {path: client.get(path, headers=bearer).status_code for path in probes}
print(json.dumps({"health": health, "served": served, "answers": answers}))
"""

# Each old Studio path against its destination, and the file each kept parent loads from.
OLD_PATHS = """
import importlib, json, sys, warnings

inventory, kept = json.loads(sys.argv[1]), json.loads(sys.argv[2])
warnings.simplefilter("ignore", DeprecationWarning)
same = sorted(
    old
    for old, new in inventory.items()
    if importlib.import_module(old) is importlib.import_module(new)
)
parents = {old: importlib.import_module(old).__file__ for old in kept}
print(json.dumps({"same": same, "parents": parents}))
"""


@contextlib.contextmanager
def _arm() -> Iterator[tuple[_Runner, str]]:
    """The runner and mode of the arm under test; its directories are removed afterwards."""
    installed = _installed_arm()
    if installed is None:
        mode, interpreter = "source", sys.executable
        scratch = ROOT / ".leg-scratch"
        scratch.mkdir(exist_ok=True)
        base = Path(tempfile.mkdtemp(prefix="studio-backend-boundary-", dir=scratch))
    else:
        mode, interpreter = "installed", str(installed[1])
        assert installed[0].is_file(), installed[0]
        base = Path(tempfile.mkdtemp(prefix="studio-backend-boundary-"))
        assert ROOT.resolve() not in base.resolve().parents, base
    try:
        work = base / "work"
        work.mkdir()
        yield _Runner(mode=mode, interpreter=interpreter, base=base, work=work), mode
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _assert_installed_origins(
    mode: str, report: dict, names: tuple[str, ...] = ("lionagi", "lionhub")
) -> None:
    if mode == "installed":
        prefix = Path(report["prefix"]).resolve()
        for name in names:
            where = Path(report["origins"][name]).resolve()
            assert prefix in where.parents, (name, where, prefix)
            assert ROOT.resolve() not in where.parents, (name, where)


def test_fresh_wheel_daemon_serves_alone_with_the_application_blocked() -> None:
    with _arm() as (runner, mode):
        code, out, err, report = runner.python(APP_ROUTES, selected=True)
        assert code == 0, err
        probes = json.loads(out)["attached"]

        code, out, err, report = runner.python(DAEMON, json.dumps(probes), TOKEN)
        assert code == 0, err
        # The daemon never asked for an application module, and loaded none.
        assert report["refused"] == [], report["refused"]
        loaded = [name for name in report["loaded"] if name.split(".")[0] != "fastapi"]
        assert loaded == [], loaded
        _assert_installed_origins(mode, report)
        result = json.loads(out)
        assert result["health"] == 200, result
        application_only = sorted(set(probes) - set(result["served"]))
        # The control: the application adds GET routes, so the answers below test something.
        assert len(application_only) >= 5, (probes, result["served"])
        answers = {path: result["answers"][path] for path in application_only}
        assert answers == dict.fromkeys(application_only, 404), answers


def test_fresh_wheel_old_studio_paths_resolve_with_the_application_selected() -> None:
    from tests.test_studio_frozen_inventory import FROZEN_STUDIO_PATHS, KEPT_PARENTS

    with _arm() as (runner, mode):
        code, out, err, report = runner.python(
            OLD_PATHS, json.dumps(FROZEN_STUDIO_PATHS), json.dumps(KEPT_PARENTS), selected=True
        )
        assert code == 0, err
        assert report["refused"] == [], report["refused"]
        assert "lionagi_studio" in report["loaded"], report["loaded"]
        _assert_installed_origins(mode, report, WHEEL_PACKAGES)
        result = json.loads(out)
        assert result["same"] == sorted(FROZEN_STUDIO_PATHS)
        # The kept parents load from their own files in the same lionagi the process imported.
        lionagi = Path(report["origins"]["lionagi"]).resolve().parent
        for old, origin in result["parents"].items():
            expected = lionagi.joinpath(*old.split(".")[1:], "__init__.py")
            assert Path(origin).resolve() == expected, (old, origin)


def _status(url: str, token: str | None = None) -> int:
    """The status a GET of ``url`` answers with, sent past any proxy the environment names."""
    headers = {"Authorization": "Bearer " + token} if token else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_for_health(process: subprocess.Popen[bytes], url: str, log: Path) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"exited {process.returncode} before serving: {log.read_text()}")
        # Until the listener is up, the connection is refused.
        with contextlib.suppress(OSError):
            if _status(url) == 200:
                return
        time.sleep(0.2)
    raise AssertionError(f"no answer at {url} within 90 s: {log.read_text()}")


def test_fresh_wheel_launch_surfaces_serve_the_application_selected() -> None:
    with _arm() as (runner, mode):
        code, out, err, report = runner.python(APP_ROUTES, selected=True)
        assert code == 0, err
        routes = json.loads(out)
        application_only = sorted(set(routes["attached"]) - set(routes["alone"]))
        # The control: the application adds GET routes, so the answers below test something.
        assert len(application_only) >= 5, routes

        surfaces = {
            "li studio --no-frontend": ([*runner.cli, "studio", "--no-frontend"], "--port"),
            "li studio --no-open": ([*runner.cli, "studio", "--no-open"], "--port"),
            "python -m lionagi_studio": ([runner.interpreter, "-m", "lionagi_studio"], None),
        }
        for surface, (argv, port_flag) in surfaces.items():
            port = _free_port()
            extra_env = {"LIONAGI_STUDIO_AUTH_TOKEN": TOKEN}
            if port_flag is None:
                extra_env["LIONAGI_STUDIO_PORT"] = str(port)
            else:
                argv = [*argv, port_flag, str(port)]
            process, reports, log = runner.start(argv, selected=True, extra_env=extra_env)
            try:
                base_url = f"http://127.0.0.1:{port}"
                _wait_for_health(process, base_url + "/health", log)
                answers = {path: _status(base_url + path, TOKEN) for path in application_only}
                unauthenticated = _status(base_url + application_only[0])
            finally:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise AssertionError(f"{surface} did not stop on an interrupt") from None
            report = runner.report_of(argv, reports, log.read_text())
            assert report["refused"] == [], (surface, report["refused"])
            assert "lionagi_studio" in report["loaded"], (surface, report["loaded"])
            _assert_installed_origins(mode, report, WHEEL_PACKAGES)
            missing = sorted(path for path, status in answers.items() if status == 404)
            assert missing == [], (surface, answers)
            assert unauthenticated == 401, (surface, unauthenticated)


STUDIO_PACKAGE = """
import json, os
import lionagi_studio
from lionagi.version import __version__

print(json.dumps({"package": os.path.dirname(lionagi_studio.__file__), "lionagi": __version__}))
"""


def test_fresh_wheel_refuses_each_manifest_failure_before_serving() -> None:
    with _arm() as (runner, mode):
        code, out, err, report = runner.python(STUDIO_PACKAGE, selected=True)
        assert code == 0, err
        found = json.loads(out)
        package, version = Path(found["package"]), found["lionagi"]
        shipped = json.loads((package / "compatibility.json").read_text())
        assert shipped["attachment_protocol"] == 1, shipped
        failures = {
            "missing": (None, "has no compatibility manifest"),
            "malformed": ("{", "is malformed: it is not readable JSON"),
            "protocol": (
                json.dumps({**shipped, "attachment_protocol": 2}),
                "implements attachment protocol 2, and this daemon implements protocol 1",
            ),
            "versions": (
                json.dumps({**shipped, "requires": {"lionagi": "<0.0.1"}}),
                f"supports lionagi <0.0.1, and lionagi {version} is installed",
            ),
        }
        for case, (manifest, refusal) in failures.items():
            overlay = runner.base / f"overlay-{case}"
            copy = overlay / "lionagi_studio"
            shutil.copytree(package, copy, ignore=shutil.ignore_patterns("__pycache__"))
            if manifest is None:
                (copy / "compatibility.json").unlink()
            else:
                (copy / "compatibility.json").write_text(manifest)
            # Port 9 needs privileges, so a start that got past the check fails rather than serves.
            argv = [*runner.cli, "studio", "--no-frontend", "--port", "9"]
            code, out, err, report = runner.run(argv, selected=True, extra_path=overlay)
            assert code != 0, (case, out, err)
            assert refusal in err, (case, err)
            assert "Uvicorn running on" not in out + err, (case, err)
            assert report["refused"] == [], (case, report["refused"])
            # The process read the copy, and the rest from the environment under test.
            origin = Path(report["origins"]["lionagi_studio"]).resolve()
            assert origin == (copy / "__init__.py").resolve(), (case, origin)
            _assert_installed_origins(mode, report)
        # The shipped package is as it was.
        assert json.loads((package / "compatibility.json").read_text()) == shipped
