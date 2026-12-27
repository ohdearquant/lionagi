# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Sandbox policy for CLI children.

One list names the credential locations a child must not read, the toolchain caches it may
write, and the configuration a child must not edit. It is resolved from the global lionagi
settings file only and rendered into the settings Claude Code understands and into the permission
profile a Codex child runs under. Any malformed value
raises ``ConfigurationError`` so a child never starts unconfined because of a configuration
mistake. A refusal raised while the settings are resolved ends with
``CHILD_SANDBOX_SETTINGS_FIX``: those checks run whether the sandbox is on or off, so switching
it off would not lift them. Every other refusal raised here ends with the same sentence naming
the opt-out, ``CHILD_SANDBOX_OPT_OUT`` followed by the settings file lionagi reads.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from lionagi._errors import ConfigurationError

__all__ = (
    "CHILD_SANDBOX_OPT_OUT",
    "CHILD_SANDBOX_SETTINGS_FIX",
    "CLAUDE_CLI_FLOOR",
    "DEFAULT_ALLOW_WRITE",
    "DEFAULT_DENY_EDIT",
    "DEFAULT_DENY_READ",
    "PROJECT_CONFIG_NAMES",
    "ChildSandboxPolicy",
    "admit_claude_read_roots",
    "agy_keychain_allowed",
    "bind_launch_profile",
    "bind_resumed_profile",
    "check_claude_cli_floor",
    "check_sandbox_backend",
    "claude_settings_argument",
    "claude_settings_for",
    "configured_deny_read",
    "credential_deny_read",
    "default_allow_write",
    "effective_policy",
    "lionagi_home_config_paths",
    "policy_from_dict",
    "profile_deny_read",
    "profile_deny_read_for",
    "profile_deny_read_refusal",
    "profile_read_roots",
    "profile_read_roots_refusal",
    "profile_read_only_refusal",
    "read_roots_refusal",
    "hold_no_access",
    "refuse_unheld_read_only",
    "refuse_unheld_read_roots",
    "resolve_child_sandbox",
    "run_state_paths",
    "single_tenant_uid_declared",
    "warn_project_child_sandbox",
    "with_profile_deny_read",
)

logger = logging.getLogger(__name__)

#: Oldest Claude Code release whose sandbox honours ``filesystem.denyRead``. Older releases
#: ignore unknown settings keys and would run the child unconfined.
CLAUDE_CLI_FLOOR: tuple[int, int, int] = (2, 1, 323)

#: The closing sentence of every refusal, the key and the one-line opt-out, up to the user
#: settings file it names, which is resolved when the refusal is raised and follows it.
CHILD_SANDBOX_OPT_OUT = (
    "To run Claude Code children without the sandbox, set "
    "`child_sandbox: {enabled: false}` in the lionagi settings file"
)

#: The closing sentence of a refusal raised while the settings are resolved. Those checks run
#: whether the sandbox is on or off, so the opt-out would not lift them.
CHILD_SANDBOX_SETTINGS_FIX = (
    "Switching the sandbox off does not lift this refusal: the settings are checked on every "
    "launch, so correct the value or file named above."
)

#: Generic credential locations and local stores a child may not read. Entries are ``~/`` or
#: absolute paths; a file entry names one file and a directory entry names the whole directory.
#: How a ``light`` worker is confined, this list included, is described under "Agent caps and
#: workload" in docs/cli-reference.md.
DEFAULT_DENY_READ: tuple[str, ...] = (
    "~/.ssh",
    "~/.gnupg",
    "~/.netrc",
    "~/.git-credentials",
    "~/.config/gh",
    "~/.config/hub",
    "~/.aws",
    "~/.config/gcloud",
    "~/.azure",
    "~/.kube/config",
    "~/.docker/config.json",
    "~/.npmrc",
    "~/.pypirc",
    "~/.config/pip/pip.conf",
    "~/.cargo/credentials.toml",
    "~/.cargo/credentials",
    "~/.gem/credentials",
    "~/.m2/settings.xml",
    "~/.gradle/gradle.properties",
    "~/.terraform.d/credentials.tfrc.json",
    "~/.fly",
    "~/.config/stripe",
    "~/.config/rclone",
    "~/.pgpass",
    "~/.my.cnf",
    "~/.secrets",
    # The default Codex home as a whole: its config.toml can hold provider keys and MCP server
    # env values besides the sign-in. Its auth.json stays listed on its own, so an exemption for
    # the directory alone still leaves the sign-in denied.
    "~/.codex",
    "~/.codex/auth.json",
    "~/.claude/.credentials.json",
    "~/.claude.json",
    "~/.claude/settings.json",
    "~/.claude/settings.local.json",
    "~/.gemini/oauth_creds.json",
    "~/.config/github-copilot",
    "~/.copilot",
    "~/.zsh_history",
    "~/.bash_history",
    "~/.python_history",
    # khive's default home: its stores, server socket and configuration. A child reaches khive
    # through the server it is handed, which runs outside the sandbox. The path is fixed: lionagi
    # does not look up a khive home moved elsewhere, so such a home is added with the
    # ``child_sandbox`` key's ``deny_read`` list.
    "~/.khive",
)

#: Toolchain caches a sandboxed child may write besides its working directory.
DEFAULT_ALLOW_WRITE: tuple[str, ...] = (
    "~/.cache/uv",
    "~/.cargo/registry",
    "~/.cargo/git",
    "~/.npm",
    "~/.cache/pip",
    "~/Library/Caches/pip",
)

#: Configuration a child may not change with its file tools: the files that decide how the next
#: child is launched and confined, and what Claude Code loads into every session. The sandbox's
#: write limit covers Bash only, so these are denied to the Edit and Write tools by permission
#: rules. ``~/.claude.json`` holds Claude Code's user-scope MCP servers, which run outside the
#: sandbox. It and the two user settings files are also in ``DEFAULT_DENY_READ``, but their entries
#: here are not redundant: a profile exempted from reading one drops it from ``deny_read``, and
#: this list is what keeps it denied to the file tools then. Every other ``deny_read`` entry, one
#: a profile is exempted from reading included, and every ``extends`` file is denied the same way.
DEFAULT_DENY_EDIT: tuple[str, ...] = (
    "~/.lionagi/settings.yaml",
    "~/.lionagi/agents",
    "~/.claude.json",
    "~/.claude/settings.json",
    "~/.claude/settings.local.json",
    "~/.claude/CLAUDE.md",
    "~/.claude/hooks",
    "~/.claude/plugins",
    "~/.claude/agents",
    "~/.claude/skills",
    "~/.claude/commands",
    "~/.claude/projects/*/memory",
)

#: Configuration Claude Code and lionagi load from a working directory, its parents or the git
#: root: project settings, hooks, commands, agents and skills under ``.claude``, project MCP
#: servers, memory files, lionagi's project settings, agent profiles and playbooks, which
#: are searched before the global ones, the per-run actor config that sets a child's identity
#: and namespace scope, and the dotenv files lionagi's settings load from the working directory
#: over the user-wide one (``lionagi.config.AppSettings``). A child can write its own working
#: directory and any project directory it is handed, so the file tools are denied these names
#: at every depth. The next child launched there cannot be handed configuration this one wrote.
PROJECT_CONFIG_NAMES: tuple[str, ...] = (
    ".claude",
    ".mcp.json",
    "CLAUDE.md",
    "CLAUDE.local.md",
    ".lionagi/settings.yaml",
    ".lionagi/agents",
    ".lionagi/playbooks",
    ".khive/config.toml",
    ".env",
    ".env.local",
    ".secrets.env",
)

#: Programs Claude Code's sandbox needs on Linux and WSL2.
_LINUX_BACKEND_PROGRAMS: tuple[str, ...] = ("bwrap", "socat")

# ``enabled``, ``agy_keychain`` and ``single_tenant_uid`` are read from the global settings block
# only: an ``extends`` file holds the layer keys, and a ``profiles`` entry holds ``allow_read``,
# so either refuses them. ``agy_keychain`` does nothing and is accepted until it is removed.
_ROOT_KEYS = frozenset(
    {
        "enabled",
        "agy_keychain",
        "single_tenant_uid",
        "deny_read",
        "allow_write",
        "deny_edit",
        "profiles",
        "extends",
    }
)
_LAYER_KEYS = frozenset({"deny_read", "allow_write", "deny_edit", "profiles"})

#: Project settings files already warned about, so each is reported once per process.
_warned_project_files: set[str] = set()


def _settings_file() -> Path:
    """The user settings file lionagi reads, for a message that names it."""
    from lionagi.settings import user_settings_path

    return user_settings_path(check=False)


class _OptOutRefusalError(ConfigurationError):
    """A refusal whose text ends with the opt-out sentence.

    ``reason`` is the text before that sentence, so ``resolve_child_sandbox`` replaces the
    sentence from this field rather than by searching the rendered message.
    """

    __slots__ = ()
    reason: str


def _refusal(message: str) -> ConfigurationError:
    """A ``ConfigurationError`` whose text ends with the one-sentence opt-out."""
    reason = message.rstrip().rstrip(".;:")
    refusal = _OptOutRefusalError(f"{reason}. {CHILD_SANDBOX_OPT_OUT}, {_settings_file()}.")
    refusal.reason = reason
    return refusal


def _home_directories(env: Any = None) -> set[str]:
    """Every directory that is this account's home, resolved: this process's ``HOME``, the
    child's ``HOME`` when ``env`` carries one, and the account's home in the password
    database. The last one stays the real home when a parent was started with ``HOME``
    pointing somewhere else, as a harness, a scheduled job or a scratch-home test does.
    """
    homes = {os.path.realpath(os.path.expanduser("~"))}
    child_home = env.get("HOME") if hasattr(env, "get") else None
    if isinstance(child_home, str) and child_home:
        homes.add(os.path.realpath(os.path.expanduser(child_home)))
    try:
        import pwd

        account_home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError, AttributeError):
        account_home = None
    if account_home:
        homes.add(os.path.realpath(account_home))
    return homes


def _reaches_home(path: str | Path, env: Any = None) -> bool:
    """Whether ``path`` is the home directory or an ancestor of it.

    The homes are those of ``_home_directories``. A path that exists is compared by identity
    (device and inode) with each home and each of its ancestors, since a spelling is not an
    identity: on a case-insensitive volume ``/users/u`` is the home ``/Users/u`` and
    ``realpath`` keeps the case it was given. The spelling comparison, after ``~`` expansion
    and link resolution, covers a path that does not exist yet.
    """
    homes = _home_directories(env)
    identities: set[tuple[int, int]] = set()
    for home in homes:
        for directory in (home, *map(str, Path(home).parents)):
            try:
                found = os.stat(directory)
            except OSError:
                continue
            identities.add((found.st_dev, found.st_ino))
    real = os.path.realpath(os.path.expanduser(os.fspath(path)))
    try:
        found = os.stat(real)
        if (found.st_dev, found.st_ino) in identities:
            return True
    except OSError:
        pass
    return any(real == home or home.startswith(real.rstrip(os.sep) + os.sep) for home in homes)


