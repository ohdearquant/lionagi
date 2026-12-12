# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The agent roster: which profile names exist here, and what one of them runs.

Both verbs call ``load_agent_profile``/``build_agent_profile_catalog`` from
:mod:`lionhub.orchestration.spawn` — the same functions ``li agent -a NAME`` uses
— rather than reading the profile files a second time, so a verb's answer
never drifts from what a submitted run actually does.

Resolution reads the working directory live (git root, then up, then
``~/.lionagi/``), and a submitted run's directory is the ``cwd`` argument, not
this server's — so both verbs take and resolve under the same ``cwd``.
Precedence is whole-file: the first file found wins outright (no field
merging), so the winner is ``source`` and every displaced file is ``shadowed``.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any

__all__ = ("profile_list", "profile_show")


@contextmanager
def _resolving_under(cwd: str | None):
    """Run the resolver with the working directory a submitted run would have.

    Process-wide chdir, safe only because everything between the two calls is
    synchronous — an op that never awaits can't interleave with another.
    """
    if cwd is None:
        yield
        return
    previous = os.getcwd()
    os.chdir(Path(cwd).expanduser())
    try:
        yield
    finally:
        os.chdir(previous)


def _scope(lionagi_dir: Path) -> str:
    return "global" if lionagi_dir == Path.home() / ".lionagi" else "project"


def _trust_mark(lionagi_dir: Path, mark: bool) -> dict[str, bool]:
    """``{"trusted": ...}`` for a project entry while the gate is on, else nothing.

    With ``lionagi_dir_trust.gate`` set to ``mcp`` a submitted run refuses a project profile from
    an untrusted directory (ADR-0088 Amendment 2), so the catalog says which ones it would refuse.
    With the gate off the field is absent and the output is what it was.
    """
    if not mark or _scope(lionagi_dir) != "project":
        return {}
    from lionagi._lionagi_dir_trust import is_trusted

    return {"trusted": is_trusted(lionagi_dir)}


def _roots() -> list[dict[str, Any]]:
    """The agent directories the resolver would search, in the order it searches them.

    A root with no ``agents/`` subdirectory is still listed, marked absent, so
    a caller can tell why an expected name is missing rather than getting a
    silently shorter list.
    """
    from lionagi._paths import find_lionagi_dirs

    return [
        {
            "path": str(d / "agents"),
            "scope": _scope(d),
            "exists": (d / "agents").is_dir(),
        }
        for d in find_lionagi_dirs()
    ]


def _placement(name: str) -> dict[str, Any]:
    """Every file *name* itself resolves to, in resolution order — the first one runs.

    Built from the same per-directory candidates, walked in the same order and
    narrowed by the same spelling rule as ``load_agent_profile``, so the file
    named here is the file that was actually read.

    ``match``: ``exact`` is spelled as the caller asked; ``separator_fallback``
    means the other separator spelling answered instead (still what a run
    would read, but worth knowing before editing that file). ``ambiguous``
    means the resolver refuses rather than ranks — a directory declaring the
    name under both separators, with neither spelled as asked, raises instead
    of picking a winner; those files are listed unordered and the walk stops.
    """
    from lionagi._lionagi_dir_trust import gate_setting
    from lionagi._paths import find_lionagi_dirs
    from lionhub.orchestration.spawn import _profile_path_candidates, _resolve_plugin_profile_path

    mark = gate_setting() == "mcp"
    found: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    refused = False
    if "/" not in name:
        for d in find_lionagi_dirs():
            # Every candidate in the root, not just the winning one — grouped
            # by spelling, since '-'/'_' only substitute when the asked
            # spelling is absent, so both can independently resolve.
            declared: dict[str, list[Path]] = {}
            for path in _profile_path_candidates(d / "agents", name):
                if path.is_file():
                    declared.setdefault(path.stem, []).append(path)
            if name in declared:
                found.extend(
                    {
                        "path": str(path),
                        "scope": _scope(d),
                        "match": "exact",
                        **_trust_mark(d, mark),
                    }
                    for path in declared[name]
                )
                continue
            if len(declared) > 1:
                ambiguous.extend(
                    {"path": str(path), "scope": _scope(d), **_trust_mark(d, mark)}
                    for paths in declared.values()
                    for path in paths
                )
                if not found:
                    refused = True
                    break
                continue
            found.extend(
                {
                    "path": str(path),
                    "scope": _scope(d),
                    "match": "separator_fallback",
                    **_trust_mark(d, mark),
                }
                for paths in declared.values()
                for path in paths
            )
    if not refused:
        plugin_path = _resolve_plugin_profile_path(name)
        if plugin_path is not None:
            found.append({"path": str(plugin_path), "scope": "plugin", "match": "exact"})
    return {
        "source": found[0] if found else None,
        "shadowed": found[1:],
        "ambiguous": ambiguous,
    }


_PLACEMENT_FIELDS = ("source", "shadowed", "ambiguous")


def _record_placement(name: str) -> dict[str, Any]:
    """The placement a reply carries when it was not asked for anything narrower.

    ``match`` and ``ambiguous`` are reachable only by naming them in
    ``fields``, so an unreshaped reply keeps the keys it has always had.
    """
    placement = _placement(name)
    source = placement["source"]
    return {
        "source": None if source is None else {k: v for k, v in source.items() if k != "match"},
        "shadowed": [
            {k: v for k, v in entry.items() if k != "match"} for entry in placement["shadowed"]
        ],
    }


