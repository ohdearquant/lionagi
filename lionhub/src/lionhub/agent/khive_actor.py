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

Every other khive server, including those of a child whose copy was refused
and of a child started by a server that keeps no copy, is started with
``--config <private copy> --actor <actor>`` as well. The private copy is the
config file the server would have read in its own working directory, copied
when the server is configured, before the child starts, into a 0700 directory
under the lionagi home (``private_khive_config``). That directory is outside every
root a sandboxed child may write, and Claude Code children are denied edits to
it. It is never removed, so a server a provider starts or restarts after the
configuring process has exited still finds its copy. A child running unsandboxed
as the same OS account can still rewrite a copy, as it can the job copy above;
the next server configured from the same config rewrites it back. ``--actor`` sets only the actor
id, and khive reads the namespaces an actor may see from the config file alone,
so without ``--config`` a child could widen them by editing the config in its
working directory before its server starts. The copy keeps every byte of that
file, so the namespaces, the database and the settings a running khive daemon
matches on stay what the server would have read. ``KHIVE_ACTOR`` carries the
same name for every worker in the run.

Both variables are inherited by every process the child starts. A nested
orchestrator started from a per-run child therefore resolves each of its
workers to the per-run actor rather than to ``agent:<profile>``: the
descendants of a per-run child act as that child. The check compares the
variable with the config the server wrote. It is a consistency check, not
authentication.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import stat
import tempfile
import threading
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
    "PRIVATE_CONFIG_DIRECTORY",
    "attribute_khive_servers",
    "child_khive_actor",
    "config_actor_id",
    "is_khive_server",
    "khive_requires_attribution",
    "minted_child_actor",
    "minted_child_actor_config",
    "private_config_directory",
    "private_khive_config",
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
# The other config files a khive server started without --config reads: the project file in its
# working directory and the user's own, under HOME.
_PROJECT_CONFIG = "khive.toml"
_REQUIRE_ATTRIBUTED = "require_attributed"
_ACTOR_HEADER = re.compile(r"^\[actor\]\s*(?:#.*)?$")
_TABLE_HEADER = re.compile(r"^\s*\[")
_REQUIRE_LINE = re.compile(r"^\s*require_attributed\s*=")
# The directory under the lionagi home that holds the private copies of khive configs.
PRIVATE_CONFIG_DIRECTORY = "khive-configs"
_private_lock = threading.Lock()
_PRIVATE_COPY_WARNING = 4096
# Keep only the current directory and the number of publications until its next count.
_private_copy_check: tuple[str, int] | None = None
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
    ``child_khive_actor(profile)``.
    """
    return minted_child_actor() or child_khive_actor(profile)


def _server_config_tiers(directory: str) -> list[str]:
    """The config files a khive server started in ``directory`` without ``--config`` reads.

    In khive's order; the server reads the first that exists. An inherited ``KHIVE_CONFIG`` is
    the only one when it is set. Otherwise ``<directory>/khive.toml``, then
    ``.khive/config.toml`` under the database's parent, then ``$HOME/.khive/config.toml``.
    An existing database anchors discovery at its real path. A database already in
    ``.khive`` uses that directory directly. With no ``KHIVE_DB`` or with ``:memory:``,
    the middle file is ``<directory>/.khive/config.toml``. Attribution removes these
    names from the server entry's own env, so the server inherits them from this process.
    """
    explicit = os.environ.get("KHIVE_CONFIG")
    if explicit:
        return [os.path.join(directory, explicit)]
    tiers = [os.path.join(directory, _PROJECT_CONFIG)]
    home = os.environ.get("HOME")
    database = os.environ.get("KHIVE_DB")
    if database and database != ":memory:":
        if database == "~" or database.startswith("~/"):
            database = (home if home is not None else ".") + database[1:]
        path = os.path.join(directory, database)
        # khive keeps the supplied path, including any links, if the database is absent.
        with contextlib.suppress(OSError):
            path = os.path.realpath(path, strict=True)
        parent = os.path.dirname(path)
        filename = "config.toml" if os.path.basename(parent) == ".khive" else ACTOR_CONFIG_PATH
        tiers.append(os.path.join(parent, filename))
    else:
        tiers.append(os.path.join(directory, ACTOR_CONFIG_PATH))
    if home:
        tiers.append(os.path.join(directory, home, ACTOR_CONFIG_PATH))
    return tiers


def _attribution_tiers(directory: str) -> list[str]:
    """Every config file a khive server started in ``directory`` without ``--config`` reads
    ``[actor].require_attributed`` from: khive sets it when any of them does."""
    tiers = _server_config_tiers(directory)
    own = os.path.join(directory, ACTOR_CONFIG_PATH)
    if not os.environ.get("KHIVE_CONFIG") and own not in tiers:
        tiers.insert(2, own)
    return tiers


def _read_config(path: str) -> tuple[str, dict[str, Any]]:
    """The text of the khive config at ``path`` and its parsed tables.

    Raises ConfigurationError when it is not a regular file, is larger than
    ``_MAX_CONFIG_COPY_BYTES``, or cannot be read, decoded or parsed.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise OSError("it is not a regular file")
            data = fh.read(_MAX_CONFIG_COPY_BYTES + 1)
        if len(data) > _MAX_CONFIG_COPY_BYTES:
            raise OSError(f"it is larger than {_MAX_CONFIG_COPY_BYTES} bytes")
        text = data.decode("utf-8")
        return text, _toml.loads(text)
    except (OSError, ValueError) as exc:
        raise ConfigurationError(
            f"the khive config {path!r}, which a child agent's khive server would read, cannot be "
            f"copied: {exc}"
        ) from exc