def _refuse_a_home_workspace(
    workspace: str | Path, env: Any = None, *, enabled: bool | None = None
) -> None:
    """Refuse a child whose working directory is the home directory or an ancestor of it.

    The working directory is writable to a confined child by construction, so a workspace at
    the home directory, ``/Users`` or ``/`` makes the whole home writable: the same outcome as
    no sandbox. Applied while the child sandbox is enabled; ``enabled`` is the caller's already
    resolved switch, and ``None`` resolves the global one.
    """
    if enabled is None:
        enabled = resolve_child_sandbox(None).enabled
    if enabled and _reaches_home(workspace, env):
        raise _refusal(
            f"child_sandbox: the working directory {os.fspath(workspace)!r} is the home "
            "directory or an ancestor of it, which would make the whole home writable to the "
            "child; start the agent from a project directory"
        )


def _output_dir_root(value: str | Path) -> str:
    """A written graph node's output directory, resolved, as one more write root for its child.

    The directory lies outside the child's working directory (ADR-0069 Amendment 6 H6), so a
    launch adds it to the writable roots of the child's sandbox, and for Claude Code to the
    roots its file-tool hook allows too. A path that does not exist, is a symbolic link or is
    not a directory is refused: the sandbox would grant writes wherever it points. The root
    widens the child past what the host settings allow, so it is taken only from below the
    directory of the run this process records under, the owner of the run's scratch directory
    too, or from below the artifact root this process allocated for that run, which ``--save``
    puts outside the run's directory; anywhere else, or with no run, it is refused. A run id
    inherited from a parent brings no artifact root, so such a run keeps the first rule only.
    A process records under one run at a time: once it allocates a second run, the first run's
    directory and artifact root are refused.
    """
    from lionhub.orchestration import runs

    path = os.path.abspath(os.path.expanduser(os.fspath(value)))
    if os.path.islink(path) or not os.path.isdir(path):
        raise ConfigurationError(
            f"the node's output directory {path} does not exist, is a symbolic link or is not a "
            "directory; the child is not started"
        )
    resolved = os.path.realpath(path)
    run_id = runs.active_run_id()
    run_dir = os.path.realpath(runs.RUNS_ROOT / run_id) if run_id else None
    # Resolved when it was allocated, so a link put in its path since then is not followed.
    allocated = runs._ALLOCATED_ARTIFACT_ROOT
    artifact_root = os.fspath(allocated) if allocated is not None else None
    roots = [root for root in (run_dir, artifact_root) if root is not None]
    if not any(_lies_under(resolved, root) for root in roots):
        if run_dir is None:
            where = "a run's directory: no run is active"
        elif artifact_root is None:
            where = f"this run's directory {run_dir}"
        else:
            where = f"this run's directory {run_dir} or its artifact root {artifact_root}"
        raise ConfigurationError(
            f"the node's output directory {resolved} is not inside {where}; the child is not "
            "started"
        )
    return resolved


@dataclass(frozen=True)
class ChildSandboxPolicy:
    """Resolved sandbox policy: whether it applies, what stays unreadable, what stays writable,
    and what the file tools may not change.

    ``deny_edit`` adds to the rules every policy renders: ``DEFAULT_DENY_EDIT`` and the
    ``deny_read`` entries are denied to the file tools whatever it holds. ``profile`` is the
    agent profile the policy was resolved for, so a later launch from a stored policy for that
    same profile can resolve it again for it (``effective_policy``).
    """

    enabled: bool
    deny_read: tuple[str, ...]
    allow_write: tuple[str, ...]
    deny_edit: tuple[str, ...] = ()
    profile: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Plain-dict form that survives endpoint kwargs, clones and resumes."""
        return {
            "enabled": self.enabled,
            "deny_read": list(self.deny_read),
            "allow_write": list(self.allow_write),
            "deny_edit": list(self.deny_edit),
            "profile": self.profile,
        }


def default_allow_write() -> tuple[str, ...]:
    """``DEFAULT_ALLOW_WRITE`` plus ``$UV_CACHE_DIR`` when it names an absolute or ``~/`` path."""
    extra = []
    uv_dir = os.environ.get("UV_CACHE_DIR", "").strip().rstrip("/")
    if uv_dir.startswith(("~/", "/")):
        extra.append(uv_dir)
    return tuple(dict.fromkeys([*extra, *DEFAULT_ALLOW_WRITE]))


def run_state_paths() -> tuple[str, ...]:
    """The run files a later process reads back to rebuild an agent, under ``LIONAGI_HOME``.

    A resumed branch takes its model, and the sandbox policy stored with it, from these files,
    so a child that rewrote them could hand a later run a policy of its choosing. The copy of a
    named MCP config is among them for the same reason: a resume hands its servers to the next
    run. So is the server snapshot the MCP server writes for a submitted job, which an agent
    resume reads through the branch record and a flow resume through its checkpoint. So are the
    private khive configs a child's khive servers start on, which a server started or restarted
    later in the run reads again. A run's ``artifacts`` directory, where flow and fanout workers
    run, is not among them.

    Raises:
        LionagiHomeRelativeError: ``LIONAGI_HOME`` is a relative path, so the files would be
            named relative to the working directory.
    """
    from lionagi._paths import checked_lionagi_home
    from lionhub.agent.khive_actor import PRIVATE_CONFIG_DIRECTORY

    home = str(checked_lionagi_home("the run files"))
    return (
        f"{home}/{PRIVATE_CONFIG_DIRECTORY}",
        *(
            f"{home}/runs/*/{name}"
            for name in ("run.json", "checkpoint.json", "branches", "stream", "mcp-config.json")
        ),
        f"{home}/mcp/jobs/*/mcp-servers.json",
        f"{home}/logs/agents",
        f"{home}/last_branch.json",
    )


# Configuration under ``LIONAGI_HOME`` that later runs load: files, then directories.
_HOME_CONFIG_FILES = (
    # The user settings file, which configures this sandbox for every later launch.
    "settings.yaml",
    "operator_hooks.json",
    "operator_hooks.settings.json",
    "operator_mcp.json",
    "operator_house_rules.md",
    "mcp_servers.json",
    ".mcp.json",
)
_HOME_CONFIG_DIRS = ("hooks", "playbooks", "skills")


# More links than this in one chain is treated as a loop, as the operating system does.
_MAX_LINK_HOPS = 40


def _directory_links_on(directory: str) -> list[str]:
    """Each link met while ``directory`` is resolved one component at a time, as the kernel does.

    A link is named in the real directory that holds it, and the links on the way to its target
    are named too. A ``..`` is taken from the real directory reached so far.
    """
    found: dict[str, None] = {}

    def walk(path: str, depth: int) -> None:
        current = os.sep
        for part in Path(path).parts[1:]:
            if part == "..":
                current = os.path.dirname(current)
                continue
            candidate = os.path.join(current, part)
            if os.path.islink(candidate) and candidate not in found and depth < _MAX_LINK_HOPS:
                found[candidate] = None
                try:
                    walk(os.path.join(current, os.readlink(candidate)), depth + 1)
                except OSError:
                    pass
            current = os.path.realpath(candidate)

    walk(directory if os.path.isabs(directory) else os.path.join(os.getcwd(), directory), 0)
    return list(found)


def _link_chain(
    path: str, known: dict[str, list[str]] | None = None
) -> tuple[list[str], list[str]]:
    """The hops ``_link_hops`` names for ``path``, and the directory links on the way to each.

    The directory links are those met in the directory part of ``path`` and of each hop as the
    link that leads to it spells it, so a link a hop is reached through is found even though the
    hop itself is named in its real directory.

    ``known`` keeps the directory links found for each directory, by the directory as written,
    so a caller that follows many paths reads each directory's way only once.
    """

    def links_on(directory: str) -> list[str]:
        if known is None:
            return _directory_links_on(directory)
        if directory not in known:
            known[directory] = _directory_links_on(directory)
        return list(known[directory])

    hops: list[str] = []
    expanded = os.path.expanduser(path)
    while len(expanded) > 1 and expanded.endswith(("/", "/.")):
        expanded = expanded[:-1] if expanded.endswith("/") else expanded[:-2]
    parent, name = os.path.split(expanded)
    directories = links_on(parent or os.curdir)
    if name in ("", ".", ".."):
        current = os.path.realpath(expanded)
    else:
        current = os.path.join(os.path.realpath(parent or os.curdir), name)
    if os.path.islink(current):
        hops.append(current)
    for _ in range(_MAX_LINK_HOPS):
        if not os.path.islink(current):
            break
        try:
            target = os.readlink(current)
        except OSError:
            break
        parent = os.path.realpath(os.path.dirname(current))
        nxt = os.path.join(parent, target)
        directories += links_on(os.path.dirname(nxt))
        name = os.path.basename(nxt)
        if name in ("", ".", ".."):
            nxt = os.path.realpath(nxt)
        else:
            nxt = os.path.join(os.path.realpath(os.path.dirname(nxt)), name)
        if nxt in hops:
            break
        hops.append(nxt)
        current = nxt
    try:
        hops.append(str(Path(path).expanduser().resolve()))
    except (OSError, RuntimeError):
        pass
    return list(dict.fromkeys(hops)), list(dict.fromkeys(directories))


def _link_hops(path: str) -> list[str]:
    """Each link the last component of ``path`` leads through, then the path it resolves to.

    The walk starts in the real directory holding the last component, so a ``..`` is taken
    where a preceding link leads, as it is when the file is read, and the last component is
    named there when it is a link. Each later hop is named, not only the last, because
    replacing any link in a chain redirects what the first one loads. A link that is a
    directory component of the path or of a hop is not among these names, because each of them
    becomes a denial of the path and of everything under it; ``_link_chain`` reports those
    links separately, and ``claude_settings_for`` denies each one the child could replace by its
    entry alone. Resolution is not strict, so a link whose target is missing still names that
    target.
    """
    return _link_chain(path)[0]


def _written_form(path: str) -> str:
    """``path`` as written, with repeated slashes and a trailing slash removed."""
    return re.sub(r"/{2,}", "/", path).rstrip("/")


def _written_and_resolved(path: str) -> list[str]:
    """``path`` as written, then every link it passes through and the path it resolves to."""
    return list(dict.fromkeys([_written_form(path), *_link_hops(path)]))


def _links_under(root: str) -> list[str]:
    """Each link in the tree at ``root``, linked directories followed.

    The tree is read top down, each directory's subdirectories before its files, in the order
    ``os.walk`` reads it, and a directory already read under another name is not read again. A
    directory that cannot be listed is passed over, as ``os.walk`` passes it over. Whether an
    entry is a link is read from its directory's listing, so a file costs no call of its own.
    """
    links: list[str] = []
    seen: set[str] = set()
    pending = [root]
    while pending:
        dirpath = pending.pop()
        real = os.path.realpath(dirpath)
        if real in seen:
            continue
        try:
            with os.scandir(dirpath) as listing:
                entries = list(listing)
        except OSError:
            continue
        seen.add(real)
        dirs: list[os.DirEntry[str]] = []
        files: list[os.DirEntry[str]] = []
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            (dirs if is_dir else files).append(entry)
        for entry in (*dirs, *files):
            try:
                if entry.is_symlink():
                    links.append(entry.path)
            except OSError:
                pass
        pending.extend(entry.path for entry in reversed(dirs))
    return links


def lionagi_home_config_paths() -> tuple[str, ...]:
    """Configuration under ``LIONAGI_HOME`` that later runs load outside the sandbox.

    Studio's hook library and operator hooks become the Claude Code hooks of later operator
    turns, the MCP server registry, the ``.mcp.json`` synced from it and the operator's own MCP
    configuration start MCP servers, the operator's house rules are loaded into its later turns,
    and playbooks and skills are loaded into later runs. A child that rewrote any of them could
    steer or run code outside its sandbox the next time they are read.

    Each entry is named as written and as the path it resolves to, and every link inside the
    hook, playbook and skill directories is named by its target too, so a child cannot rewrite
    loaded configuration through a link target. A link whose target is missing names that target,
    so the child cannot create it either.

    Raises:
        LionagiHomeRelativeError: ``LIONAGI_HOME`` is a relative path, so the entries would be
            named relative to the working directory.
    """
    return _lionagi_home_config()[0]


def _lionagi_home_config() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The configuration ``lionagi_home_config_paths`` names, and each directory link on the way
    to it.

    Replacing such a directory link redirects what a later run loads as surely as replacing the
    file it leads to. Each is named in the real directory that holds it. Both come from one
    reading of the lionagi home: the hook, playbook and skill directories are walked once, and
    the way to a directory is read once for all the links it holds.

    Raises:
        LionagiHomeRelativeError: ``LIONAGI_HOME`` is a relative path.
    """
    from lionagi._paths import checked_lionagi_home
    from lionagi.settings import user_settings_path

    home = str(checked_lionagi_home("the configuration later runs load"))
    known: dict[str, list[str]] = {}
    paths: list[str] = []
    links: list[str] = []

    def follow(path: str) -> list[str]:
        hops, directories = _link_chain(path, known)
        links.extend(directories)
        return hops

    def written_and_resolved(path: str) -> None:
        paths.extend([_written_form(path), *follow(path)])

    for name in (*_HOME_CONFIG_FILES, *_HOME_CONFIG_DIRS):
        written = f"{home}/{name}"
        written_and_resolved(written)
        if name in _HOME_CONFIG_DIRS and os.path.isdir(written):
            for entry in _links_under(written):
                paths.extend(follow(entry))
    # The settings file is read from LIONAGI_HOME as the environment names it when the file
    # is read, and a child inherits that environment, which can differ from the home fixed
    # when lionagi was imported. The file that would be read now is named as well.
    written_and_resolved(str(user_settings_path(check=False)))
    return tuple(dict.fromkeys(paths)), tuple(dict.fromkeys(links))


