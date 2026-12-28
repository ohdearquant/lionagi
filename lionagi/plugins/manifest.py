# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Plugin manifest schema: a declarative, pure-data description of a plugin bundle.

Parsing a manifest imports nothing and executes nothing — every reference to
bundle code (``target``/``module`` strings) is a bundle-relative path resolved
only when that specific capability is later activated. See ``registry.py`` for
the two-stage discovery/activation split.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = (
    "Capabilities",
    "HookCommand",
    "HookMatcher",
    "ManifestError",
    "PluginManifest",
    "ProviderCapability",
    "ToolCapability",
    "parse_manifest",
    "parse_tool_target",
)

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_CALLABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?(?:\.post(\d+))?(?:\.dev(\d+))?")
_BOUND_RE = re.compile(r"\s*(~=|==|!=|<=|>=|<|>)\s*(\S+?)(\.\*)?\s*")
_Suffix = tuple[tuple[str, int], int, tuple[int, int]]
_Version = tuple[tuple[int, ...], _Suffix]
# What stands for no a, b or rc: after each of them, or before each of them in a version that is only a `dev`.
_FINAL, _ONLY_DEV = ("z", 0), ("", 0)


def _parts(version: str) -> _Version:
    """A version in the order of its releases: its numbers without zeros at the end, then what follows them.

    2.0.dev1 is before 2.0a1.dev1, that before 2.0a1, that before 2.0, and that before 2.0.post1. An epoch
    (`1!2.0`), a local part (`2.0+here`) and other spellings (`v2.0`, `2.0-beta1`) are refused.
    """
    match = _VERSION_RE.fullmatch(version)
    if match is None:
        raise ValueError(f"{version!r} is not a version like 2.0.0 or 2.0.0b1")
    numbers = [int(n) for n in match[1].split(".")]
    while len(numbers) > 1 and not numbers[-1]:
        numbers.pop()
    _, letter, count, post, dev = match.groups()
    if letter:
        before = (letter, int(count))
    else:
        before = _ONLY_DEV if dev and not post else _FINAL
    return tuple(numbers), (before, int(post) if post else -1, (0, int(dev)) if dev else (1, 0))


def _bounds(text: str) -> list[tuple[str, _Version, tuple[int, ...]]]:
    """The bounds of a range like `>=1.5,<3`: the operator, the version, and for `~=` and `.*` the numbers it begins with."""
    bounds = []
    for part in text.split(","):
        if not part.strip():
            continue
        match = _BOUND_RE.fullmatch(part)
        written = match and _VERSION_RE.fullmatch(match[2])
        if not written:
            raise ValueError(f"invalid lionagi version specifier {text!r}: {part.strip()!r}")
        operator, begins = match[1], [int(n) for n in written[1].split(".")]
        if match[3]:
            if operator not in ("==", "!=") or written[0] != written[1]:
                raise ValueError(f"invalid lionagi version specifier {text!r}: {part.strip()!r}")
            operator += "*"
        elif operator == "~=":
            if len(begins) < 2:
                raise ValueError(f"invalid lionagi version specifier {text!r}: {part.strip()!r}")
            begins.pop()
        bounds.append((operator, _parts(match[2]), tuple(begins)))
    return bounds


def _admits(version: _Version, operator: str, bound: _Version, begins: tuple[int, ...]) -> bool:
    """Whether `version` is within one bound, as pip reads it: 2.0.0b1 is before 2.0.0 and is not within `<2`."""
    numbers = version[0] + (0,) * (len(begins) - len(version[0]))
    alike = numbers[: len(begins)] == begins
    before, post, (no_dev, _) = bound[1]
    match operator:
        case "==*":
            return alike
        case "!=*":
            return not alike
        case "~=":
            return alike and version >= bound
        case "==":
            return version == bound
        case "!=":
            return version != bound
        case "<=":
            return version <= bound
        case ">=":
            return version >= bound
        case "<":  # none of the early versions of a version that is not early itself
            if before == _FINAL and no_dev:
                bound = (bound[0], (_ONLY_DEV if post < 0 else _FINAL, post, (0, 0)))
            return version < bound
        case _:  # 2.0.post1 is not within `>2.0`, and is within `>2.0b1`
            of_bound = version[0] == bound[0] and version[1][0] == before
            return version > bound and (post >= 0 or not no_dev or not of_bound)


def parse_tool_target(target: str, *, label: str = "tool target") -> tuple[str, str]:
    """Split a bundle-relative ``path.py:callable`` reference into ``(path, callable)``.

    The single parser both declared-file collection (``discovery.py``) and
    activation (``registry.py``) must use. Exactly one ``:`` is required (no
    ambiguity between first/last colon), and the callable part must be a
    plain Python identifier.
    """
    parts = target.split(":")
    if len(parts) != 2:
        raise ValueError(
            f"{label} {target!r} must have exactly one ':' separator ('relative/path.py:callable')"
        )
    path_part, callable_name = parts
    if not path_part or not callable_name:
        raise ValueError(f"{label} {target!r} must be 'relative/path.py:callable'")
    if not _CALLABLE_NAME_RE.match(callable_name):
        raise ValueError(
            f"{label} {target!r} callable {callable_name!r} must be a plain Python identifier"
        )
    return path_part, callable_name


