# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Leg-host mode: a Studio daemon that runs agent legs for a caller on another machine.

Set ``LIONAGI_STUDIO_LEG_HOST=1`` and the daemon accepts one shape of work: an ``agent``
launch naming a configured repository and a full commit, which it runs in a detached
worktree it makes for that launch and removes afterwards. Everything else a caller could
ask for is refused, and the refusals are listed in docs/guides/remote-legs.md.

What the daemon holds, it never hands to a leg: the leg's environment is an allow-list,
its MCP configuration is off, and its working tree is one the daemon checked out itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import ipaddress
import json
import logging
import os
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

from lionagi._paths import find_lionagi_dirs
from lionhub.orchestration.scheduler.settings import _env_flag
from lionhub.serve.daemon import leg_files
from lionhub.serve.daemon.credential import daemon_token

__all__ = (
    "LEG_HOST_ENV",
    "HoldLockError",
    "LegLaunch",
    "LegSetupError",
    "LegRepo",
    "capabilities",
    "enabled",
    "leg_env",
    "load_repos",
    "make_worktree",
    "max_launches",
    "read_result",
    "remove_worktree",
    "result_path",
    "startup_refusals",
    "sweep_worktrees",
    "validate_launch",
    "worktree_refusal",
    "write_outputs",
    "write_result",
)

_log = logging.getLogger(__name__)

LEG_HOST_ENV = "LIONAGI_STUDIO_LEG_HOST"
_HOLD_LOCK_ENV = "LIONAGI_STUDIO_LEG_HOST_HOLD_LOCK"
_MAX_LAUNCHES_ENV = "LIONAGI_STUDIO_LEG_HOST_MAX_LAUNCHES"
_DEFAULT_MAX_LAUNCHES = 2
_TOKEN_ENV = "LIONAGI_STUDIO_AUTH_TOKEN"  # noqa: S105 — a variable name, not a value

#: The most of a leg's standard output kept as its result: the last bytes, where its final
#: message is.
RESULT_CAP_BYTES = 1024 * 1024

_HEAD = re.compile(r"[0-9a-f]{40}")
_BARE_NAME = re.compile(r"[a-z0-9_-]+")
#: Invocation ids are ``short_id`` values: lowercase hex. Nothing else names a worktree.
_INVOCATION_ID = re.compile(r"[0-9a-f]{8,32}")

#: Private network ranges a tailnet assigns. A bind or a peer outside these and loopback is
#: reachable from networks the operator did not choose.
_TAILNET_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)

#: The only providers whose children run under a sandbox that denies reads of the account's
#: credential files. A profile on any other provider is refused here until that is measured.
_CONTAINED_PROVIDERS = frozenset({"claude_code"})

#: The variables a leg receives from the daemon's environment. Everything else, the daemon's
#: bearer included, stays with the daemon.
_LEG_ENV_ALLOW = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "CLAUDE_CODE_OAUTH_TOKEN",
    # Where the leg finds its lionagi home and its subscription accounts: the ones the daemon
    # checked a named account against, rather than the defaults an unconfigured process uses.
    "LIONAGI_HOME",
    "LIONAGI_LOGINS_DIR",
)

#: Request fields a leg-host launch may carry. Any other field set to a value is refused.
_ALLOWED_FIELDS = frozenset(
    {
        "action_kind",
        "action_agent",
        "action_prompt",
        "action_repo",
        "action_head",
        "action_account",
        "action_inputs",
        "action_outputs",
    }
)

#: Files in a worktree that would configure the leg from the tree under review.
_TREE_CONFIG_NAMES = (".lionagi", ".mcp.json", ".claude")

#: Seconds ``git worktree remove`` may take before it is killed. A leg's end waits for the
#: removal even across a cancel, so this bound is what keeps a hung removal from holding the
#: host's shutdown. A worktree left behind is removed when the host next starts.
_REMOVE_TIMEOUT_S = 120.0