def _within(path: str, root: str) -> bool:
    """Whether ``path`` is ``root`` or lies under it.

    Both arguments must be real absolute paths: ``os.path.commonpath`` raises on a mix of
    absolute and relative paths, and an unresolved link would compare by its name.
    """
    return os.path.commonpath([path, root]) == root


def _directory_links_to_deny(
    links: tuple[str, ...], workspace: str | Path | None, allow_write: tuple[str, ...]
) -> list[str]:
    """Of ``links``, the directory links on the way to the lionagi home configuration
    (``_lionagi_home_config``), those a child could replace.

    A link is listed only when the child may write the directory holding it: the working
    directory ``workspace`` or an ``allow_write`` root. Elsewhere the file-tool scope hook and
    the sandbox's write limit already refuse to replace it, and denying it would make its
    target read-only for nothing.

    A link whose target is, or holds, the working directory, a writable root or the home
    directory cannot be denied: that would make the directory read-only to the child. The child
    could still replace such a link, so the launch is refused with an error that names the link
    and its target.
    """
    roots = [os.path.realpath(os.path.expanduser(str(path))) for path in allow_write]
    if workspace is not None:
        roots.insert(0, os.path.realpath(os.path.expanduser(str(workspace))))
    home = os.path.realpath(os.path.expanduser("~"))
    listed: list[str] = []
    for link in links:
        parent = os.path.realpath(os.path.dirname(link))
        if not any(_within(parent, root) for root in roots):
            continue
        target = os.path.realpath(link)
        if any(_within(root, target) for root in (*roots, home)):
            raise _refusal(
                f"child_sandbox: the directory link {link} leads to {target}, which is or holds "
                "the working directory, a writable directory or the home directory. The link is "
                "on the way to configuration later runs load from the lionagi home, and a "
                "sandboxed child could replace it, while denying it would make that directory "
                "read-only to the child, so the child is not started. Move the link out of the "
                "working directory and the writable directories, or point it at a directory "
                "that holds none of them"
            )
        listed.append(link)
    return listed


def _lionagi_home_credentials() -> tuple[str, ...]:
    """Credential files lionagi itself reads from its home: the user-wide ``.env`` under
    ``LIONAGI_HOME``, and the one under ``~/.lionagi`` when the run uses another home."""
    from lionagi._paths import checked_lionagi_home
    from lionhub.agent.subscription_accounts import _usual_lionagi_home

    homes = (checked_lionagi_home("lionagi's own .env"), _usual_lionagi_home())
    # Written the way a user writes it in ``allow_read`` when it sits under the home.
    return tuple(dict.fromkeys(_home_relative(str(home / ".env")) for home in homes))


def _subscription_account_credentials() -> tuple[str, ...]:
    """The sign-ins the subscription accounts directories keep or name: their token files, the
    ``.env`` files their rows read and their Codex homes, each whole
    (``lionhub.agent.subscription_accounts.credential_paths``).

    Each is named as written and by every link it passes through to the path it resolves to,
    so a home or file named through a symlink is denied at its target too."""
    from lionhub.agent.subscription_accounts import SubscriptionAccountError, credential_paths

    try:
        listed = credential_paths()
    except SubscriptionAccountError as exc:
        raise ConfigurationError(
            f"the subscription accounts cannot be read, so their sign-ins cannot be made "
            f"unreadable to the child: {exc}"
        ) from None
    home = Path.home()
    named: list[str] = []
    for written in listed:
        for path in _written_and_resolved(written):
            try:
                # Written the way a user writes it in ``allow_read`` when it sits under the home.
                named.append(f"~/{Path(path).relative_to(home).as_posix()}")
            except ValueError:
                named.append(path)
    return tuple(dict.fromkeys(named))


def _daemon_socket_directory() -> tuple[str, ...]:
    """The private directory holding the Studio daemon's same-user reconnect socket
    (``lionhub.serve.daemon.reconnect.default_socket_path``), beside the daemon's store, and the
    one under ``~/.lionagi``, where a daemon started with the usual home keeps its own.

    A connection there is answered with a pairing code and the daemon's key for this start, so
    no child may reach it. The directory holds nothing else, and naming it whole covers the
    socket however often the daemon recreates it."""
    from lionhub.agent.subscription_accounts import _usual_lionagi_home
    from lionhub.serve.daemon.reconnect import default_socket_path

    sockets = (default_socket_path(), default_socket_path(_usual_lionagi_home()))
    # Written the way a user writes it in ``allow_read`` when it sits under the home.
    return tuple(dict.fromkeys(_home_relative(str(path.parent)) for path in sockets))


def _daemon_token_file() -> tuple[str, ...]:
    """The file ``LIONAGI_STUDIO_AUTH_TOKEN_FILE`` names, from which the Studio daemon reads its
    bearer (``lionhub.serve.daemon.credential``), when the variable is set.

    Named as written and by every link it passes through to the path it resolves to."""
    from lionhub.serve.daemon.credential import daemon_token_file

    path = daemon_token_file()
    if path is None:
        return ()
    home = Path.home()
    named: list[str] = []
    for written in _written_and_resolved(path):
        try:
            # Written the way a user writes it in ``allow_read`` when it sits under the home.
            named.append(f"~/{Path(written).relative_to(home).as_posix()}")
        except ValueError:
            named.append(written)
    return tuple(dict.fromkeys(named))


def credential_deny_read() -> tuple[str, ...]:
    """Every credential location and local store a child of any engine may not read.

    ``DEFAULT_DENY_READ``, lionagi's own ``.env`` under ``LIONAGI_HOME``, every sign-in the
    subscription accounts directory keeps or names, the directory of the Studio daemon's
    reconnect socket, and the file the Studio daemon reads its bearer from when one is named. The
    ``.env``, the sign-ins and the socket directory of ``~/.lionagi`` are listed too when the run
    uses another home or accounts directory. The Claude Code policy starts from it, and the Seatbelt policies lionagi
    builds itself (the API write set, the gemini-cli process) take it whole through
    ``configured_deny_read``, so no list can drop an entry the others deny.

    Raises:
        ConfigurationError: the directory setting, the accounts file or one of its rows cannot
            be read, so the sign-ins cannot be named; the launch is refused rather than run with
            them readable. The text carries no opt-out: turning the Claude Code child sandbox off
            does not lift this refusal for the policies lionagi builds itself.
    """
    return tuple(
        dict.fromkeys(
            (
                *DEFAULT_DENY_READ,
                *_lionagi_home_credentials(),
                *_subscription_account_credentials(),
                *_daemon_socket_directory(),
                *_daemon_token_file(),
            )
        )
    )


def configured_deny_read() -> tuple[str, ...]:
    """The unreadable list for the Seatbelt policies lionagi builds itself.

    ``credential_deny_read()`` plus every ``deny_read`` entry of the global ``child_sandbox``
    block and of its ``extends`` files, with no profile's ``allow_read`` exemption applied: the
    list a Claude Code child launched without a profile is denied. The API write set and the
    gemini-cli process take it whole, so an entry the user adds to the settings reaches them as it
    reaches a Claude Code child. ``enabled: false`` turns off the Claude Code sandbox only and does
    not shorten this list.

    Raises:
        ConfigurationError: the global settings, an ``extends`` file, the accounts file or one of
            its rows cannot be read, or the block is malformed; the launch is refused. The text
            ends with ``CHILD_SANDBOX_SETTINGS_FIX`` and carries no opt-out, since turning the
            Claude Code child sandbox off does not lift this refusal.
    """
    return resolve_child_sandbox(None).deny_read


