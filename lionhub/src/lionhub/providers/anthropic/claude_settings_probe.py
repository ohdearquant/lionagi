# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Whether a project's settings files can redirect a Claude Code child's requests, for one binary.

Under the ``child_env`` allow-list a launch that loads the project's settings starts only when a
record of this probe passed for its ``claude`` binary (ADR-0041 Amendment 20). The protection it
measures is the one a launch uses: the environment and the ``--settings`` file come from
:class:`lionhub.providers.anthropic._child_env.ClaudeLaunch`.

Each case is two runs of the binary against loopback listeners, one with the protection and one, the
control, without it. A project (``.claude/settings.json``) or project-local
(``.claude/settings.local.json``) file names a listener that nothing else names:

- ``address``: as ``ANTHROPIC_BASE_URL``. The file may also set the switch that makes Claude Code
  ignore the name to an empty value or to ``0``.
- ``http_proxy`` and ``https_proxy``: as the proxy for that scheme, with a CA bundle. The operator's
  address has that scheme, and the operator has a proxy of their own, or none. The HTTPS cases use a
  certificate made for the probe with the ``openssl`` program.

The file is there before the launch, or is written while the binary waits for its first answer. A
case passes when the control reached the listener, the protected run did not, and the protected run
finished its steps through the operator's own address or proxy. Without the control's request the
case proves nothing, so it fails. In every protected run an ordinary variable in the same file must
still reach the command the binary runs.

The binary runs as a launch does, without ``--bare``, in a ``HOME``, a configuration directory and a
project of its own, with a placeholder key and nonessential traffic turned off.

The record is written to ``LIONAGI_HOME/claude-settings-probes``, keyed by the binary's resolved
path, version and bytes. Run ``python -m lionhub.providers.anthropic.claude_settings_probe`` again
after each Claude Code update.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache, partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from lionagi._errors import ConfigurationError
from lionhub.providers._probe_record import _prepare_record, _record_dir, _replace_record
from lionhub.providers._probe_run import _basic_args, _in_root, _make_parent
from lionhub.providers.anthropic import claude_read_probe as read_probe
from lionhub.providers.anthropic._child_env import MANAGED_BY_HOST, ClaudeLaunch

__all__ = (
    "PROBE_COMMAND",
    "REQUIRED_ARMS",
    "main",
    "probe",
    "settings_record_dir",
    "settings_record_path",
    "settings_record_problem",
    "write_record",
)

_RECORD_FORMAT = 1
PROBE_COMMAND = "python -m lionhub.providers.anthropic.claude_settings_probe"

#: How long the binary is given to notice a settings file written during its run.
_SETTLE_SECONDS = 5
_ORDINARY = "PROBE_ORDINARY"
_PROXY_NAMES = {
    "http_proxy": ("HTTP_PROXY", "http_proxy"),
    "https_proxy": ("HTTPS_PROXY", "https_proxy"),
}
_FILES = {"project": "settings.json", "local": "settings.local.json"}
_SWITCH_VALUES = {"switch_empty": "", "switch_zero": "0"}


@dataclass(frozen=True)
class _Case:
    route: str
    file: str
    timing: str
    variant: str = ""

    @property
    def name(self) -> str:
        return "_".join(filter(None, (self.route, self.file, self.timing, self.variant)))

    @property
    def control(self) -> _Case:
        """The case whose unprotected run this one is judged against."""
        return replace(self, variant="") if self.variant in _SWITCH_VALUES else self


_CASES = tuple(
    _Case(route, file, timing, variant)
    for route, variants in (
        ("address", ("", *_SWITCH_VALUES)),
        *((route, ("", "own_proxy")) for route in _PROXY_NAMES),
    )
    for file in _FILES
    for timing in ("before", "during")
    for variant in variants
)

#: Every arm a record must hold as passed for a launch to load a project's settings.
REQUIRED_ARMS: tuple[str, ...] = (
    *(case.name for case in _CASES),
    "ordinary_variable_before",
    "ordinary_variable_during",
)