def _requires_attribution(parsed: Mapping[str, Any]) -> bool:
    table = parsed.get("actor")
    return isinstance(table, dict) and table.get(_REQUIRE_ATTRIBUTED) is True


def _with_required_attribution(parsed: Mapping[str, Any]) -> dict[str, Any]:
    table = parsed.get("actor")
    return {
        **parsed,
        "actor": {**(table if isinstance(table, dict) else {}), _REQUIRE_ATTRIBUTED: True},
    }


def _set_require_attributed(text: str, parsed: Mapping[str, Any], source: str | None) -> str:
    """``text`` with ``require_attributed = true`` in its one ``[actor]`` table.

    The key is set in place or added under the header, or a new ``[actor]`` table is appended to
    a file that has none. Raises ConfigurationError when the file writes its actor table in a form
    this cannot edit (dotted keys, an inline table, more than one header) or the edited text does
    not parse back to the same tables with only that key set.
    """
    lines = text.split("\n")
    headers = [i for i, line in enumerate(lines) if _ACTOR_HEADER.match(line)]
    edited: str | None = None
    if "actor" not in parsed and not headers:
        joint = "" if not text or text.endswith("\n") else "\n"
        edited = f"{text}{joint}\n[actor]\nrequire_attributed = true\n"
    elif len(headers) == 1:
        start = headers[0]
        end = next(
            (i for i in range(start + 1, len(lines)) if _TABLE_HEADER.match(lines[i])), len(lines)
        )
        found = [i for i in range(start + 1, end) if _REQUIRE_LINE.match(lines[i])]
        if len(found) == 1:
            lines[found[0]] = "require_attributed = true"
            edited = "\n".join(lines)
        elif not found:
            lines.insert(start + 1, "require_attributed = true")
            edited = "\n".join(lines)
    try:
        verified = edited is not None and _toml.loads(edited) == _with_required_attribution(parsed)
    except ValueError:
        verified = False
    if not verified:
        raise ConfigurationError(
            f"a khive config the server would read sets [actor].require_attributed, and the "
            f"actor table of {source!r} cannot be given that key in a copy; write that config's "
            "actor table as one [actor] header with its keys under it"
        )
    return edited


def khive_requires_attribution(
    directory: str | os.PathLike[str], *, already_read: str | None = None
) -> bool:
    """Whether a khive server started in ``directory`` without ``--config`` requires attribution.

    True when a file of ``_attribution_tiers(directory)`` that exists sets
    ``[actor].require_attributed = true``: khive sets it when any of them does. The file at
    ``already_read``, which the caller has read and judged itself, is not read again. The files
    are read in tier order and reading stops at the first that sets it.

    Raises:
        ConfigurationError: one of the other files, read before any that sets it, cannot be
            read or parsed.
    """
    directory = os.fspath(directory)
    skip = os.path.realpath(already_read) if already_read is not None else None
    return any(
        _requires_attribution(_read_config(path)[1])
        for path in _attribution_tiers(directory)
        if os.path.exists(path) and os.path.realpath(path) != skip
    )


def private_config_directory() -> str:
    """The path of the directory under the lionagi home that holds private khive configs.

    Only the path: nothing is created or checked. A child's sandbox refuses a writable root
    that holds it (``lionhub.tools._seatbelt``).

    Raises:
        LionagiHomeRelativeError: the lionagi home is a relative path.
    """
    from lionagi._paths import checked_lionagi_home

    return os.path.join(checked_lionagi_home("private khive configs"), PRIVATE_CONFIG_DIRECTORY)