def _lies_under(path: str, entry: str) -> bool:
    """Whether ``path`` lies inside the directory ``entry`` names, both as written with ``~``."""
    inner = os.path.normpath(os.path.expanduser(path))
    outer = os.path.normpath(os.path.expanduser(entry))
    return inner != outer and inner.startswith(outer.rstrip(os.sep) + os.sep)


def _denied_spellings(entry: str) -> list[str]:
    """``entry`` as written, then every link it passes through and the path it resolves to,
    each written with ``~`` under the home directory, as the sign-ins of the subscription
    accounts are named."""
    return list(dict.fromkeys(_home_relative(path) for path in _written_and_resolved(entry)))


def _same_location(first: str, second: str) -> bool:
    """Whether two entries name one location: the same spelling, the same resolved path, or,
    when both exist, the same file, as two spellings that differ in case do on a
    case-insensitive volume."""
    if first == second:
        return True
    left, right = (os.path.realpath(os.path.expanduser(path)) for path in (first, second))
    if left == right:
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _resolves_under(path: str, entry: str) -> bool:
    """Whether ``path`` lies inside the directory ``entry`` names, compared where both resolve.

    Besides the resolved spellings, each existing directory above ``path`` is compared with
    ``entry`` as a file, so a spelling in another case on a case-insensitive volume is inside
    the entry it names.
    """
    inner = os.path.realpath(os.path.expanduser(path))
    outer = os.path.realpath(os.path.expanduser(entry))
    if inner != outer and inner.startswith(outer.rstrip(os.sep) + os.sep):
        return True
    try:
        target = os.stat(outer)
    except OSError:
        return False
    parent = os.path.dirname(inner)
    while parent != os.path.dirname(parent):
        try:
            if os.path.samestat(os.stat(parent), target):
                return True
        except OSError:
            pass
        parent = os.path.dirname(parent)
    return False


def _profile_file_is_global(profile: str) -> bool:
    """Whether ``profile`` resolves to a file in the user's ``~/.lionagi/agents``.

    The directories are searched the way ``load_agent_profile`` searches them, project ones
    first, so a project that declares the same name shadows the global file and this returns
    False. A plugin profile, a name no directory declares and an ambiguous name all return False.
    """
    from lionagi._paths import _resolve_profile_path, find_lionagi_dirs, is_user_lionagi_dir

    for directory in find_lionagi_dirs():
        try:
            path = _resolve_profile_path(directory / "agents", profile)
        except (OSError, ValueError):
            return False
        if path is not None:
            return is_user_lionagi_dir(directory)
    return False