class LegSetupError(RuntimeError):
    """A leg could not be given its worktree; the launch fails with this message."""


class HoldLockError(RuntimeError):
    """A launch was refused because a bench window is held or the hold lock cannot be checked.

    Every launch the daemon admits, through its routes or through the ``launch`` service an
    attached application is handed, raises this before taking a launch slot. The daemon's
    routes answer it with HTTP 503.
    """


def enabled() -> bool:
    """True when this daemon runs in leg-host mode."""
    return _env_flag(LEG_HOST_ENV, default=False)


def max_launches() -> int:
    """The most leg launches that may run at once (default 2)."""
    raw = os.environ.get(_MAX_LAUNCHES_ENV, "").strip()
    if not raw:
        return _DEFAULT_MAX_LAUNCHES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{_MAX_LAUNCHES_ENV} must be a positive integer, got {raw!r}") from exc
    if value < 1:
        raise ValueError(f"{_MAX_LAUNCHES_ENV} must be a positive integer, got {raw!r}")
    return value


def _hold_lock_path() -> Path | None:
    raw = os.environ.get(_HOLD_LOCK_ENV)
    if raw is None:
        return None
    path = Path(raw.strip())
    if not path.is_absolute():
        raise ValueError(f"{_HOLD_LOCK_ENV} must name an absolute path")
    return path


def _hold_lock_fcntl() -> ModuleType:
    try:
        import fcntl
    except ImportError as exc:
        raise OSError(errno.ENOSYS, "POSIX flock is unavailable on this host") from exc
    return fcntl


