# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Give the khive MCP servers a child agent is handed an actor of their own.

khive resolves a server's actor from its ``--actor`` flag first, then from
``<cwd>/.khive/config.toml``, then from the ``KHIVE_ACTOR`` environment
variable. A child normally runs as ``agent:<profile>``: the flag names it, so
a config in the directory the child was launched from (often its parent's)
does not decide who the child is. ``KHIVE_ACTOR`` carries the same name as a
fallback. The server's packs are left as configured.

A write-capable child started by the lion MCP server is the exception. That
server writes a per-run actor config into the child's own directory, naming a
child actor derived from the submitter and the namespaces it may read, and
names the same actor in ``LIONAGI_MCP_CHILD_ACTOR``. It also keeps a copy of
that config in the run's own job directory, read-only, and names the copy in
``LIONAGI_MCP_CHILD_ACTOR_CONFIG`` and its SHA-256 digest in
``LIONAGI_MCP_CHILD_ACTOR_CONFIG_SHA256``. When the copy is still a regular
file holding exactly those bytes and names the actor, each khive server is
started with ``--config <copy> --actor <actor>``. ``--config`` makes khive
ignore every config in the server's working directory, so a child that
rewrites ``./.khive/config.toml`` or writes a ``./khive.toml`` through a shell
command moves neither the actor nor the namespaces of a server started after
that. A copy whose bytes changed, the actor kept or not, is not used: the
servers then run as ``agent:<profile>``. The server also reports an edited copy
when the run ends.

The copy is checked when a server is configured, and khive reads it when the
server starts. A process running as the same OS account can make the copy
writable again, or swap it between those two moments, and any process the child
starts gets whatever environment the child gives it. Neither the check nor the
file mode stops a child that sets out to do that; the end-of-run comparison is
what reports it.

A child started by a server that keeps no copy has only the directory config.
The process directory then verifies the per-run actor. When the provider's
working directory also names it, the servers get no ``--actor`` flag or ``cwd``
of their own, so that config decides, namespaces included. Otherwise the flag
pins the verified actor. ``KHIVE_ACTOR`` carries the same name for every worker
in the run.

Both variables are inherited by every process the child starts. A nested
orchestrator started from a per-run child therefore resolves each of its
workers to the per-run actor rather than to ``agent:<profile>``: the
descendants of a per-run child act as that child. The check compares the
variable with the config the server wrote. It is a consistency check, not
authentication.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import tomllib as _toml
from collections.abc import Mapping
from typing import Any

from lionagi._errors import ConfigurationError

__all__ = (
    "ACTOR_CONFIG_PATH",
    "KHIVE_ACTOR_ENV",
    "MINTED_CHILD_ACTOR_CONFIG_ENV",
    "MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV",
    "MINTED_CHILD_ACTOR_ENV",
    "attribute_khive_servers",
    "child_khive_actor",
    "config_actor_id",
    "is_khive_server",
    "minted_child_actor",
    "minted_child_actor_config",
    "run_khive_actor",
)

# The actor id is a name, never a secret, so a provider that keeps a server's env
# off the command line may still pass this one key on it.
KHIVE_ACTOR_ENV = "KHIVE_ACTOR"
# Set by the lion MCP server on a child it minted a per-run actor config for.
MINTED_CHILD_ACTOR_ENV = "LIONAGI_MCP_CHILD_ACTOR"
# Set beside it to the copy of that config the server keeps in the run's own job directory.
MINTED_CHILD_ACTOR_CONFIG_ENV = "LIONAGI_MCP_CHILD_ACTOR_CONFIG"
# Set beside that to the SHA-256 hex digest of the bytes the server wrote into the copy.
MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV = "LIONAGI_MCP_CHILD_ACTOR_CONFIG_SHA256"
# A per-run actor config is a few hundred bytes; a copy larger than this is not read.
_MAX_CONFIG_COPY_BYTES = 1 << 20
# A directory's khive actor config, relative to the directory. The lion MCP server writes a
# per-run child's config here, and this module reads it back.
ACTOR_CONFIG_PATH = os.path.join(".khive", "config.toml")
# Environment names that choose which namespace, config file or database a khive server
# uses. A server entry's own values for them are dropped, so they cannot move the child to a
# store or namespace its actor's config does not name. ``KHIVE_SOCKET`` and ``KHIVE_PID`` hand
# the server to a khive process already running, which serves its own store; ``HOME`` holds
# the default database and the last config file the server looks for. Only the entry's own env
# changes: a value the server inherits from the process that starts it still reaches it.
STORE_SELECTING_ENV = (
    "KHIVE_NAMESPACE",
    "KHIVE_CONFIG",
    "KHIVE_DB",
    "KHIVE_SOCKET",
    "KHIVE_PID",
    "HOME",
)
# Options of ``kkernel`` that choose the config file or database a server uses. An argument is
# written on purpose, where an env value may be inherited, so a server entry passing one is
# refused rather than corrected. ``--config`` also names the namespaces its actor may read.
STORE_SELECTING_ARGS = ("--config", "--db")
_KHIVE_COMMAND = "kkernel"
_ANONYMOUS_ACTOR = "agent:anonymous"
_PROFILE_NAME = re.compile(r"[A-Za-z0-9._-]+")

logger = logging.getLogger(__name__)


def child_khive_actor(profile: str | None) -> str:
    """The khive actor id for a child agent running the named profile.

    ``agent:<profile>`` when the name is a non-empty string made only of
    ``[A-Za-z0-9._-]``; anything else (no profile, an empty name, a name with a
    path separator, a space or a non-ASCII character) is ``agent:anonymous``.
    """
    if isinstance(profile, str) and _PROFILE_NAME.fullmatch(profile):
        return f"agent:{profile}"
    return _ANONYMOUS_ACTOR


def config_actor_id(parsed: Mapping[str, Any]) -> Any:
    """The ``[actor].id`` of a parsed khive config, or None when it has no ``[actor]`` table.

    The value is returned as written, so a caller checks its type.
    """
    table = parsed.get("actor")
    return table.get("id") if isinstance(table, dict) else None


def _names_actor(path: str, actor: str) -> bool:
    """Whether the khive config at ``path`` parses and its ``[actor].id`` is ``actor``."""
    try:
        with open(path, "rb") as fh:
            parsed = _toml.load(fh)
    except (OSError, ValueError):
        return False
    return config_actor_id(parsed) == actor


def _pinned_bytes(path: str, digest: str) -> bytes | None:
    """The bytes of the regular file at ``path`` when their SHA-256 hex digest is ``digest``.

    None when the file is missing, is a link, a FIFO or anything else that is not
    a regular file, cannot be read, is larger than ``_MAX_CONFIG_COPY_BYTES``, or
    holds other bytes. The file is opened without following a link or waiting on
    a FIFO.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            data = fh.read(_MAX_CONFIG_COPY_BYTES + 1)
    except OSError:
        return None
    if len(data) > _MAX_CONFIG_COPY_BYTES:
        return None
    return data if hashlib.sha256(data).hexdigest() == digest else None


def minted_child_actor_config() -> str | None:
    """The job directory's copy of this child's per-run actor config, or None.

    Returns the path in ``LIONAGI_MCP_CHILD_ACTOR_CONFIG`` only when it is
    absolute, ``LIONAGI_MCP_CHILD_ACTOR`` and
    ``LIONAGI_MCP_CHILD_ACTOR_CONFIG_SHA256`` are set, the file at the path is a
    regular file whose bytes have that digest, and those bytes name the actor in
    ``[actor].id``. Otherwise the result is None, so a copy rewritten after
    submit is refused even when it still names the actor.
    """
    actor = os.environ.get(MINTED_CHILD_ACTOR_ENV, "")
    path = os.environ.get(MINTED_CHILD_ACTOR_CONFIG_ENV, "")
    digest = os.environ.get(MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV, "")
    if not actor or not path or not digest or not os.path.isabs(path):
        return None
    data = _pinned_bytes(path, digest)
    if data is None:
        return None
    try:
        parsed = _toml.loads(data.decode("utf-8"))
    except ValueError:
        return None
    return path if config_actor_id(parsed) == actor else None


def minted_child_actor(cwd: str | os.PathLike[str] | None = None) -> str | None:
    """The per-run actor minted for this child, or None.

    Returns the value of ``LIONAGI_MCP_CHILD_ACTOR`` only when a config the
    server wrote names the same ``[actor].id``. When
    ``LIONAGI_MCP_CHILD_ACTOR_CONFIG`` is set, that config is the job
    directory's copy (see ``minted_child_actor_config``) and ``cwd`` is not
    read, so an edit to the child's own tree does not change the answer.
    Otherwise it is ``<cwd>/.khive/config.toml`` (``cwd`` defaults to the
    working directory). If the variable is unset or empty, or the config is
    missing, unreadable or names another actor, the result is None. The variable
    alone never changes attribution.
    """
    actor = os.environ.get(MINTED_CHILD_ACTOR_ENV, "")
    if not actor:
        return None
    if os.environ.get(MINTED_CHILD_ACTOR_CONFIG_ENV):
        return actor if minted_child_actor_config() is not None else None
    path = os.path.join(os.fspath(cwd) if cwd is not None else os.getcwd(), ACTOR_CONFIG_PATH)
    return actor if _names_actor(path, actor) else None


def run_khive_actor(profile: str | None) -> str:
    """The khive actor this process's child runs as.

    The per-run actor verified in the process directory, otherwise
    ``child_khive_actor(profile)``. A provider's directory only decides whether
    its server needs the actor flag.
    """
    return minted_child_actor() or child_khive_actor(profile)


def is_khive_server(spec: Any) -> bool:
    """Whether a server entry launches the khive kernel (command basename ``kkernel``)."""
    if not isinstance(spec, Mapping):
        return False
    command = spec.get("command")
    return isinstance(command, str) and os.path.basename(command) == _KHIVE_COMMAND


def _actor_args(
    value: Any,
    actor: str,
    *,
    name: Any,
    pass_actor_flag: bool = True,
    config: str | None = None,
) -> list[Any]:
    """Copy a server's args without any actor or namespace option, then add ``--actor``.

    ``--actor`` goes right after a leading ``mcp`` subcommand, otherwise at the
    end. With ``config``, ``--config <config>`` goes in front of it, and any
    ``--config <config>`` already in the args is dropped first, so attributing
    an attributed entry again does not repeat it. With ``pass_actor_flag=False``
    nothing is added, so the server's directory config decides its actor. Args
    that are not a list or tuple are dropped. A dropped ``--namespace`` option
    and dropped args are each logged as a warning naming the server ``name``,
    since either can undo a pin its operator wrote.
    """
    if value is not None and not isinstance(value, (list, tuple)):
        logger.warning(
            "khive server %r: its args are a %s, not a list, so they are dropped",
            name,
            type(value).__name__,
        )
    original = value if isinstance(value, (list, tuple)) else ()
    args = []
    namespace_dropped = False
    i = 0
    while i < len(original):
        arg = original[i]
        i += 1
        if isinstance(arg, str):
            if arg in ("--actor", "--namespace"):
                namespace_dropped = namespace_dropped or arg == "--namespace"
                following = original[i] if i < len(original) else None
                if i < len(original) and not (
                    isinstance(following, str) and following.startswith("-")
                ):
                    i += 1
                continue
            if arg.startswith(("--actor=", "--namespace=")):
                namespace_dropped = namespace_dropped or arg.startswith("--namespace=")
                continue
            if config is not None:
                if arg == "--config" and i < len(original) and original[i] == config:
                    i += 1
                    continue
                if arg == f"--config={config}":
                    continue
        args.append(arg)
    if namespace_dropped:
        logger.warning(
            "khive server %r: its --namespace option is dropped; a child's khive server takes "
            "its namespaces from its actor",
            name,
        )
    if pass_actor_flag:
        offset = 1 if original and original[0] == "mcp" else len(args)
        pinned = ["--config", config] if config is not None else []
        args[offset:offset] = [*pinned, "--actor", actor]
    return args


def _store_selecting_arg(value: Any, *, allowed_config: str | None = None) -> str | None:
    """The first option of ``STORE_SELECTING_ARGS`` in a server's args, or None.

    ``--config <allowed_config>`` (or its ``=`` form) is not counted: it is the
    pin attribution itself adds, found again when an entry is attributed twice.
    """
    if not isinstance(value, (list, tuple)):
        return None
    i = 0
    while i < len(value):
        arg = value[i]
        i += 1
        if not isinstance(arg, str):
            continue
        if allowed_config is not None:
            if arg == "--config" and i < len(value) and value[i] == allowed_config:
                i += 1
                continue
            if arg == f"--config={allowed_config}":
                continue
        for option in STORE_SELECTING_ARGS:
            if arg == option or arg.startswith(f"{option}="):
                return option
    return None


def _store_args_refusal(name: Any, option: str) -> ConfigurationError:
    widening = (
        " A config file also names the namespaces its actor may read, so it would widen what "
        "the child can read as well."
        if option == "--config"
        else ""
    )
    return ConfigurationError(
        f"khive server {name!r} passes {option} in its args, which chooses the store a child "
        f"agent's khive server uses.{widening} A child's khive server takes its store from its "
        "actor's directory config. The one store an agent may choose is the one its profile "
        f"names in khive_injection.mcp_config; remove {option} from this server, or name the "
        "store there."
    )


def _attributed(
    name: Any,
    spec: Mapping[str, Any],
    actor: str,
    *,
    pass_actor_flag: bool,
    config: str | None = None,
) -> dict[str, Any]:
    """Copy khive server ``name`` with ``actor`` in its environment and, with
    ``pass_actor_flag``, in its arguments, behind ``--config <config>`` when given.

    The copy's environment keeps none of the names in ``STORE_SELECTING_ENV`` from the
    entry. Without ``pass_actor_flag``, any server-specific ``cwd`` is removed as well, so
    the server inherits the provider directory whose config qualified for flag omission.
    """
    existing = spec.get("env")
    env: dict[str, Any] = (
        {k: v for k, v in existing.items() if k not in STORE_SELECTING_ENV}
        if isinstance(existing, Mapping)
        else {}
    )
    env[KHIVE_ACTOR_ENV] = actor
    server = dict(spec)
    server["args"] = _actor_args(
        spec.get("args"), actor, name=name, pass_actor_flag=pass_actor_flag, config=config
    )
    server["env"] = env
    if not pass_actor_flag:
        server.pop("cwd", None)
    return server


def attribute_khive_servers(
    servers: Mapping[str, Any] | None,
    actor: str,
    *,
    cwd: str | os.PathLike[str] | None = None,
    keep_store_args: bool = False,
) -> dict[str, Any] | None:
    """Copy ``servers`` with each khive server's actor set to ``actor``.

    Returns None for None. Otherwise returns a new mapping in which every server
    whose ``command`` basename is ``kkernel`` gets new ``args`` and ``env``. Any
    actor or namespace option is removed from the args, the names in
    ``STORE_SELECTING_ENV`` are removed from the entry's own env (the environment
    the server inherits is not changed), and ``KHIVE_ACTOR`` carries ``actor``.

    When ``actor`` is the minted actor and the job directory holds its config
    (``minted_child_actor_config``), every khive server gets
    ``--config <that copy> --actor <actor>``, so no config in its working
    directory is read. A server that keeps its own ``--config`` or ``--db``
    under ``keep_store_args`` gets only ``--actor``.

    Otherwise, omit ``--actor <actor>`` only when both the process and the
    provider's ``cwd`` name the minted actor. The provider's directory defaults
    to the process directory. When the flag is omitted, each khive server's own
    ``cwd`` is removed too, so the server starts in the provider's directory,
    whose config decides its actor. A dropped ``--namespace`` option, and args
    that are not a list, are logged as a warning. Other entries are passed
    through.

    Raises:
        ConfigurationError: the args of a server whose command is ``kkernel`` pass
            ``--config`` or ``--db`` (or their ``=`` forms), which would choose its store, and
            ``keep_store_args`` is false. ``KhiveInjectionProvider`` passes
            ``keep_store_args=True`` only for the server an agent profile names in
            ``khive_injection.mcp_config``. The ``--config`` this function adds
            for the minted actor is not counted.
    """
    if servers is None:
        return None
    run_config = minted_child_actor_config()
    pinned = (
        run_config
        if run_config is not None and actor == os.environ.get(MINTED_CHILD_ACTOR_ENV)
        else None
    )
    if not keep_store_args:
        for name, spec in servers.items():
            option = (
                _store_selecting_arg(spec.get("args"), allowed_config=pinned)
                if is_khive_server(spec)
                else None
            )
            if option is not None:
                raise _store_args_refusal(name, option)
    pass_actor_flag = (
        pinned is not None
        or actor != minted_child_actor()
        or (cwd is not None and actor != minted_child_actor(cwd))
    )

    def _config_for(spec: Mapping[str, Any]) -> str | None:
        # A server that names its own store keeps it; only the actor is pinned there.
        if pinned is None or _store_selecting_arg(spec.get("args"), allowed_config=pinned):
            return None
        return pinned

    return {
        name: (
            _attributed(
                name, spec, actor, pass_actor_flag=pass_actor_flag, config=_config_for(spec)
            )
            if is_khive_server(spec)
            else spec
        )
        for name, spec in servers.items()
    }