class ManifestError(ValueError):
    """A ``plugin.yaml`` failed schema validation.

    Carries the manifest path so callers can produce a diagnostic naming the
    file (and, where known, the offending field) rather than a bare pydantic
    traceback.
    """

    def __init__(self, path: Path | str, message: str) -> None:
        self.path = Path(path)
        self.message = message
        super().__init__(f"{self.path}: {message}")


def _reject_unknown_x_prefixed(data: Any, *, where: str) -> Any:
    """Drop top-level ``x-``-prefixed keys (reserved for vendor/user annotation)."""
    if not isinstance(data, dict):
        raise ManifestError("<manifest>", f"{where} must be a mapping, got {type(data).__name__}")
    return {k: v for k, v in data.items() if not k.startswith("x-")}


class ToolCapability(BaseModel):
    """``capabilities.tools[]`` — a bundle-relative ``module.py:callable`` reference."""

    model_config = ConfigDict(extra="forbid")

    name: str
    target: str

    @field_validator("target")
    @classmethod
    def _validate_target(cls, v: str) -> str:
        parse_tool_target(v, label="tool target")
        return v


class HookCommand(BaseModel):
    """A single ``hooks_external`` command entry: an argv-list external command reference.

    Declared here as pure data only — parsing a manifest never executes or
    wires up the referenced command; that is a separate mechanism this
    package does not implement.
    """

    model_config = ConfigDict(extra="forbid")

    type: str = "command"
    command: list[str]

    @field_validator("command")
    @classmethod
    def _non_empty_argv(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("hook command argv must not be empty")
        return v


class HookMatcher(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matcher: str
    hooks: list[HookCommand]


class ProviderCapability(BaseModel):
    """``capabilities.providers[]`` — a bundle-relative provider module, which lionagi 1.x
    imports. lionagi 2 reads the row, so one bundle serves both, and imports nothing for it."""

    model_config = ConfigDict(extra="forbid")

    module: str


class Capabilities(BaseModel):
    """``capabilities:`` block: tools, external hooks, agent profiles, playbooks,
    providers — plus pack files as data."""

    model_config = ConfigDict(extra="forbid")

    tools: list[ToolCapability] = Field(default_factory=list)
    hooks_external: dict[str, list[HookMatcher]] = Field(default_factory=dict)
    agents: list[str] = Field(default_factory=list)
    playbooks: list[str] = Field(default_factory=list)
    providers: list[ProviderCapability] = Field(default_factory=list)
    packs: list[str] = Field(default_factory=list)


class PluginManifest(BaseModel):
    """``plugin.yaml`` — the declarative capability manifest for a plugin bundle."""

    model_config = ConfigDict(extra="forbid")

    name: str
    version: str
    description: str = ""
    lionagi: str
    capabilities: Capabilities = Field(default_factory=Capabilities)

    @model_validator(mode="before")
    @classmethod
    def _drop_vendor_keys(cls, data: Any) -> Any:
        return _reject_unknown_x_prefixed(data, where="manifest")

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError(
                f"invalid plugin name {v!r}: must match {_NAME_RE.pattern!r} "
                "(lowercase alnum + hyphens, max 32 chars, starting with alnum)"
            )
        return v

    @field_validator("lionagi")
    @classmethod
    def _validate_specifier(cls, v: str) -> str:
        _bounds(v)
        return v

    def is_compatible(self, installed_version: str) -> bool:
        """True if *installed_version* satisfies this manifest's ``lionagi:`` range."""
        version = _parts(installed_version)
        return all(_admits(version, *bound) for bound in _bounds(self.lionagi))


def parse_manifest(path: Path) -> PluginManifest:
    """Parse and validate a ``plugin.yaml`` file at *path*.

    Raises ``ManifestError`` (naming the file and, where pydantic can localize
    it, the offending field) on any schema violation. Never imports or
    executes anything the manifest references.
    """
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ManifestError(path, f"invalid YAML: {exc}") from exc
    except OSError as exc:
        raise ManifestError(path, f"could not read manifest: {exc}") from exc

    if not isinstance(raw, dict):
        raise ManifestError(path, f"manifest must be a YAML mapping, got {type(raw).__name__}")

    try:
        return PluginManifest.model_validate(raw)
    except Exception as exc:  # noqa: BLE001 — pydantic ValidationError, re-wrapped with path context
        raise ManifestError(path, str(exc)) from exc