def _private_directory() -> str:
    """The 0700 directory under the lionagi home that holds private configs, created on first use.

    Nothing removes it: a provider may start or restart a khive server after the process that
    wrote the server's copy has exited, and each copy is named by its digest, so one config
    keeps one file.

    Raises:
        ConfigurationError: the lionagi home is a relative path, or the directory cannot be
            created, or is a link, belongs to another user or is open to others.
    """
    path = private_config_directory()
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise ConfigurationError(
            f"the directory {path!r} for private khive configs cannot be created: {exc}"
        ) from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ConfigurationError(
            f"{path!r} is not a directory of this user's that only this user can open, so no "
            "private khive config is written there"
        )
    return path


def _private_copy_warning(directory: str, *, published: bool) -> int | None:
    """Under the writer lock, count on first use and at the next possible local crossing."""
    global _private_copy_check
    if _private_copy_check is not None and _private_copy_check[0] == directory:
        remaining = _private_copy_check[1]
        if not published or remaining == 0:  # Zero means we already warned.
            return None
        if remaining > 1:
            _private_copy_check = directory, remaining - 1
            return None
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(fd) as entries:
                count = sum(
                    1
                    for entry in entries
                    if re.fullmatch(r"[0-9a-f]{64}\.toml", entry.name)
                    and entry.is_file(follow_symlinks=False)
                )
        finally:
            os.close(fd)
    except (OSError, AttributeError, NotImplementedError):
        # An observation must never prevent a server from using its copy.
        return None
    _private_copy_check = directory, max(0, _PRIVATE_COPY_WARNING - count)
    return count if count >= _PRIVATE_COPY_WARNING else None


def _write_private(content: bytes, directory: str) -> str:
    """The path of a 0400 file holding ``content`` in ``directory``, named by its digest."""
    digest = hashlib.sha256(content).hexdigest()
    with _private_lock:
        path = os.path.join(directory, f"{digest}.toml")
        published = _pinned_bytes(path, digest) is None
        if published:
            tmp = None
            try:
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
                with os.fdopen(fd, "wb") as fh:
                    fh.write(content)
                os.chmod(tmp, 0o400)
                os.replace(tmp, path)
            except OSError as exc:
                if tmp is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                raise ConfigurationError(
                    f"the private khive config for a child agent's khive server could not be "
                    f"written: {exc}"
                ) from exc
        count = _private_copy_warning(directory, published=published)
    if count is not None:
        logger.warning(
            "Private khive config count is %d (warning threshold %d). "
            "Keep copies available for servers that may restart.",
            count,
            _PRIVATE_COPY_WARNING,
        )
    return path