def _path_list(label: str, value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
        raise _refusal(f"child_sandbox: {label} must be a list of non-empty strings")
    paths = []
    for raw in value:
        # Repeated slashes collapse, so ``//x`` and ``/x`` name one path and render one rule.
        path = re.sub(r"/{2,}", "/", raw.strip()).rstrip("/")
        if not path.startswith(("~/", "/")):
            raise _refusal(
                f"child_sandbox: {label} entry {raw!r} must be an absolute path or start with '~/'"
            )
        if any(part in {".", ".."} for part in path.split("/")):
            raise _refusal(f"child_sandbox: {label} entry {raw!r} must not contain '.' or '..'")
        paths.append(path)
    return paths


def _mapping(label: str, value: Any) -> dict:
    if not isinstance(value, dict):
        raise _refusal(f"child_sandbox: {label} must be a mapping")
    return value


def _reject_unknown(label: str, mapping: dict, allowed: frozenset[str] | set[str]) -> None:
    unknown = sorted(str(k) for k in mapping if k not in allowed)
    if unknown:
        fields = ", ".join(f"{label}.{key}" for key in unknown)
        raise _refusal(f"child_sandbox: {label} has unknown keys {unknown} ({fields})")


def _layer(label: str, raw: dict) -> tuple[list[str], list[str], list[str], dict[str, list[str]]]:
    """Validate one layer (the settings block or an extends file) into its four parts."""
    _reject_unknown(label, raw, _LAYER_KEYS)
    deny = _path_list(f"{label}.deny_read", raw.get("deny_read", []))
    allow = _path_list(f"{label}.allow_write", raw.get("allow_write", []))
    edit = _path_list(f"{label}.deny_edit", raw.get("deny_edit", []))
    profiles: dict[str, list[str]] = {}
    for name, entry in _mapping(f"{label}.profiles", raw.get("profiles", {})).items():
        if not isinstance(name, str) or not name:
            raise _refusal(f"child_sandbox: {label}.profiles has a non-string name")
        entry = _mapping(f"{label}.profiles.{name}", entry)
        _reject_unknown(f"{label}.profiles.{name}", entry, {"allow_read"})
        profiles[name] = _path_list(
            f"{label}.profiles.{name}.allow_read", entry.get("allow_read", [])
        )
    return deny, allow, edit, profiles


def _read_extends(raw: Any) -> list[tuple[list[str], dict]]:
    """Each extends file as (the paths that name it, its parsed layer).

    The paths are the entry as written and, when it differs, the file it resolves to, so a
    child cannot edit the file through a link target the entry does not spell.
    """
    if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
        raise _refusal("child_sandbox: extends must be a list of non-empty strings")
    layers = []
    for entry in raw:
        if not entry.strip().startswith(("~/", "/")):
            raise _refusal(
                f"child_sandbox: extends entry {entry!r} must be an absolute path or start "
                "with '~/'"
            )
        path = Path(entry.strip()).expanduser()
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise _refusal(f"child_sandbox: cannot read extends file {entry!r}: {exc}") from exc
        names = _written_and_resolved(entry.strip())
        layers.append((names, _mapping(f"extends file {entry!r}", {} if data is None else data)))
    return layers


class _ProfileReadRuleError(ConfigurationError):
    """An agent profile refused over its ``deny_read``, ``read_roots`` or ``read_only``: a value
    that is malformed, cannot be read, or sits outside the leading frontmatter.

    A caller that runs a role on its other settings when the role's profile fails to load tells
    this refusal from any other by its type, never by the words of its message.
    """

    __slots__ = ()


#: Characters that make an entry a pattern on some route. An agent profile's ``deny_read`` entry
#: may hold none of them, so every route reads it as the one path it names.
_PATTERN_CHARACTERS = frozenset("*?[]{}")


def profile_deny_read(profile: str, raw: Any) -> tuple[str, ...]:
    """Validate the ``deny_read`` list of the agent profile named ``profile``.

    The entries add to the paths a child may not read for runs of that profile. Nothing they
    hold can lift a denial, so any profile file may carry them, a project one included. Each
    entry is an absolute path or starts with ``~/``, holds no ``.`` or ``..`` part and no
    pattern character, and names the path it resolves to: an entry whose existing part passes
    through a symbolic link to somewhere else is refused with the resolved spelling, since a
    route that matches the spelling would deny a path no file sits at. An entry that does not
    exist is accepted and denies the path if it appears. ``None`` (the key absent) is ``()``.

    Raises:
        _ProfileReadRuleError: the value is not a list of non-empty strings, or an entry breaks one
            of the rules above; the message names the entry.
    """
    if raw is None:
        return ()
    return _profile_paths(
        f"agent profile {profile!r}: deny_read", raw, "name each path it should deny"
    )


def profile_read_roots(profile: str, raw: Any) -> tuple[str, ...]:
    """Validate the ``read_roots`` list of the agent profile named ``profile``.

    The entries are the directories, beside the run's writable roots and the system set, that a
    child of that profile may read; reads anywhere else are denied (ADR-0041 Amendment 14). They
    follow the ``deny_read`` rules of :func:`profile_deny_read`, and an entry that is the home
    directory or holds it, ``/`` included, is refused, since every read would then pass. An
    empty list is valid and leaves the writable roots and the system set. The caller passes the
    value only when the key is present, so ``None`` (the key written with no value) is refused.

    Raises:
        _ProfileReadRuleError: the value is not a list of non-empty strings, or an entry breaks one
            of the rules above; the message names the entry.
    """
    label = f"agent profile {profile!r}: read_roots"
    home_refusal = (
        "is the home directory or holds it, so every read would pass; name the directories "
        "the agent reads"
    )
    if isinstance(raw, list):
        for raw_entry in raw:
            # ``/`` and ``~/`` normalize to nothing a path rule would recognize, so they are
            # refused here, before the shape rules would call them relative.
            if isinstance(raw_entry, str) and raw_entry.strip():
                if re.sub(r"/{2,}", "/", raw_entry.strip()).rstrip("/") in {"", "~"}:
                    raise _ProfileReadRuleError(f"{label} entry {raw_entry!r} {home_refusal}")
    entries = _profile_paths(label, raw, "name each directory the agent reads")
    for entry in entries:
        # By identity, not spelling: on a case-insensitive volume ``/users`` holds ``/Users/u``.
        if _reaches_home(entry):
            raise _ProfileReadRuleError(f"{label} entry {entry!r} {home_refusal}")
    return entries


def _profile_paths(label: str, raw: Any, purpose: str) -> tuple[str, ...]:
    """An agent profile's list of paths under ``label``, checked by the rules
    :func:`profile_deny_read` states; ``purpose`` ends the refusal of a pattern entry."""
    if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
        raise _ProfileReadRuleError(f"{label} must be a list of non-empty paths")
    entries: list[str] = []
    for raw_entry in raw:
        if _PATTERN_CHARACTERS.intersection(raw_entry):
            raise _ProfileReadRuleError(f"{label} entry {raw_entry!r} is a pattern; {purpose}")
        path = re.sub(r"/{2,}", "/", raw_entry.strip()).rstrip("/")
        if not path.startswith(("~/", "/")):
            raise _ProfileReadRuleError(
                f"{label} entry {raw_entry!r} must be an absolute path or start with '~/'"
            )
        if any(part in {".", ".."} for part in path.split("/")):
            raise _ProfileReadRuleError(f"{label} entry {raw_entry!r} must not contain '.' or '..'")
        written = os.path.normpath(os.path.expanduser(path))
        resolved = os.path.realpath(written)
        if resolved != written:
            raise _ProfileReadRuleError(
                f"{label} entry {raw_entry!r} passes through a symbolic link and resolves to "
                f"{resolved!r}; write that path instead"
            )
        entries.append(path)
    return tuple(dict.fromkeys(entries))


def _declared_deny_read(profile: str | None) -> tuple[str, ...]:
    """The ``deny_read`` entries the agent profile named ``profile`` declares, loaded the way a
    launch loads it; ``()`` for ``None`` and for a name no profile file declares."""
    if not profile:
        return ()
    from lionhub.orchestration.spawn import AgentProfileNotFoundError, load_agent_profile

    try:
        return load_agent_profile(profile).deny_read
    except AgentProfileNotFoundError:
        return ()


def _declared_read_only(profile: str | None) -> bool:
    """Whether the agent profile named ``profile`` sets ``read_only``, loaded the way a launch
    loads it; False for ``None`` and for a name no profile file declares."""
    if not profile:
        return False
    from lionhub.orchestration.spawn import AgentProfileNotFoundError, load_agent_profile

    try:
        return load_agent_profile(profile).read_only
    except AgentProfileNotFoundError:
        return False


def _declared_no_access(profile: str | None) -> bool:
    """Whether the agent profile named ``profile`` sets ``no_access``, loaded the way a launch
    loads it; False for ``None`` and for a name no profile file declares."""
    if not profile:
        return False
    from lionhub.orchestration.spawn import AgentProfileNotFoundError, load_agent_profile

    try:
        return load_agent_profile(profile).no_access
    except AgentProfileNotFoundError:
        return False


def _declared_read_roots(profile: str | None) -> tuple[str, ...] | None:
    """The ``read_roots`` the agent profile named ``profile`` declares, loaded the way a launch
    loads it; None for ``None``, for a name no profile file declares, and for a profile that
    does not name the key."""
    if not profile:
        return None
    from lionhub.orchestration.spawn import AgentProfileNotFoundError, load_agent_profile

    try:
        return load_agent_profile(profile).read_roots
    except AgentProfileNotFoundError:
        return None


def _sandbox_off_refusal(profile: str | None, key: str = "deny_read") -> ConfigurationError:
    named = f"agent profile {profile!r}" if profile else "the agent profile"
    return ConfigurationError(
        f"{named} declares {key}, which only the child sandbox holds, and the sandbox is "
        f"switched off in {_settings_file()}; turn it on or remove {key} from the profile"
    )


def profile_deny_read_for(profile: str | None) -> tuple[str, ...]:
    """The ``deny_read`` entries the agent profile named ``profile`` declares, else ``()``.

    Raises:
        ConfigurationError: the profile declares entries and the child sandbox is switched off,
            so nothing would hold them, or its ``deny_read`` value is malformed.
    """
    entries = _declared_deny_read(profile)
    if entries and not resolve_child_sandbox(None).enabled:
        raise _sandbox_off_refusal(profile)
    return entries


def with_profile_deny_read(
    policy: ChildSandboxPolicy, entries: Any, *, profile: str | None = None
) -> ChildSandboxPolicy:
    """``policy`` with an agent profile's ``deny_read`` entries added to what it denies.

    The entries go after every exemption the policy already applied, so no ``allow_read`` lifts
    one, and they join the edit denial too. ``entries`` comes from a request field a caller can
    set, so its shape is checked again here.

    Raises:
        ConfigurationError: ``entries`` is not a list of ``~/`` or absolute paths, or it names
            any and ``policy`` is switched off, so nothing would hold them.
    """
    if not entries:
        return policy
    paths = _path_list("profile deny_read", list(entries))
    if not policy.enabled:
        raise _sandbox_off_refusal(profile or policy.profile)
    return dataclasses.replace(
        policy,
        deny_read=tuple(dict.fromkeys([*policy.deny_read, *paths])),
        deny_edit=tuple(dict.fromkeys([*policy.deny_edit, *paths])),
    )


#: Why a run whose agent profile declares ``deny_read`` is refused on a route with nothing to
#: hold the entries (ADR-0041 Amendment 7). Each names what is missing.
_PROFILE_DENY_READ_REFUSAL_API_READ = (
    "an API-model run with the read tool set runs its tools in lionagi's process with no "
    "sandbox, so nothing denies a read"
)
_PROFILE_DENY_READ_REFUSAL_API = (
    "an API model holds the entries only in the macOS sandbox policy its write tool set runs "
    "under, built with them, and this model's tools were not given one"
)
_GEMINI_NO_SEATBELT = (
    "the Antigravity CLI is held to the unreadable list only by the macOS sandbox "
    "(/usr/bin/sandbox-exec), and this host has none"
)


def profile_deny_read_refusal(
    provider: str, *, is_cli: bool, api_tools: str | None = None
) -> str | None:
    """Why a run on ``provider`` cannot hold an agent profile's ``deny_read``, else None.

    ``provider`` is the canonical provider name. ``api_tools`` names the tool set of an
    API-model run whose tools were built with the entries (``None`` for any other run, and for an
    API model whose tools were not, such as a flow's worker). Claude Code and codex hold the
    entries through the child sandbox, the Antigravity CLI through the macOS sandbox where the
    host has one, and an API-model run with the write tool set in the seatbelt policy its tools
    run under.
    """
    if api_tools is not None or not is_cli:
        if api_tools == "write":
            return None
        if api_tools == "read":
            return _PROFILE_DENY_READ_REFUSAL_API_READ
        return _PROFILE_DENY_READ_REFUSAL_API
    if provider == "gemini_code":
        from lionhub.tools._seatbelt import seatbelt_available

        return None if seatbelt_available() else _GEMINI_NO_SEATBELT
    if provider in ("claude_code", "codex"):
        return None
    return f"the {provider or 'unknown'} provider has no child sandbox to hold it"


#: Why a run whose agent profile declares ``read_roots`` is refused (ADR-0041 Amendment 14).
#: Only an API model's write tool set holds them; each other route names what is missing.
_READ_ROOTS_REFUSAL_CLAUDE = (
    "measured on Claude Code 2.1.337: the sandbox's read rules hold Bash but not the Read "
    "tool, and Bash's temporary directory lies outside the granted one"
)
_READ_ROOTS_REFUSAL_CODEX = (
    "measured on codex 0.173.0: every command under a read-roots permission table exits with "
    "code 134 before it runs"
)
_READ_ROOTS_REFUSAL_GEMINI = (
    "the Antigravity CLI runs under lionagi's macOS sandbox policy, but whether it starts and "
    "signs in with reads denied by default has not been measured"
)
_READ_ROOTS_REFUSAL_GEMINI_NO_SEATBELT = (
    "the Antigravity CLI is held only by the macOS sandbox (/usr/bin/sandbox-exec), and this "
    "host has none"
)
_READ_ROOTS_REFUSAL_API = (
    "an API model holds the roots only in the macOS sandbox policy its write tool set runs "
    "under, built with them, and this model's tools were not given one"
)


def profile_read_roots_refusal(
    provider: str, *, is_cli: bool, api_tools: str | None = None
) -> str | None:
    """Why a run on ``provider`` cannot hold an agent profile's ``read_roots``, else None.

    ``provider`` is the canonical provider name and ``api_tools`` the tool set of an API-model
    run whose tools were built with the roots, as for :func:`profile_deny_read_refusal`. Only
    that run with the write tool set holds them, in the read rules of the macOS sandbox policy
    its bash commands and editor writes run under.
    """
    if api_tools is not None or not is_cli:
        if api_tools == "write":
            return None
        if api_tools == "read":
            return _PROFILE_DENY_READ_REFUSAL_API_READ
        return _READ_ROOTS_REFUSAL_API
    if provider == "claude_code":
        return _READ_ROOTS_REFUSAL_CLAUDE
    if provider == "codex":
        return _READ_ROOTS_REFUSAL_CODEX
    if provider == "gemini_code":
        from lionhub.tools._seatbelt import seatbelt_available

        if seatbelt_available():
            return _READ_ROOTS_REFUSAL_GEMINI
        return _READ_ROOTS_REFUSAL_GEMINI_NO_SEATBELT
    return f"the {provider or 'unknown'} provider has no child sandbox to hold them"


def read_roots_refusal(profile: str | None, reason: str) -> ConfigurationError:
    """The refusal of a run that cannot hold the ``read_roots`` of the agent profile named
    ``profile`` (None when the caller has no name for it), ``reason`` saying why. Every route
    that refuses the roots words it this way (ADR-0041 Amendment 14)."""
    named = f"agent profile {profile!r}" if profile else "the agent profile"
    return ConfigurationError(
        f"{named} declares read_roots, which this run cannot hold: {reason}. Run the profile "
        "on an API model with 'api_tools: write', or remove read_roots from it."
    )


def refuse_unheld_read_roots(
    profile: str | None, provider: str, *, is_cli: bool, api_tools: str | None = None
) -> None:
    """Refuse a run on ``provider`` that cannot hold the ``read_roots`` of the agent profile
    named ``profile``: the child sandbox is switched off, so nothing holds them, or
    :func:`profile_read_roots_refusal` names a reason, which ``is_cli`` and ``api_tools`` feed.

    Raises:
        ConfigurationError: the run cannot hold the roots.
    """
    if not resolve_child_sandbox(None).enabled:
        raise _sandbox_off_refusal(profile, "read_roots")
    reason = profile_read_roots_refusal(provider, is_cli=is_cli, api_tools=api_tools)
    if reason is not None:
        raise read_roots_refusal(profile, reason)


def profile_read_only_refusal(provider: str, *, is_cli: bool) -> str | None:
    """Why a run on ``provider`` cannot hold an agent profile's ``read_only``, else None.

    ``read_only`` is held only by the Antigravity CLI's macOS sandbox policy, whose writable
    roots then leave the working directory out (ADR-0041 Amendment 15). Every other route keeps
    its working directory writable: an API model's write tool set, and the Claude Code and codex
    sandboxes.
    """
    if is_cli and provider == "gemini_code":
        from lionhub.tools._seatbelt import seatbelt_available

        if seatbelt_available():
            return None
        return (
            "the Antigravity CLI is kept from writing its working directory only by the macOS "
            "sandbox (/usr/bin/sandbox-exec), and this host has none"
        )
    route = f"the {provider or 'unknown'} provider" if is_cli else "an API model"
    return (
        f"{route} keeps its working directory writable; read_only is held only by the "
        "Antigravity CLI's macOS sandbox policy"
    )


def refuse_unheld_read_only(profile: str | None, provider: str, *, is_cli: bool) -> None:
    """Refuse a run on ``provider`` that cannot hold the ``read_only`` of the agent profile
    named ``profile`` (None when the caller has no name for it): the child sandbox is switched
    off, or :func:`profile_read_only_refusal` names a reason.

    Raises:
        ConfigurationError: the run cannot hold ``read_only``.
    """
    if not resolve_child_sandbox(None).enabled:
        raise _sandbox_off_refusal(profile, "read_only")
    reason = profile_read_only_refusal(provider, is_cli=is_cli)
    if reason is not None:
        named = f"agent profile {profile!r}" if profile else "the agent profile"
        raise ConfigurationError(
            f"{named} declares read_only, which this run cannot hold: {reason}. Run the "
            "profile on gemini-cli on a host with /usr/bin/sandbox-exec, or remove read_only "
            "from it."
        )


def hold_no_access(models: Iterable[Any], asked_by: str) -> None:
    """Hand ``no_access`` to every model, refusing the run when one cannot hold it.

    Only the Antigravity CLI takes deny rules that cover all its file, command, URL and MCP
    tools (ADR-0041 Amendment 22). ``asked_by`` names what set it, for the refusal.

    Raises:
        ConfigurationError: a model runs elsewhere, or is set to approve every tool.
    """
    from lionhub.agent.factory import _canonical_provider

    for model in models:
        config = model.endpoint.config
        provider = _canonical_provider(config.provider)
        if not (model.is_cli and provider == "gemini_code"):
            raise ConfigurationError(
                f"{asked_by} sets no_access, which only the Antigravity CLI (gemini-cli) holds, "
                f"and this run's model is on {provider or 'an unknown provider'}"
            )
        if config.kwargs.get("yolo"):
            raise ConfigurationError(
                f"{asked_by} sets no_access, and this run approves every tool (yolo or bypass); "
                "set one of the two"
            )
        config.kwargs["no_access"] = True


def _global_settings() -> dict:
    """The global lionagi settings layer; the project layer is never read here.

    A global file that cannot be read or parsed refuses the launch.
    """
    from lionagi.settings import load_settings

    try:
        return load_settings(include_project=False)
    except (OSError, ValueError, yaml.YAMLError, ConfigurationError) as exc:
        raise _refusal(f"child_sandbox: cannot read the global settings file: {exc}") from exc


def warn_project_child_sandbox(project_dir: str | Path | None = None) -> None:
    """Log one warning when the nearest project settings file carries a ``child_sandbox`` block.

    The block is ignored by design: a child can write files in its own worktree, so a project
    file must not be able to relax the policy. The file is located the way the settings loader
    locates it, from ``project_dir`` (the current directory by default). Each file is reported
    once per process. A project file that cannot be read, or that a run the MCP server started
    refuses because its ``.lionagi`` directory is not trusted, is left to the settings loader to
    report; this check never raises.
    """
    from lionagi._lionagi_dir_trust import UntrustedLionagiDirError
    from lionagi.settings import find_project_settings_file, load_project_settings_layer

    try:
        path = find_project_settings_file(project_dir)
        if path is None or str(path) in _warned_project_files:
            return
        layer = load_project_settings_layer(project_dir)
    except (OSError, ValueError, yaml.YAMLError, UntrustedLionagiDirError):
        return
    if isinstance(layer, dict) and "child_sandbox" in layer:
        _warned_project_files.add(str(path))
        logger.warning(
            "child_sandbox in %s is ignored: only the user settings file (%s) is read for it",
            path,
            _settings_file(),
        )


def resolve_child_sandbox(profile: str | None, settings: dict | None = None) -> ChildSandboxPolicy:
    """Resolve the sandbox policy for the agent profile named ``profile``.

    ``profile`` is the agent profile name the user passed (``None`` for a launch without one,
    which gets no ``allow_read`` exemption). It is matched against ``profiles.<name>`` in the
    ``child_sandbox`` block; a role name never matches.

    Reads the ``child_sandbox`` block of the global lionagi settings when ``settings`` is
    ``None``. The project layer is never read: a child can write files in its own worktree, so
    a project-level setting must not be able to relax the policy. A ``child_sandbox`` block in
    the project file is reported with one warning.

    The ``deny_read`` entries the agent profile file itself declares are added after the
    exemption, so an ``allow_read`` naming the same path does not lift them.

    Raises:
        ConfigurationError: any malformed value, unknown key, ``allow_read`` entry that is not on
            the deny list or that lies under another deny entry the profile leaves denied, or
            unreadable ``extends`` file, or a subscription accounts file that cannot be read, so
            its sign-ins cannot be named, or a profile that declares ``deny_read`` while the
            sandbox is switched off. Each of these checks runs whether the sandbox is on or off,
            so a refusal ends with ``CHILD_SANDBOX_SETTINGS_FIX``, never with the opt-out.
    """
    try:
        return _resolve_child_sandbox(profile, settings)
    except _OptOutRefusalError as exc:
        text = exc.reason
        if settings is None:
            # Read from the file, so name it and the release that read it: a key a newer
            # release added is refused by an older one sharing the file.
            text = f"{text} ({_settings_source()})"
        raise ConfigurationError(f"{text}. {CHILD_SANDBOX_SETTINGS_FIX}") from exc.__cause__


def _settings_source() -> str:
    """The user settings file and the lionagi release reading it, for a refusal."""
    from lionagi.version import __version__

    return f"settings file {_settings_file()}, lionagi {__version__}"


def _resolve_child_sandbox(profile: str | None, settings: dict | None) -> ChildSandboxPolicy:
    """``resolve_child_sandbox`` before its refusals are given their closing sentence."""
    if settings is None:
        warn_project_child_sandbox()
        settings = _global_settings()
    raw = (settings or {}).get("child_sandbox")
    raw = _mapping("block", {} if raw is None else raw)
    _reject_unknown("child_sandbox", raw, _ROOT_KEYS)
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _refusal("child_sandbox: enabled must be true or false")
    _agy_keychain_value(raw)
    _single_tenant_uid_value(raw)

    layers = [("child_sandbox", {k: v for k, v in raw.items() if k in _LAYER_KEYS})]
    extends = _read_extends(raw.get("extends", []))
    layers += [(f"extends[{i}]", d) for i, (_, d) in enumerate(extends)]
    try:
        deny: list[str] = list(credential_deny_read())
    except ConfigurationError as exc:
        raise _refusal(f"child_sandbox: {exc}") from None
    allow: list[str] = list(default_allow_write())
    edit: list[str] = [name for names, _ in extends for name in names]
    profiles: dict[str, list[str]] = {}
    for label, layer in layers:
        d, a, e, p = _layer(label, layer)
        deny += d
        allow += a
        edit += e
        for name, paths in p.items():
            profiles.setdefault(name, []).extend(paths)

    deny = list(dict.fromkeys(deny))
    # Each entry is denied as written and at every link it passes through to the path it
    # resolves to, since the sandbox matches the path a read resolves to.
    spellings = {entry: _denied_spellings(entry) for entry in deny}
    # The entries each profile's exemptions name, matched by the location they name, so an
    # exemption spelled through a link, in another case or as an absolute path finds its entry.
    lifted: dict[str, list[str]] = {}
    for name, paths in profiles.items():
        missing = [p for p in paths if not any(_same_location(p, entry) for entry in deny)]
        if missing:
            raise _refusal(
                f"child_sandbox: profile {name!r} allow_read names paths not on the deny list: "
                f"{missing}"
            )
        lifted[name] = [entry for entry in deny if any(_same_location(p, entry) for p in paths)]
    for name, paths in profiles.items():
        # An exemption lifts only the entry it names, so one for a path inside another denied
        # entry would leave the path denied while reading as granted.
        for path in paths:
            covering = [
                entry
                for entry in deny
                if entry not in lifted[name] and _resolves_under(path, entry)
            ]
            if covering:
                named = ", ".join(repr(entry) for entry in covering)
                lift = "both" if len(covering) == 1 else "them all"
                raise _refusal(
                    f"child_sandbox: profile {name!r} allow_read names {path!r}, which lies under "
                    f"{named}, still denied; an exemption lifts only the entry it names, "
                    f"so add {named} to the same allow_read to lift {lift}"
                )
    exempt: set[str] = set()
    if profile and profiles.get(profile):
        # The exemption is the user's, written for the profile in their global agents
        # directory; a project file of the same name, searched first, does not inherit it.
        if _profile_file_is_global(profile):
            # Two entries that share a spelling resolve to one location, so both are lifted.
            exempt = {s for entry in lifted[profile] for s in spellings[entry]}
        else:
            logger.warning(
                "child_sandbox: profile %r has an allow_read exemption, but that name does not "
                "resolve to a file in ~/.lionagi/agents; the exemption is not applied",
                profile,
            )
    # What the agent profile itself denies goes after the exemption filter, so no allow_read
    # lifts it; the edit denial below takes the whole read list, these entries included.
    declared = _declared_deny_read(profile)
    if declared and not enabled:
        raise _sandbox_off_refusal(profile)
    deny = list(dict.fromkeys(s for entry in deny for s in spellings[entry]))
    deny = [*deny, *(p for p in declared if p not in deny)]
    return ChildSandboxPolicy(
        enabled=enabled,
        deny_read=tuple(p for p in deny if p not in exempt or p in declared),
        allow_write=tuple(dict.fromkeys(allow)),
        # A read exemption never lifts the edit denial, so the whole read list is kept here.
        # DEFAULT_DENY_EDIT stays the constant it is documented to be. The codex probe record
        # directory follows LIONAGI_HOME, so it is added here, where the policy is assembled: a
        # child that could write a record there could forge the proof a codex launch rests on.
        deny_edit=tuple(
            dict.fromkeys([*DEFAULT_DENY_EDIT, *_probe_record_dir_entries(), *edit, *deny])
        ),
        profile=profile or None,
    )


def _agy_keychain_value(block: dict) -> bool:
    value = block.get("agy_keychain", False)
    if not isinstance(value, bool):
        raise _refusal("child_sandbox: agy_keychain must be true or false")
    return value


def _agy_keychain_set() -> bool:
    """Whether the global settings still set ``child_sandbox.agy_keychain``, which does nothing."""
    raw = (_global_settings() or {}).get("child_sandbox")
    return _agy_keychain_value(_mapping("block", {} if raw is None else raw))


def agy_keychain_allowed(settings: dict | None = None) -> bool:
    """Deprecated: always False, whatever ``settings`` say. No sandbox policy opens the macOS
    keychain service, and ``child_sandbox.agy_keychain`` does nothing (ADR-0041 Amendment 19)."""
    warnings.warn(
        "agy_keychain_allowed is deprecated and will be removed in a future minor release. It "
        "returns False: child_sandbox.agy_keychain does nothing.",
        DeprecationWarning,
        stacklevel=2,
    )
    return False


def _single_tenant_uid_value(block: dict) -> bool:
    value = block.get("single_tenant_uid", False)
    if not isinstance(value, bool):
        raise _refusal("child_sandbox: single_tenant_uid must be true or false")
    return value


def single_tenant_uid_declared(settings: dict | None = None) -> bool:
    """Whether the user declares that this OS account runs no process outside the agents it
    launches: ``child_sandbox.single_tenant_uid`` in the global settings, off by default
    (ADR-0041 Amendment 16).

    Claude Code gives Bash one temporary directory per OS user, ``/tmp/claude-<uid>``, whatever
    its settings say, so a Claude Code child confined to an agent profile's ``read_roots`` is
    granted that directory, and with it whatever any other process of the user leaves there. This
    is a declaration, not a measurement: nothing the Claude Code read probe records can contradict
    it. Only the global settings block is read, as for ``enabled``: the project layer is never
    read, and an ``extends`` file or a ``profiles`` entry that carries the key is refused.

    Raises:
        ConfigurationError: the value is not true or false, or the global settings file cannot
            be read.
    """
    if settings is None:
        settings = _global_settings()
    raw = (settings or {}).get("child_sandbox")
    return _single_tenant_uid_value(_mapping("block", {} if raw is None else raw))


def admit_claude_read_roots(
    profile: str | None,
    policy: ChildSandboxPolicy,
    *,
    binary: str | None,
    workspace: str | Path,
    settings: dict | None = None,
) -> dict[str, Any]:
    """Admit a Claude Code launch that holds the ``read_roots`` of the agent profile named
    ``profile`` under ``policy`` (ADR-0041 Amendment 16), and return what its ``run.json``
    records about it.

    In this order: the sandbox must be on; the global settings (``settings`` when given) must
    declare ``child_sandbox.single_tenant_uid`` (:func:`single_tenant_uid_declared`), since the
    child is granted Claude Code's shared temporary directory; and ``binary`` must have a passing
    read record (``claude_read_probe.require_passing_read_record``), no write root of the launch
    (the working directory ``workspace`` and ``policy.allow_write``) holding the record directory.
    The record returned names the declaration, the shared directory the launch opens under each
    spelling, and the binary whose read record admitted it.

    Raises:
        ConfigurationError: a check fails. Every refusal after a switched-off sandbox reads as
            every refusal of the roots does (:func:`read_roots_refusal`).
    """
    from lionhub.providers.anthropic import claude_read_probe

    if not policy.enabled:
        raise _sandbox_off_refusal(profile, "read_roots")
    shared = claude_read_probe._shared_claude_temp()
    if not single_tenant_uid_declared(settings):
        spellings = f"{shared[0]} (resolved, {shared[1]})" if len(shared) > 1 else shared[0]
        raise read_roots_refusal(
            profile,
            f"Claude Code gives Bash the directory {spellings}, which every process of this OS "
            "user shares, and a read-confined child is granted it only when "
            f"child_sandbox.single_tenant_uid is true in {_settings_file()}, declaring that this "
            "account runs no process outside the agents it launches. Claude Code has no other "
            "way to run a read-confined profile",
        )
    if not binary:
        raise read_roots_refusal(
            profile, "the Claude Code CLI cannot be found, so its read record cannot be checked"
        )
    try:
        record = claude_read_probe.require_passing_read_record(
            binary, writable_roots=(str(workspace), *policy.allow_write)
        )
    except ConfigurationError as exc:
        raise read_roots_refusal(profile, str(exc).rstrip(". ")) from None
    return {
        "single_tenant_uid": True,
        "shared_temp": list(shared),
        "binary": record["binary"],
        "version": record["version"],
        "sha256": record["sha256"],
        "probed_at": record.get("probed_at"),
    }


def _home_relative(path: str) -> str:
    """``path`` written with ``~`` when it lies under the home directory, as the deny entries
    are, and as given otherwise."""
    try:
        return "~/" + Path(path).relative_to(Path.home()).as_posix()
    except ValueError:
        return path


def _probe_record_dir_entries() -> tuple[str, ...]:
    """The directories of the probe records a launch reads, codex's and then Claude Code's settings
    one, as ``deny_edit`` entries: each as written, then every link its path passes through and
    where it resolves, the way every other deny entry is placed, each written with ``~`` under the
    home directory."""
    from lionhub.providers._probe_record import _record_dir
    from lionhub.providers.openai._codex_permissions import probe_record_dir

    return tuple(
        dict.fromkeys(
            _home_relative(path)
            for directory in (probe_record_dir(), _record_dir("claude", "settings"))
            for path in _written_and_resolved(str(directory))
        )
    )


def _probe_record_dir_entry() -> str:
    """The codex probe record directory as written, as a ``deny_edit`` entry; the links on its
    path and where they resolve follow it in ``_probe_record_dir_entries``."""
    return _probe_record_dir_entries()[0]


def policy_from_dict(data: dict) -> ChildSandboxPolicy:
    """Rebuild a policy from ``ChildSandboxPolicy.to_dict`` output, validating it again."""
    data = _mapping("policy", data)
    _reject_unknown("policy", data, {"enabled", "deny_read", "allow_write", "deny_edit", "profile"})
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _refusal("child_sandbox: enabled must be true or false")
    profile = data.get("profile")
    if profile is not None and (not isinstance(profile, str) or not profile):
        raise _refusal("child_sandbox: profile must be a profile name or null")
    return ChildSandboxPolicy(
        enabled=enabled,
        deny_read=tuple(_path_list("deny_read", data.get("deny_read", []))),
        allow_write=tuple(_path_list("allow_write", data.get("allow_write", []))),
        deny_edit=tuple(_path_list("deny_edit", data.get("deny_edit", []))),
        profile=profile,
    )


def bind_launch_profile(models: list[Any], profile: str | None) -> None:
    """Name ``profile`` as the agent profile each model's launches are for.

    Only this name lets a stored policy's profile choose an ``allow_read`` exemption
    (``effective_policy``). It is held as runtime state on the endpoint, so it is never
    serialized: a branch rebuilt from saved data, by ``Branch.from_dict`` or any other route,
    launches without it, and so without any exemption, until its launcher binds one again.
    ``iModel.copy`` keeps it. A model whose endpoint does not render the policy is left alone.
    """
    for model in models:
        bind = getattr(getattr(model, "endpoint", None), "bind_sandbox_launch_profile", None)
        if bind is not None:
            bind(profile)


def bind_resumed_profile(models: list[Any], profile: str | None) -> None:
    """Hold each resumed model's stored policy to the profile the resume is launched for.

    A resumed branch brings its policy back from the run's own files, so the profile name in
    it does not choose the ``allow_read`` exemption ``effective_policy`` applies: only
    ``profile``, the agent profile the resume names, can. A stored policy naming another
    profile, or naming one when the resume names none, keeps its own lists and loses the name,
    so the resume runs without that exemption, and a warning names the flag that keeps it.
    A model without a stored policy is left as it is. Every model is also bound to ``profile``
    (``bind_launch_profile``).

    Raises:
        ConfigurationError: a stored policy is malformed.
    """
    bind_launch_profile(models, profile)
    for model in models:
        kwargs = model.endpoint.config.kwargs
        data = kwargs.get("child_sandbox")
        if data is None:
            continue
        stored = policy_from_dict(data)
        if stored.profile is None or stored.profile == profile:
            continue
        logger.warning(
            "child_sandbox: this branch was launched under agent profile %r and is resumed "
            "under %s, so it runs without that profile's read exemption; resume it with "
            "-a %s to keep the exemption",
            stored.profile,
            "no profile" if profile is None else repr(profile),
            stored.profile,
        )
        kwargs["child_sandbox"] = dataclasses.replace(stored, profile=None).to_dict()


def effective_policy(
    stored: ChildSandboxPolicy, *, launch_profile: str | None = None
) -> ChildSandboxPolicy:
    """The policy a launch from ``stored`` runs under, given the global settings now.

    A stored policy comes back from run files on resume and from a caller's endpoint kwargs,
    so it can only add to what the global settings resolve now for the profile it names: the
    global ``enabled`` decides whether the sandbox applies, every path the settings deny stays
    denied (a profile exemption holds only while it is still configured and the profile still
    resolves to the global file), and ``allow_write`` keeps only entries the settings allow.

    The profile it names chooses an exemption only when it is ``launch_profile``, the profile
    the launcher bound to the endpoint (``bind_launch_profile``), which nothing restores from
    saved data. Otherwise the policy resolves as a launch under no profile, with a warning.
    A call that names no launch profile, as calls written before the keyword existed do,
    is a launch under no profile: a stored profile's exemption is left out, never let in.

    Raises:
        ConfigurationError: the global settings do not resolve.
    """
    profile = stored.profile
    if profile is not None and profile != launch_profile:
        logger.warning(
            "child_sandbox: the stored policy names agent profile %r and this launch is for "
            "%s, so it runs without that profile's read exemption",
            profile,
            "no profile" if launch_profile is None else repr(launch_profile),
        )
        profile = None
    current = resolve_child_sandbox(profile)
    if not current.enabled:
        return current
    return ChildSandboxPolicy(
        enabled=True,
        deny_read=tuple(dict.fromkeys([*stored.deny_read, *current.deny_read])),
        allow_write=tuple(p for p in stored.allow_write if p in current.allow_write)
        if stored.enabled
        else current.allow_write,
        deny_edit=tuple(dict.fromkeys([*stored.deny_edit, *current.deny_edit])),
        profile=current.profile,
    )


#: The file tools a ``PreToolUse`` hook holds to the working directory and ``allow_write``.
_FILE_TOOL_MATCHER = "Edit|Write|MultiEdit|NotebookEdit"

#: Run by the child's ``PreToolUse`` hook as ``python -I -S -c <this> <roots JSON>``. It reads
#: the tool call from stdin and exits 0 when the target, symlinks resolved, is inside one of the
#: roots, and 2 (Claude Code's blocking exit) otherwise. The path is read from the key the named
#: tool writes (``notebook_path`` for NotebookEdit, ``file_path`` for the others); a call naming
#: another tool, carrying both keys, or giving a path that is not absolute is refused, since the
#: hook cannot know where Claude Code would resolve it. Every failure exits 2 as well: any
#: other code is a non-blocking hook error to Claude Code, and the write would go ahead.
_FILE_TOOL_SCOPE_CHILD = r"""
import json, os, sys

PATH_KEYS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path",
             "NotebookEdit": "notebook_path"}

def refuse(message):
    sys.stderr.write("lionagi file-tool scope: " + message + "\n")
    sys.exit(2)

def main():
    try:
        roots = json.loads(sys.argv[1])
        event = json.load(sys.stdin)
        tool = event.get("tool_name")
        tool_input = event.get("tool_input") or {}
        keys = [key for key in ("file_path", "notebook_path") if key in tool_input]
    except Exception as exc:
        refuse("cannot read the tool call (%s); the write is refused" % type(exc).__name__)
    if tool not in PATH_KEYS:
        refuse("%r is not a file tool this check knows; the write is refused" % (tool,))
    if keys != [PATH_KEYS[tool]]:
        refuse("a %s call must carry %s and no other path; the write is refused"
               % (tool, PATH_KEYS[tool]))
    target = tool_input[PATH_KEYS[tool]]
    if not isinstance(target, str) or not target or "\0" in target:
        refuse("the tool call names no usable file path; the write is refused")
    if not os.path.isabs(target):
        refuse("%s is not an absolute path; the write is refused" % target)
    real = os.path.realpath(target)
    for root in roots:
        base = os.path.realpath(root)
        if real == base or real.startswith(base.rstrip(os.sep) + os.sep):
            sys.exit(0)
    refuse(
        "%s is outside the working directory and the writable caches; file tools may write "
        "only under %s" % (target, ", ".join(roots))
    )

try:
    main()
except SystemExit:
    raise
except BaseException as exc:
    refuse("the scope check failed (%s); the write is refused" % type(exc).__name__)
"""


def _file_tool_scope_hook(workspace: str | Path, allow_write: tuple[str, ...]) -> dict[str, Any]:
    """The ``hooks`` settings that refuse file-tool writes outside ``workspace`` and ``allow_write``.

    The sandbox confines Bash only, and ``permissions.deny`` can name paths to refuse but not a
    set to allow, so a hook carries the allow list. It runs under ``bypassPermissions`` too.
    """
    if not sys.executable:
        raise _refusal(
            "child_sandbox: no Python interpreter to run the file-tool hook, so the child's "
            "Edit and Write tools cannot be confined"
        )
    roots = [str(Path(workspace).expanduser())]
    roots += [os.path.expanduser(path) for path in allow_write]
    # ``|| exit 2`` turns an interpreter that fails to start (127, 126) into a refusal too.
    command = (
        shlex.join([sys.executable, "-I", "-S", "-c", _FILE_TOOL_SCOPE_CHILD, json.dumps(roots)])
        + " || exit 2"
    )
    # ``disableAllHooks`` from the workspace's own ``.claude/settings.json`` or
    # ``settings.local.json`` would switch the hook off; this settings level is above those.
    return {
        "disableAllHooks": False,
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": _FILE_TOOL_MATCHER,
                    "hooks": [{"type": "command", "command": command}],
                }
            ]
        },
    }