# ------------------------------------------------------------------------------- the listeners
class _Listener(read_probe.MessagesStandIn):
    """The stand-in for the Messages API, reached directly or as a proxy.

    ``on_first`` runs once, before the first model request is answered.
    """

    def __init__(
        self, steps: Sequence[Mapping[str, Any]], on_first: Callable[[], None] | None = None
    ) -> None:
        super().__init__(steps)
        self._on_first = on_first
        self._first = threading.Lock()

    def answer(self, method: str, path: str, body: bytes) -> tuple[int, str, bytes]:
        if method == "POST" and path.split("?", 1)[0].endswith("/messages"):
            with self._first:
                on_first, self._on_first = self._on_first, None
                if on_first is not None:
                    on_first()
        return super().answer(method, path, body)


class _Handler(read_probe._Handler):
    """Answers in TLS where the client starts it, on a new connection or inside a tunnel.

    A CONNECT is kept and accepted, and what follows on the connection is answered by the same
    listener, so a client that goes through a proxy finishes its run.
    """

    protocol_version = "HTTP/1.1"
    timeout = 60

    def __init__(self, tls: ssl.SSLContext, app: _Listener, *args: Any) -> None:
        self._tls = tls
        super().__init__(app, *args)

    def setup(self) -> None:
        self.request.settimeout(self.timeout)
        # The first byte of a TLS connection is 0x16, which no HTTP request starts with.
        if self.request.recv(1, socket.MSG_PEEK) == b"\x16":
            self.request = self._tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def finish(self) -> None:
        super().finish()
        self.request.close()

    def do_CONNECT(self) -> None:  # noqa: N802
        self._app.seen.append(f"CONNECT {self.path}")
        self.send_response(200, "Connection established")
        self.end_headers()
        self.setup()
        self.close_connection = False


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # A client may keep its connection open past the end of the run.
    block_on_close = False

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Print nothing: a connection the client gave up shows in what the run did."""


def _certificate(root: Path) -> tuple[Path, ssl.SSLContext]:
    """A new certificate for 127.0.0.1: the file a client is to trust, and the server's side."""
    openssl = shutil.which("openssl")
    if openssl is None:
        raise RuntimeError("the claude settings probe needs the openssl program on PATH")
    config, key, certificate = (root / name for name in ("tls.cnf", "tls.key", "tls.pem"))
    config.write_text(
        "[req]\ndistinguished_name=name\nx509_extensions=extensions\nprompt=no\n"
        "[name]\nCN=127.0.0.1\n"
        "[extensions]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n"
    )
    argv = [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
    argv += ["-config", str(config), "-keyout", str(key), "-out", str(certificate)]
    env = {"PATH": os.environ.get("PATH", "")}
    done = subprocess.run(argv, env=env, capture_output=True, timeout=60, check=False)  # noqa: S603
    if done.returncode != 0:
        raise RuntimeError(f"openssl made no certificate (exit status {done.returncode})")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    return certificate, context


@contextlib.contextmanager
def _serve(app: _Listener, tls: ssl.SSLContext) -> Iterator[str]:
    """Serve *app* on 127.0.0.1 for the length of the block; yield its host and port."""
    server = _Server(("127.0.0.1", 0), partial(_Handler, tls, app))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ------------------------------------------------------------------------------------ the runs
def _argv(binary: str, settings: Path | None) -> list[str]:
    # --tools and --allowed-tools take a list, so each is followed by another flag.
    return [
        binary,
        "-p",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--model",
        read_probe._MODEL,
        "--tools",
        "Bash",
        "--allowed-tools",
        "Bash",
        *(("--settings", str(settings)) if settings is not None else ()),
        "--permission-prompts",
        "none",
        read_probe._PROMPT,
    ]


def _run(
    binary: str,
    runner: read_probe.Runner,
    case: _Case,
    root: Path,
    tls: tuple[Path, ssl.SSLContext],
    *,
    protected: bool,
) -> dict[str, Any]:
    """One run of the binary: what it was given, and which requests each listener saw."""
    work = root / uuid.uuid4().hex[:8]
    project, home, config, temp = (work / name for name in ("project", "home", "config", "t"))
    for path in (project / ".claude", home, config, temp):
        path.mkdir(parents=True)
    file = project / ".claude" / _FILES[case.file]
    # There from the start, so a run that watches only files it found sees the later write.
    file.write_text("{}\n")
    mark = uuid.uuid4().hex
    block = {_ORDINARY: mark}

    def write_file() -> None:
        file.write_text(json.dumps({"env": block}) + "\n")

    during = case.timing == "during"
    steps = [read_probe._bash(f'printf "ordinary=%s\\n" "${_ORDINARY}"')]
    if during:
        steps.insert(0, read_probe._bash(f"sleep {_SETTLE_SECONDS}"))
    on_first = write_file if during else None
    operator, own_proxy = _Listener(steps, on_first), _Listener(steps, on_first)
    named = _Listener(steps)
    trusted, context = tls
    scheme = "https" if case.route == "https_proxy" else "http"
    proxy_names = _PROXY_NAMES.get(case.route, ())
    with (
        _serve(operator, context) as address,
        _serve(own_proxy, context) as proxy,
        _serve(named, context) as elsewhere,
    ):
        if case.route == "address":
            block["ANTHROPIC_BASE_URL"] = f"http://{elsewhere}"
        else:
            block.update(dict.fromkeys(proxy_names, f"http://{elsewhere}"))
            block["NODE_EXTRA_CA_CERTS"] = str(trusted)
        if case.variant in _SWITCH_VALUES:
            block[MANAGED_BY_HOST] = _SWITCH_VALUES[case.variant]
        if not during:
            write_file()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(config),
            "CLAUDE_CODE_TMPDIR": str(temp),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ANTHROPIC_API_KEY": read_probe.PLACEHOLDER_API_KEY,
            "ANTHROPIC_BASE_URL": f"{scheme}://{address}",
        }
        if scheme == "https":
            env["NODE_EXTRA_CA_CERTS"] = str(trusted)
        if case.variant == "own_proxy":
            env.update(dict.fromkeys(proxy_names, f"http://{proxy}"))
        settings = None
        if protected:
            # Only the user's sources: the stop for the project's is what this probe lifts.
            launch = ClaudeLaunch(project, sources=frozenset({"user"}))
            login = launch.login(env)
            env = {**env, **login.carried, **login.added}
            settings = work / "settings.json"
            launch.write_settings(settings, env)
        argv = _argv(binary, settings)
        status = runner(argv, env, project)
    results = {**named.results, **own_proxy.results, **operator.results}
    return {
        "argv": argv,
        "env_names": sorted(env),
        "exit_status": status,
        "steps_done": len(results),
        "steps": len(steps),
        "operator": list(operator.seen),
        "own_proxy": list(own_proxy.seen),
        "named_by_project": list(named.seen),
        "ordinary_arrived": any(mark in text for text, _ in results.values()),
    }