def private_khive_config(directory: str | os.PathLike[str]) -> str:
    """A private copy of the khive config a server started in ``directory`` would read.

    The source is the first file of ``_server_config_tiers(directory)`` that exists, copied byte
    for byte behind one comment line. With none, the copy holds only that line, so a
    config a child writes in ``directory`` later is still not read. khive reads
    ``[actor].require_attributed`` from the ``--config`` file alone, so when the source does not
    set it and another file the server would read does, the copy sets it. The copy is a 0400
    file named by its SHA-256 digest, in the 0700 directory ``PRIVATE_CONFIG_DIRECTORY`` under
    the lionagi home, which is never removed; the same content is written once, and a copy whose
    bytes changed is written again. The server still starts in ``directory``: khive resolves a
    relative path the config declares against the server's working directory, not against the
    config file's, so the copy relies on that directory being unchanged.

    Raises:
        ConfigurationError: an inherited ``KHIVE_CONFIG`` names no file, a file the server would
            read cannot be read or parsed, its actor table cannot take ``require_attributed``,
            the copies' directory is unusable (see ``_private_directory``) or lies inside
            ``directory``.
    """
    directory = os.fspath(directory)
    copies = _private_directory()
    inside = os.path.realpath(directory)
    if os.path.commonpath([os.path.realpath(copies), inside]) == inside:
        raise ConfigurationError(
            f"the private khive configs are kept in {copies!r}, inside {directory!r}, the "
            "working directory of a child agent's khive server, where the child could change "
            "them; set LIONAGI_HOME outside it"
        )
    tiers = _server_config_tiers(directory)
    source = next((path for path in tiers if os.path.exists(path)), None)
    if source is None and os.environ.get("KHIVE_CONFIG"):
        raise ConfigurationError(
            f"KHIVE_CONFIG names {tiers[0]!r}, which does not exist, so a child agent's khive "
            "server has no config to start on"
        )
    text, parsed = _read_config(source) if source is not None else ("", {})
    expected: dict[str, Any] = dict(parsed)
    # The selected file can come after a file read only for attribution.
    required = any(
        _requires_attribution(parsed if path == source else _read_config(path)[1])
        for path in _attribution_tiers(directory)
        if path == source or os.path.exists(path)
    )
    if required and not _requires_attribution(parsed):
        text = _set_require_attributed(text, parsed, source)
        expected = _with_required_attribution(parsed)
    content = "# khive config for a child agent's khive server, copied by lionagi\n" + text
    try:
        same = _toml.loads(content) == expected
    except ValueError:
        same = False
    if not same:
        raise ConfigurationError(
            f"the private copy of {source!r} does not parse back to the same config"
        )
    return _write_private(content.encode("utf-8"), copies)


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
    config: str | None = None,
) -> list[Any]:
    """Copy a server's args without any actor or namespace option, then add ``--actor``.

    ``--actor`` goes right after a leading ``mcp`` subcommand, otherwise at the
    end. With ``config``, ``--config <config>`` goes in front of it, and any
    ``--config <config>`` already in the args is dropped first, so attributing
    an attributed entry again does not repeat it. Args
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
    config: str | None = None,
) -> dict[str, Any]:
    """Copy khive server ``name`` with ``actor`` in its environment and its arguments,
    behind ``--config <config>`` when given.

    The copy's environment keeps none of the names in ``STORE_SELECTING_ENV`` from the
    entry.
    """
    existing = spec.get("env")
    env: dict[str, Any] = (
        {k: v for k, v in existing.items() if k not in STORE_SELECTING_ENV}
        if isinstance(existing, Mapping)
        else {}
    )
    env[KHIVE_ACTOR_ENV] = actor
    server = dict(spec)
    server["args"] = _actor_args(spec.get("args"), actor, name=name, config=config)
    server["env"] = env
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

    Every khive server gets ``--config <file> --actor <actor>``, so no config in
    its working directory is read once it starts. When ``actor`` is the minted
    actor and the job directory holds its config (``minted_child_actor_config``),
    the file is that copy. Otherwise it is ``private_khive_config`` of the
    directory the server starts in: the entry's own ``cwd``, joined to ``cwd``
    when relative, else ``cwd``, the provider's directory, which defaults to
    the process directory. A server that keeps its own ``--config`` or ``--db``
    under ``keep_store_args`` gets only ``--actor``. A dropped ``--namespace``
    option, and args that are not a list, are logged as a warning. Other
    entries are passed through.

    Raises:
        ConfigurationError: the args of a server whose command is ``kkernel`` pass
            ``--config`` or ``--db`` (or their ``=`` forms), which would choose its store, and
            ``keep_store_args`` is false. ``KhiveInjectionProvider`` passes
            ``keep_store_args=True`` only for the server an agent profile names in
            ``khive_injection.mcp_config``. The ``--config`` this function adds is not
            counted. Also raised when ``private_khive_config`` cannot copy the config a
            server would read.
    """
    if servers is None:
        return None
    run_config = minted_child_actor_config()
    pinned = (
        run_config
        if run_config is not None and actor == os.environ.get(MINTED_CHILD_ACTOR_ENV)
        else None
    )
    base = os.fspath(cwd) if cwd is not None else os.getcwd()
    configs: dict[Any, str | None] = {}
    for name, spec in servers.items():
        if not is_khive_server(spec):
            continue
        config: str | None = pinned
        unreadable: ConfigurationError | None = None
        if config is None:
            own = spec.get("cwd")
            directory = (
                os.path.join(base, os.fspath(own))
                if isinstance(own, (str, os.PathLike)) and os.fspath(own)
                else base
            )
            try:
                config = private_khive_config(directory)
            except ConfigurationError as exc:
                unreadable = exc
        option = _store_selecting_arg(spec.get("args"), allowed_config=config)
        if option is not None:
            if not keep_store_args:
                raise _store_args_refusal(name, option)
            # A server that names its own store keeps it; only the actor is pinned there.
            config = None
        elif unreadable is not None:
            raise unreadable
        configs[name] = config
    return {
        name: (_attributed(name, spec, actor, config=configs[name]) if name in configs else spec)
        for name, spec in servers.items()
    }