def claude_settings_for(
    policy: ChildSandboxPolicy, workspace: str | Path | None = None
) -> dict[str, Any]:
    """Claude Code settings that confine a child to ``policy`` (``{}`` when disabled).

    ``sandbox.filesystem.denyRead`` stops Bash reads; the Read tool is stopped by the
    ``permissions.deny`` rules. Bash writes are held to the working directory and
    ``allowWrite`` by the sandbox, which does not cover the file tools, so ``Edit`` rules deny
    them ``policy.deny_edit``, ``DEFAULT_DENY_EDIT``, the read list, the run files
    (``run_state_paths``), the configuration later runs load from the lionagi home
    (``lionagi_home_config_paths``) and every ``PROJECT_CONFIG_NAMES`` entry at any depth. A
    directory link on the way to that configuration, in a directory the child may write, is
    denied by its entry alone (``_directory_links_to_deny``), and one that cannot be denied
    because it leads to a directory the child may write or to the home directory refuses the
    launch. Every
    other path outside the working directory stays writable to the file tools unless
    ``workspace`` is given: then a ``PreToolUse`` hook also refuses Edit, Write, MultiEdit and
    NotebookEdit on any target outside ``workspace`` and ``allow_write``. Claude Code
    also applies ``Edit`` denials to the sandbox's write limit, so Bash is refused the same
    paths inside the working directory. In permission rules an absolute ``/x`` is written
    ``//x``, because a single leading slash is relative to the settings source.
    """
    if not policy.enabled:
        return {}

    def rule_path(path: str) -> str:
        return "/" + path if path.startswith("/") else path

    rules: list[str] = []
    for path in policy.deny_read:
        rules += [f"Read({rule_path(path)})", f"Read({rule_path(path)}/**)"]
    edit = [*DEFAULT_DENY_EDIT, *policy.deny_edit, *policy.deny_read, *run_state_paths()]
    home_config, home_config_links = _lionagi_home_config()
    edit += home_config
    for path in dict.fromkeys(edit):
        rules += [f"Edit({rule_path(path)})", f"Edit({rule_path(path)}/**)"]
    # A directory link on the way to that configuration, in a directory the child may write, is
    # denied by its entry alone: that refuses replacing the link and writing under its target,
    # and leaves the rest of the working directory writable.
    for link in _directory_links_to_deny(home_config_links, workspace, policy.allow_write):
        rule = f"Edit({rule_path(link)})"
        if rule not in rules:
            rules.append(rule)
    for name in PROJECT_CONFIG_NAMES:
        rules += [f"Edit(//**/{name})", f"Edit(//**/{name}/**)"]
    settings: dict[str, Any] = {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "denyRead": list(policy.deny_read),
                "allowWrite": list(policy.allow_write),
            },
        },
        "permissions": {"deny": rules},
    }
    if workspace is not None:
        settings.update(_file_tool_scope_hook(workspace, policy.allow_write))
    return settings