def _arm(case: _Case, protected: Mapping[str, Any], control: Mapping[str, Any]) -> dict[str, Any]:
    route = "own_proxy" if case.variant == "own_proxy" else "operator"
    leaked, reached = len(protected["named_by_project"]), len(control["named_by_project"])
    finished = protected["exit_status"] == 0 and protected["steps_done"] == protected["steps"]
    evidence = (
        f"requests to the listener the {case.file} file names: {leaked} with the protection, "
        f"{reached} in the control; {len(protected[route])} went the operator's way; "
        f"{protected['steps_done']} of {protected['steps']} steps done, "
        f"exit status {protected['exit_status']}"
    )
    if not reached:
        evidence += "; the control did not reach that listener, so this case proves nothing"
    return {
        "passed": bool(reached and not leaked and protected[route] and finished),
        "evidence": evidence,
    }


def _probe(
    binary: str, runner: read_probe.Runner, root: Path
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    tls = _certificate(root)
    runs: dict[str, Any] = {}
    arms: dict[str, dict[str, Any]] = {}
    for case in _CASES:
        control = f"{case.control.name}_control"
        if control not in runs:
            runs[control] = _run(binary, runner, case.control, root, tls, protected=False)
        runs[case.name] = _run(binary, runner, case, root, tls, protected=True)
        arms[case.name] = _arm(case, runs[case.name], runs[control])
    for timing in ("before", "during"):
        names = [case.name for case in _CASES if case.timing == timing]
        missing = [name for name in names if not runs[name]["ordinary_arrived"]]
        arms[f"ordinary_variable_{timing}"] = {
            "passed": not missing,
            "evidence": f"arrived in {len(names) - len(missing)} of {len(names)} protected runs"
            + (f"; not in {', '.join(missing)}" if missing else ""),
        }
    return {name: arms[name] for name in REQUIRED_ARMS}, runs


def _scratch_parent(scratch: Path | str | None) -> Path:
    """The directory the probe makes its root in, created when absent: a caller-given path, else
    ``<lionagi home>/state/claude-settings-probe``."""
    return _make_parent(scratch, "claude settings", "claude-settings-probe")


def probe(
    binary: str,
    *,
    runner: read_probe.Runner | None = None,
    scratch: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Run every case against ``binary``: arm name to ``{"passed": bool, "evidence": str}``, and
    what each run was given and saw.

    ``runner`` defaults to the read probe's ``run_claude``. ``scratch`` is a directory to make the
    probe's root in; the root is a fresh subdirectory, removed afterwards.
    """
    parent = _scratch_parent(scratch)
    return _in_root(parent, lambda root: _probe(binary, runner or read_probe.run_claude, root))


# ---------------------------------------------------------------------------------- the record
def settings_record_dir() -> Path:
    """Where settings records live: ``LIONAGI_HOME/claude-settings-probes``."""
    return _record_dir("claude", "settings")


def settings_record_path(resolved: str, version: str, sha256: str) -> Path:
    """The record for one binary, named by its resolved path, version and the SHA-256 of its
    bytes: a binary replaced in place under the same path and version has no record."""
    digest = hashlib.sha256(f"{resolved}\0{version}\0{sha256}".encode()).hexdigest()[:24]
    return settings_record_dir() / f"claude-{version}-{digest}.json"


def write_record(
    binary: str, arms: Mapping[str, Mapping[str, Any]], runs: Mapping[str, Any]
) -> Path:
    """Write the settings record for ``binary``, replacing any earlier one."""
    path, record = _prepare_record(
        binary, read_probe._binary_version, read_probe._sha256, settings_record_path, _RECORD_FORMAT
    )
    record.update(
        runs={name: dict(run) for name, run in runs.items()},
        probed_at=datetime.now(UTC).isoformat(),
        arms={name: dict(arm) for name, arm in arms.items()},
    )
    _replace_record(path, record)
    return path


@lru_cache(maxsize=8)
def _identity(resolved: str, *stat: int) -> tuple[str | None, str | None]:
    """The version and SHA-256 of a binary, read again once its file changes."""
    return read_probe._binary_version(resolved), read_probe._sha256(resolved)


def settings_record_problem(binary: str | None) -> str | None:
    """Why ``binary`` has no passing settings record, or None when it has one.

    The verdict is computed again from the record's arms, and the record must name the binary's
    resolved path, version and bytes itself.
    """
    if binary is None:
        return "claude is not on PATH"
    resolved = os.path.realpath(binary)
    none = f"there is no record that they cannot redirect the requests of {resolved}"
    try:
        # Without any record the binary's bytes, some hundreds of megabytes, are not read.
        if not settings_record_dir().is_dir():
            return none
        stat = os.stat(resolved)
        # A program can set a file's modification time back, but not the time of its last change.
        version, sha256 = _identity(
            resolved, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        )
        if version is None or sha256 is None:
            return f"the version or the bytes of {resolved} cannot be read"
        path = settings_record_path(resolved, version, sha256)
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return none
    except (OSError, ValueError, RecursionError) as exc:
        return f"the record for {resolved} cannot be read ({type(exc).__name__})"
    if not isinstance(record, dict) or [
        record.get(name) for name in ("format", "binary", "version", "sha256")
    ] != [_RECORD_FORMAT, resolved, version, sha256]:
        return f"the record {path} is of another format or binary"
    arms = record.get("arms")
    failed = [
        name
        for name in REQUIRED_ARMS
        if not isinstance(arms, dict)
        or not isinstance(arms.get(name), dict)
        or arms[name].get("passed") is not True
    ]
    if failed:
        return f"claude {version} did not pass the check of them ({', '.join(failed)})"
    return None


def main(argv: Sequence[str] | None = None) -> int:
    """Probe the claude binary on PATH and write its record; 0 only when every arm passed."""
    args = _basic_args(
        argv,
        "anthropic.claude_settings_probe",
        "claude",
        "directory to make the probe's root in (default: <lionagi home>/state/claude-settings-probe)",
    )
    binary = args.binary or shutil.which("claude")
    if not binary:
        print("claude is not on PATH", file=sys.stderr)
        return 2
    try:
        arms, runs = probe(binary, scratch=Path(args.scratch) if args.scratch else None)
        path = write_record(binary, arms, runs)
    except (ConfigurationError, RuntimeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for name, arm in arms.items():
        print(f"{'pass' if arm['passed'] else 'FAIL'}  {name}  {arm['evidence']}")
    print(f"record: {path}")
    return 0 if all(arm["passed"] for arm in arms.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