# Reported by ``profile_config`` only when a profile declares them (presence is
# meaningful there — see its docstring), so a blank profile's own output never
# carries them. The projection schema still has to name them: a caller can only
# ask for ``resolved.idle_timeout`` on a profile that DOES declare one if the
# field is recognised on every profile, declaring or not. A narrowed
# ``resolved.workload`` of None is a heavy profile, the default.
_OPTIONAL_RESOLVED_FIELDS = ("idle_timeout", "workload")


def _resolved_fields() -> tuple[str, ...]:
    """The keys a resolved block carries, asked of the function that builds one
    (not a second hardcoded list, which could drift from it) plus the fields a
    profile may or may not carry, so the schema recognises them either way."""
    from lionhub.orchestration.spawn import AgentProfile, profile_config

    # Both optional account-integration fields and the settings containment set,
    # so the keys profile_config adds only when set are listed too.
    base = tuple(
        profile_config(
            AgentProfile(
                name="",
                contain_account_integrations=True,
                account_connectors=("github",),
                contain_user_settings=True,
            )
        )
    )
    extra = tuple(field for field in _OPTIONAL_RESOLVED_FIELDS if field not in base)
    return base + extra


def _parse_fields(
    fields: list[str],
) -> tuple[set[str], tuple[str, ...] | None, bool]:
    """Split a requested field list into per-profile keys and resolved sub-keys.

    The third value says whether the whole resolved block was asked for:
    naming it returns exactly what the loader produced, while naming
    individual sub-keys reports an absent optional field as None.

    An unrecognised field is refused by name rather than silently dropped —
    otherwise a typo reads as "profile doesn't declare this", a wrong answer.
    """
    resolved_fields = _resolved_fields()
    keys: set[str] = set()
    sub: list[str] = []
    whole_resolved = False
    for field in fields:
        if field in _PLACEMENT_FIELDS:
            keys.add(field)
        elif field == "resolved":
            whole_resolved = True
        elif field.startswith("resolved.") and field[len("resolved.") :] in resolved_fields:
            sub.append(field[len("resolved.") :])
        elif field != "name":
            known = ", ".join(
                (
                    "name",
                    *_PLACEMENT_FIELDS,
                    "resolved",
                    *(f"resolved.{f}" for f in resolved_fields),
                )
            )
            raise ValueError(f"unknown profile field {field!r}; known fields are: {known}")
    if whole_resolved:
        return keys, resolved_fields, True
    return keys, tuple(sub) if sub else None, False


def _profile_entry(
    name: str,
    config: dict[str, Any],
    selected: set[str],
    resolved_fields: tuple[str, ...] | None,
    *,
    projected: bool,
    whole_resolved: bool = False,
) -> dict[str, Any]:
    """One row of the list, either whole or narrowed to the fields asked for."""
    if not projected:
        return {"name": name, **_record_placement(name), "resolved": config}
    entry: dict[str, Any] = {"name": name}
    if selected:
        entry.update({k: v for k, v in _placement(name).items() if k in selected})
    if resolved_fields is not None:
        # `.get`, not `[...]`: an optional field the profile doesn't declare is
        # absent from `config` itself — reported as None here rather than
        # raising, since the schema recognises the field regardless of whether
        # this particular profile set it.
        if whole_resolved:
            entry["resolved"] = config
        else:
            entry["resolved"] = {k: config.get(k) for k in resolved_fields}
    return entry


def profile_list(
    *,
    cwd: str | None = None,
    names: list[str] | None = None,
    fields: list[str] | None = None,
) -> dict[str, Any]:
    """Every profile name ``agent.submit`` would accept here, and what each resolves to.

    ``names``/``fields`` narrow the reply, not the work — the roster resolves
    the same way regardless. ``name`` is always present on a projected profile
    even when ``fields`` doesn't ask for it, since rows that can't be told
    apart are unusable rather than merely smaller.
    """
    from lionhub.orchestration.spawn import build_agent_profile_catalog

    selected, resolved_fields, whole_resolved = (
        (set(), None, False) if fields is None else _parse_fields(fields)
    )
    with _resolving_under(cwd):
        refused: dict[str, str] = {}
        catalog = build_agent_profile_catalog(refused)
        if names is not None:
            wanted = set(names)
            catalog = {name: config for name, config in catalog.items() if name in wanted}
        profiles = [
            _profile_entry(
                name,
                config,
                selected,
                resolved_fields,
                projected=fields is not None,
                whole_resolved=whole_resolved,
            )
            for name, config in sorted(catalog.items())
        ]
        return {
            "cwd": os.getcwd(),
            "roots": _roots(),
            "profiles": profiles,
            "count": len(profiles),
            **(
                {"refused": [{"name": k, "reason": v} for k, v in sorted(refused.items())]}
                if refused
                else {}
            ),
        }


def profile_show(name: str, *, cwd: str | None = None) -> dict[str, Any]:
    """What one named profile resolves to, and which file it came from.

    A name nothing declares raises ``FileNotFoundError`` from the loader itself,
    carrying the loader's own list of what is available.
    """
    from lionhub.orchestration.spawn import load_agent_profile, profile_config
    from lionhub.providers.google._agy_models import _cli_model_report

    with _resolving_under(cwd):
        profile = load_agent_profile(name)
        resolved = profile_config(profile)
        cli_model = _cli_model_report(profile.model, profile.effort, resolved)
        return {
            "cwd": os.getcwd(),
            "name": name,
            **_record_placement(name),
            "resolved": resolved,
            **({"cli_model": cli_model} if cli_model is not None else {}),
            # Frontmatter keys with no runtime meaning, by name only — not a
            # second route to their contents.
            "declared_extra_keys": sorted(profile.extra),
        }