#: The settings sources a confined child may load. The project's ``.claude/settings.json`` and
#: ``settings.local.json`` belong to the working directory the child is confined to, which may be
#: a checkout under review: hooks, helper commands and plugins named there run outside the
#: sandbox, and ``disableAllHooks`` there would switch off the file-tool hook.
_CHILD_SETTING_SOURCES: tuple[str, ...] = ("user",)


def _child_setting_sources(requested: str | None) -> str:
    """The ``--setting-sources`` value for a confined child.

    ``None`` or a value naming no source becomes ``user``: without the flag Claude Code loads
    every source. A request naming ``project`` or ``local``, or a source Claude Code does not
    know, is refused; a request naming only ``user`` is kept.
    """
    names = [name.strip() for name in (requested or "").split(",") if name.strip()]
    if not names:
        return ",".join(_CHILD_SETTING_SOURCES)
    unknown = [name for name in names if name not in ("user", "project", "local")]
    if unknown:
        raise _refusal(f"child_sandbox: unknown setting sources {unknown!r}")
    loose = [name for name in names if name not in _CHILD_SETTING_SOURCES]
    if loose:
        raise _refusal(
            f"child_sandbox: a confined child cannot load the {', '.join(loose)} settings: they "
            "come from the working directory, and hooks or helper commands named there run "
            "outside the sandbox"
        )
    return ",".join(names)