def _probe_hold_lock(path: Path) -> None:
    fcntl = _hold_lock_fcntl()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        _log.info("Leg-host hold lock %s is missing; admitting the launch.", path)
        return

    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            code = errno.EISDIR if stat.S_ISDIR(mode) else errno.EINVAL
            raise OSError(code, "The hold lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno == errno.EWOULDBLOCK:
                raise HoldLockError(f"A bench window is held at {path}") from exc
            raise
    finally:
        # Closing the descriptor releases the probe before a launch can take a slot.
        os.close(fd)


def _check_hold_lock() -> None:
    if not enabled():
        return
    try:
        path = _hold_lock_path()
    except ValueError as exc:
        # Startup refuses this value; one changed afterwards is the host's fault, not the
        # caller's, so it is refused like any other lock that cannot be checked.
        raise HoldLockError(f"Cannot check leg-host hold lock: {exc}") from exc
    if path is None:
        return
    try:
        _probe_hold_lock(path)
    except OSError as exc:
        raise HoldLockError(f"Cannot check leg-host hold lock {path}: errno {exc.errno}") from exc


def capabilities() -> dict[str, Any]:
    """What ``GET /api/launches/capabilities`` reports, so a client can refuse a plain daemon."""
    is_leg_host = enabled()
    return {
        "leg_host": is_leg_host,
        "pinned_head": is_leg_host,
        "named_account": is_leg_host,
        "max_concurrent": max_launches(),
        # Configured, whether or not the value is valid: an invalid one refuses each launch.
        "hold_lock": is_leg_host and _HOLD_LOCK_ENV in os.environ,
        "inputs": is_leg_host,
        "max_inputs": leg_files.MAX_INPUTS if is_leg_host else None,
        "max_blob_bytes": leg_files.max_blob_bytes() if is_leg_host else None,
        "outputs": is_leg_host,
        "max_outputs": leg_files.MAX_OUTPUTS if is_leg_host else None,
    }


def _lionagi_home() -> Path:
    return Path.home() / ".lionagi"


@dataclass(frozen=True)
class LegRepo:
    """A repository the leg host may check out: its clone and the root its worktrees go under."""

    name: str
    clone: Path
    worktrees: Path


def load_repos(path: Path | None = None) -> dict[str, LegRepo]:
    """Read ``~/.lionagi/leg_repos.yaml``: ``{name: {clone: PATH, worktrees: PATH}}``.

    Both paths must be absolute after ``~`` expansion. A missing file is no repositories.
    """
    path = path or _lionagi_home() / "leg_repos.yaml"
    if not path.is_file():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must map repository names to {{clone, worktrees}}")
    repos: dict[str, LegRepo] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not _BARE_NAME.fullmatch(name):
            raise ValueError(f"{path}: repository name {name!r} must match [a-z0-9_-]+")
        if not isinstance(entry, dict) or set(entry) != {"clone", "worktrees"}:
            raise ValueError(f"{path}: {name} must have exactly 'clone' and 'worktrees'")
        clone, worktrees = (Path(str(entry[key])).expanduser() for key in ("clone", "worktrees"))
        if not clone.is_absolute() or not worktrees.is_absolute():
            raise ValueError(f"{path}: {name}'s clone and worktrees must be absolute paths")
        repos[name] = LegRepo(name=name, clone=clone, worktrees=worktrees)
    return repos


def _is_loopback_or_tailnet(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return address == "localhost"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or any(ip in net for net in _TAILNET_NETS)


def _named_mcp_servers(path: Path, key: str) -> list[str]:
    """The MCP server names *path*'s JSON lists under *key*; an unreadable file names one."""
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"<unreadable {path.name}>"]
    servers = data.get(key) if isinstance(data, dict) else None
    return sorted(servers) if isinstance(servers, dict) else []


def _leg_toml_table(path: Path, key: str) -> dict[str, Any]:
    """Read a named table from an optional regular file; report only its path on failure."""

    def nonblocking(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NONBLOCK", 0))

    try:
        with open(path, "rb", opener=nonblocking) as stream:
            if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                table = tomllib.load(stream).get(key, {})
                if isinstance(table, dict):
                    return table
    except FileNotFoundError:
        if not path.is_symlink():
            return {}
    except (OSError, ValueError, RecursionError):
        pass
    raise ValueError(f"{path} is unreadable: the leg host cannot check its {key} table")


def _codex_mcp_refusals() -> list[str]:
    from lionagi._errors import ConfigurationError
    from lionhub.agent.subscription_accounts import ACCOUNTS_FILE, _codex_account_homes, logins_dir
    from lionhub.providers.openai._codex_profile import codex_home_for_env

    env = leg_env(os.environ)
    reasons = []
    homes = []
    try:
        homes.append(codex_home_for_env(env))
    except ConfigurationError:
        reasons.append("the leg's default Codex home cannot be resolved")
    try:
        accounts_file = logins_dir(env) / ACCOUNTS_FILE
        rows = _leg_toml_table(accounts_file, "codex")
        homes.extend(Path(home) for home in _codex_account_homes(accounts_file, rows))
    except ConfigurationError:
        reasons.append("the leg host cannot resolve its registered Codex account homes")
    except ValueError as exc:
        reasons.append(str(exc))

    for home in dict.fromkeys(homes):
        path = home / "config.toml"
        try:
            named = sorted(_leg_toml_table(path, "mcp_servers"))
        except ValueError as exc:
            reasons.append(str(exc))
            continue
        if named:
            reasons.append(
                f"{path} names MCP servers ({', '.join(map(repr, named))}): "
                "a remote leg reaches no MCP server"
            )
    return reasons


def startup_refusals(*, host: str) -> list[str]:
    """Why this daemon must not start in leg-host mode; empty when it may."""
    reasons = []
    if not daemon_token():
        reasons.append(
            f"no bearer is configured ({_TOKEN_ENV}, or its _FD or _FILE form): a leg host "
            "never serves without its bearer"
        )
    if not _is_loopback_or_tailnet(host):
        reasons.append(
            f"the bind address {host!r} is neither loopback nor a tailnet address: a leg host "
            "listens only where the operator's own private network reaches it"
        )
    home = Path.home()
    for path, key in (
        (_lionagi_home() / ".mcp.json", "mcpServers"),
        (home / ".claude.json", "mcpServers"),
    ):
        named = _named_mcp_servers(path, key)
        if named:
            reasons.append(
                f"{path} names MCP servers ({', '.join(named)}): a remote leg reaches no MCP server"
            )
    reasons.extend(_codex_mcp_refusals())
    if not load_repos():
        reasons.append("~/.lionagi/leg_repos.yaml configures no repository")
    reasons.extend(_sandbox_refusals())
    for limit in (leg_files.max_blob_bytes, leg_files.max_store_bytes):
        try:
            limit()
        except ValueError as exc:
            reasons.append(str(exc))
    try:
        if _hold_lock_path() is not None:
            _hold_lock_fcntl()
    except ValueError as exc:
        reasons.append(str(exc))
    except OSError as exc:
        reasons.append(f"{_HOLD_LOCK_ENV}: {exc.strerror}")
    return reasons


def _sandbox_refusals() -> list[str]:
    """Why the host's child sandbox cannot confine a leg; empty when it can."""
    from lionagi._errors import ConfigurationError
    from lionagi.settings import user_settings_path
    from lionhub.agent.child_sandbox import resolve_child_sandbox

    try:
        policy = resolve_child_sandbox(None)
    except ConfigurationError as exc:
        return [f"the child sandbox settings do not resolve: {exc}"]
    if not policy.enabled:
        return [
            f"child_sandbox is disabled in {user_settings_path(check=False)}: every leg runs "
            "under it"
        ]
    return []


def _lifted_read_denials(agent: str) -> list[str]:
    """The default read denials *agent*'s profile is exempted from on this host."""
    from lionagi._errors import ConfigurationError
    from lionhub.agent.child_sandbox import DEFAULT_DENY_READ, resolve_child_sandbox

    try:
        denied = set(resolve_child_sandbox(agent).deny_read)
    except ConfigurationError:
        raise ValueError(
            "this host cannot verify its profile settings or account registry"
        ) from None
    return [path for path in DEFAULT_DENY_READ if path not in denied]


@dataclass(frozen=True)
class LegLaunch:
    """A validated leg-host launch."""

    repo: LegRepo
    head: str
    agent: str
    account: str | None = None
    """The subscription account the leg runs on in place of its role's, passed as
    ``li agent --account``; None runs it on the account its role names, if any."""
    inputs: tuple[leg_files.LegInput, ...] = ()
    """Uploaded files placed read-only in the leg's worktree before it starts."""
    outputs: tuple[str, ...] = ()
    """Paths whose files are kept as blobs once the leg's process group has ended."""


def _profile_provider(agent: str) -> str | None:
    """The provider *agent*'s profile in ``~/.lionagi/agents`` runs on, or None if it names none."""
    from lionagi.service.connections.registry import EndpointRegistry
    from lionhub.orchestration.spawn import load_agent_profile
    from lionhub.providers.model_spec import parse_model_spec

    # Read from the account home, so only ~/.lionagi/agents is searched: a working
    # directory's project profiles never decide what a leg runs as.
    profile = load_agent_profile(agent, cwd=Path.home())
    if not profile.model:
        return None
    spec = parse_model_spec(profile.model).model
    if "/" not in spec:
        return None
    return EndpointRegistry.canonical_provider(spec.split("/", 1)[0])


def validate_launch(data: dict[str, Any]) -> LegLaunch:
    """The leg-host refusals for one launch request; raises ValueError (a 422) on the first."""
    extra = sorted(
        k for k, v in data.items() if v not in (None, [], "") and k not in _ALLOWED_FIELDS
    )
    if extra:
        raise ValueError(f"a leg host accepts no {', '.join(extra)}")
    if data.get("action_kind") != "agent":
        raise ValueError(f"a leg host runs only agent launches, not {data.get('action_kind')!r}")
    agent = data.get("action_agent")
    if not isinstance(agent, str) or not _BARE_NAME.fullmatch(agent):
        raise ValueError(
            "action_agent must be a bare profile name ([a-z0-9_-]+) from the host's own "
            "~/.lionagi/agents"
        )
    if not (data.get("action_prompt") or "").strip():
        raise ValueError("action_prompt is required")
    head = data.get("action_head")
    if not isinstance(head, str) or not _HEAD.fullmatch(head):
        raise ValueError("action_head must be a full 40-character lowercase hex commit")
    repos = load_repos()
    repo = repos.get(data.get("action_repo") or "")
    if repo is None:
        raise ValueError(
            f"action_repo {data.get('action_repo')!r} is not a repository this host serves"
        )
    try:
        provider = _profile_provider(agent)
    except (FileNotFoundError, ValueError) as exc:
        raise ValueError(f"profile {agent!r} cannot be read on this host: {exc}") from exc
    if provider not in _CONTAINED_PROVIDERS:
        raise ValueError(
            f"profile {agent!r} runs on {provider or 'no named provider'}; a leg host runs only "
            f"{', '.join(sorted(_CONTAINED_PROVIDERS))} profiles, whose sandbox denies reads of "
            "the account's credential files"
        )
    account = data.get("action_account")
    if account in (None, ""):
        account = None
    else:
        from lionhub.agent.subscription_accounts import SubscriptionAccountError, resolve_account

        # Resolve the name before building the read policy, which also reads the registry.
        # Only the leg reads the token. The caller gets a reason without host paths.
        try:
            resolve_account(account, provider)
        except SubscriptionAccountError as exc:
            reason = exc.details.get("reason")
            if reason == "invalid_name":
                message = "not an account name"
            elif reason == "duplicate":
                message = f"{account!r} is defined twice for {provider}"
            elif reason == "missing":
                message = f"{account!r} is not an account this host has for {provider}"
            else:
                message = "the host's account registry is invalid or unreadable"
            raise ValueError(f"action_account: {message}") from None
    lifted = _lifted_read_denials(agent)
    if lifted:
        raise ValueError(
            f"profile {agent!r} is exempted from reading {', '.join(lifted)}; a leg host lifts no "
            "read denial"
        )
    inputs = leg_files.parse_inputs(data.get("action_inputs"))
    outputs = leg_files.parse_outputs(data.get("action_outputs"))
    return LegLaunch(
        repo=repo, head=head, agent=agent, account=account, inputs=inputs, outputs=outputs
    )


def _worktree_path(repo: LegRepo, invocation_id: str) -> Path:
    """``<worktrees>/<invocation_id>``, refused unless the id is a daemon id and the path sits
    strictly inside the root."""
    if not _INVOCATION_ID.fullmatch(invocation_id):
        raise ValueError(f"invocation id {invocation_id!r} is not one this daemon issues")
    root = repo.worktrees.resolve()
    path = (root / invocation_id).resolve()
    if path.parent != root:
        raise ValueError(f"worktree path {path} is not directly under {root}")
    return path


async def _git(*args: str, timeout: float | None = None) -> tuple[int, str]:
    """Run git with *args*. Past *timeout* seconds the process is killed and the run fails."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=leg_env(os.environ),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return 1, f"git {' '.join(args)} did not finish within {timeout:g}s and was killed"
    return proc.returncode or 0, out.decode(errors="replace")[-2000:]


async def make_worktree(launch: LegLaunch, invocation_id: str) -> Path:
    """Fetch *launch*'s head into the clone and check it out detached at ``<root>/<id>``."""
    path = _worktree_path(launch.repo, invocation_id)
    launch.repo.worktrees.mkdir(parents=True, exist_ok=True)
    clone = str(launch.repo.clone)
    rc, out = await _git("-C", clone, "fetch", "--quiet", "origin", launch.head)
    if rc != 0:
        raise LegSetupError(f"cannot fetch {launch.head} into {launch.repo.name}: {out.strip()}")
    rc, out = await _git("-C", clone, "worktree", "add", "--detach", str(path), launch.head)
    if rc != 0:
        raise LegSetupError(f"cannot make the worktree for {launch.head}: {out.strip()}")
    rc, out = await _git("-C", str(path), "rev-parse", "HEAD")
    if rc != 0 or out.strip() != launch.head:
        await remove_worktree(launch.repo, invocation_id)
        raise LegSetupError(f"the worktree is at {out.strip()!r}, not {launch.head}")
    return path


def worktree_refusal(path: Path) -> str | None:
    """Why the tree at *path* may not host a leg: it carries configuration a leg would load."""
    found = [name for name in _TREE_CONFIG_NAMES if (path / name).exists()]
    shadowing = [d for d in find_lionagi_dirs(path) if d.resolve() != _lionagi_home().resolve()]
    if shadowing:
        found.extend(str(d) for d in shadowing if str(d) not in found)
    if not found:
        return None
    return (
        f"the tree carries configuration a leg would load ({', '.join(found)}); a leg runs on "
        "the host's own configuration only"
    )


async def remove_worktree(repo: LegRepo, invocation_id: str) -> bool:
    """Remove ``<root>/<invocation_id>`` with ``git worktree remove`` and nothing else.

    A path that fails the id or containment check is left where it is. Returns whether git
    reported the removal.
    """
    try:
        path = _worktree_path(repo, invocation_id)
    except ValueError:
        return False
    rc, _out = await _git(
        "-C", str(repo.clone), "worktree", "remove", "--force", str(path), timeout=_REMOVE_TIMEOUT_S
    )
    return rc == 0


async def sweep_worktrees(repo: LegRepo, *, live: set[str]) -> list[str]:
    """Remove each leftover worktree under *repo*'s root whose invocation is not in *live*."""
    root = repo.worktrees
    if not root.is_dir():
        return []
    removed = []
    for entry in sorted(root.iterdir()):
        if entry.name in live or not _INVOCATION_ID.fullmatch(entry.name):
            continue
        if await remove_worktree(repo, entry.name):
            removed.append(entry.name)
    return removed


def leg_env(environ: Any) -> dict[str, str]:
    """The allow-listed subset of *environ* a leg is started with."""
    return {name: environ[name] for name in _LEG_ENV_ALLOW if environ.get(name)}


def _results_root() -> Path:
    return _lionagi_home() / "leg_results"


def result_path(invocation_id: str) -> Path:
    """Where a leg's result is kept: under the host's own state, never in the worktree."""
    if not _INVOCATION_ID.fullmatch(invocation_id):
        raise ValueError(f"invocation id {invocation_id!r} is not one this daemon issues")
    return _results_root() / f"{invocation_id}.json"


def _write_record(invocation_id: str, payload: dict[str, Any]) -> None:
    """Replace *invocation_id*'s stored record whole, so a reader never sees half of one."""
    path = result_path(invocation_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = path.with_name(f".{path.name}.{os.getpid()}.part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(part, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)
        raise


def write_result(invocation_id: str, stdout: bytes, *, total: int) -> None:
    """Keep the last :data:`RESULT_CAP_BYTES` of a leg's standard output as its result."""
    payload = read_result(invocation_id) or {}
    payload["result"] = stdout[-RESULT_CAP_BYTES:].decode(errors="replace")
    payload["truncated"] = total > RESULT_CAP_BYTES
    _write_record(invocation_id, payload)


def write_outputs(invocation_id: str, outputs: list[dict[str, Any]]) -> None:
    """Keep the entries :func:`leg_files.collect_outputs` made beside the leg's result.

    A leg that ended with no result (cancelled, timed out, never started) gets a record
    with a null result, so its outputs can still be read.
    """
    payload = read_result(invocation_id) or {"result": None, "truncated": False}
    payload["outputs"] = outputs
    _write_record(invocation_id, payload)


def read_result(invocation_id: str) -> dict[str, Any] | None:
    """The stored result of *invocation_id*, or None while it has none."""
    path = result_path(invocation_id)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))