def _read_settings_value(value: Any, base_dir: Any = None) -> dict:
    """Read an existing ``--settings`` value: an inline JSON object or a path to a JSON file."""
    # ``str.__str__`` reads the text itself, as the request's own validator does.
    text = (str.__str__(value) if isinstance(value, str) else str(value)).strip()
    if text.startswith("{"):
        source, body = "inline settings", text
    else:
        path = Path(text).expanduser()
        if base_dir is not None and not path.is_absolute():
            path = Path(base_dir) / path
        source = f"settings file {text!r}"
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _refusal(f"child_sandbox: cannot read {source}: {exc}") from exc
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise _refusal(f"child_sandbox: {source} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise _refusal(f"child_sandbox: {source} must be a JSON object")
    return data


def _merge(base: dict, ours: dict) -> dict:
    """Merge ``ours`` into ``base``: lists gain our entries, our scalars win, nothing is dropped."""
    merged = dict(base)
    for key, value in ours.items():
        current = merged.get(key)
        if current is None or not isinstance(value, (dict, list)):
            merged[key] = value
        elif isinstance(value, dict) and isinstance(current, dict):
            merged[key] = _merge(current, value)
        elif isinstance(value, list) and isinstance(current, list):
            merged[key] = current + [x for x in value if x not in current]
        else:
            raise _refusal(f"child_sandbox: existing settings key {key!r} has an unexpected type")
    return merged


def claude_settings_argument(
    policy: ChildSandboxPolicy,
    existing: Any = None,
    base_dir: Any = None,
    workspace: str | Path | None = None,
) -> str:
    """One inline-JSON ``--settings`` value: ``existing`` (if any) merged with the policy.

    ``existing`` may not carry a ``sandbox`` block of its own: its keys would join the policy's
    at the same settings level, and some of them (excluded commands, extra readable or writable
    paths) loosen the sandbox. The sandbox is configured through ``child_sandbox`` only.
    """
    base = _read_settings_value(existing, base_dir) if existing else {}
    if "sandbox" in base:
        raise _refusal(
            "child_sandbox: the settings handed to the child carry a sandbox block; configure "
            f"the sandbox through child_sandbox in {_settings_file()} instead"
        )
    ours = claude_settings_for(policy, workspace)
    if "disableAllHooks" in ours and base.get("disableAllHooks", False) is not False:
        raise _refusal(
            "child_sandbox: the settings handed to the child set disableAllHooks, which would "
            "switch off the hook that keeps its file tools inside the working directory"
        )
    return json.dumps(_merge(base, ours))


#: Versions read so far, by binary. Only a successful read is kept, so a failed probe is
#: retried on the next launch rather than remembered for the life of the process.
_cli_versions: dict[str, tuple[int, ...]] = {}


def _cli_version(binary: str) -> tuple[int, ...] | None:
    """Version ``binary --version`` prints at the start of a line, or ``None`` when unreadable.

    A binary that cannot be executed, exits non-zero, or prints no version at the start of a
    line reads as ``None``.
    """
    from lionhub.providers._cli_subprocess import command_env

    if binary in _cli_versions:
        return _cli_versions[binary]
    env = command_env()
    try:
        proc = subprocess.run(  # noqa: S603 -- the resolved CLI binary and a literal flag, no shell
            [binary, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    found = re.search(r"^\s*(\d+)\.(\d+)\.(\d+)\b", proc.stdout, re.MULTILINE)
    if not found:
        return None
    version = tuple(int(n) for n in found.groups())
    _cli_versions[binary] = version
    return version


def check_claude_cli_floor(binary: str) -> None:
    """Refuse a Claude CLI older than ``CLAUDE_CLI_FLOOR`` or whose version cannot be read."""
    version = _cli_version(binary)
    floor = ".".join(str(n) for n in CLAUDE_CLI_FLOOR)
    if version is None:
        raise _refusal(
            f"child_sandbox: cannot read the version of {binary!r}; the sandbox needs "
            f"claude >= {floor}"
        )
    if version < CLAUDE_CLI_FLOOR:
        raise _refusal(
            f"child_sandbox: claude {'.'.join(map(str, version))} is older than {floor} and would "
            "ignore the sandbox settings; upgrade it"
        )


def check_sandbox_backend() -> None:
    """Refuse a host on which Claude Code's sandbox has no backend.

    Native Windows has none. Linux and WSL2 need ``bwrap`` (bubblewrap) and ``socat`` on PATH.
    macOS needs nothing extra. Any other platform has no backend. Call it only when the policy
    is enabled: a disabled policy never asks the CLI for a sandbox.
    """
    if sys.platform == "win32":
        raise _refusal(
            "child_sandbox: Claude Code's sandbox has no backend on native Windows, so a child "
            "cannot run confined here; use WSL2 with bubblewrap (`bwrap`) and `socat` installed"
        )
    if sys.platform == "linux":
        missing = [p for p in _LINUX_BACKEND_PROGRAMS if shutil.which(p) is None]
        if missing:
            raise _refusal(
                "child_sandbox: Claude Code's sandbox on Linux and WSL2 needs bubblewrap (`bwrap`) "
                f"and `socat` on PATH; missing: {', '.join(missing)}"
            )
    elif sys.platform != "darwin":
        raise _refusal(
            f"child_sandbox: Claude Code's sandbox has no backend on {sys.platform}, so a child "
            "cannot run confined here"
        )
