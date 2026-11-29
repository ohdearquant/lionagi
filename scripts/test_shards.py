#!/usr/bin/env python3
"""Print the pytest arguments that select one CI shard of the test suite.

CI runs each Python version as several jobs, one per shard, because a hosted
runner has two physical cores and the whole suite in one job takes half an
hour. Each named shard in ``SHARDS`` lists the directories it runs. The
``REMAINDER`` shard runs every configured test root with those directories
ignored, so a test directory added later runs there rather than in no shard,
and the shards together always select the roots ``test_roots.py`` reads.

Usage: ``test_shards.py NAME`` prints one argument per line, each a path
relative to the repository or an ``--ignore=`` option naming one;
``test_shards.py --list`` prints the shard names.
"""

from __future__ import annotations

import sys
from pathlib import Path, PurePosixPath

if __package__:
    from .test_roots import TestRootConfigError, configured_test_roots
else:
    from test_roots import TestRootConfigError, configured_test_roots

#: The directories each named shard runs, relative to the repository. Sized
#: from per-directory test time summed over a whole run, so that no shard holds
#: much more than a third of the suite: ``tests`` is about 40% of it, the
#: lionhub ``serve`` and ``orchestration`` trees about 30%, and the remainder
#: (the rest of lionhub, ``state`` the largest part, and the Studio backend)
#: about 30%. Move a directory between shards when one grows past the others.
SHARDS: dict[str, tuple[str, ...]] = {
    "tests": ("tests",),
    "lionhub": (
        "lionhub/tests/lionhub_tests/serve",
        "lionhub/tests/lionhub_tests/orchestration",
    ),
}

#: The shard that runs everything the named shards do not.
REMAINDER = "rest"


class ShardConfigError(ValueError):
    """The shard table cannot split the configured test roots."""


def shard_names(shards: dict[str, tuple[str, ...]] = SHARDS) -> tuple[str, ...]:
    """Return every shard name, the remainder last."""
    return (*shards, REMAINDER)


def _within(path: str, ancestor: str) -> bool:
    return path == ancestor or path.startswith(ancestor + "/")


def _claimed_directories(
    root: Path, roots: tuple[str, ...], shards: dict[str, tuple[str, ...]]
) -> tuple[str, ...]:
    """Check the shard table against the project and return every named directory."""
    if REMAINDER in shards:
        raise ShardConfigError(f"{REMAINDER!r} is the remainder shard and cannot list directories")
    claimed: list[str] = []
    for name, paths in shards.items():
        if not paths:
            raise ShardConfigError(f"test shard {name!r} names no directory")
        for value in paths:
            path = PurePosixPath(value)
            if path.is_absolute() or ".." in path.parts or value != path.as_posix():
                raise ShardConfigError(f"test shard {name!r} has an invalid path {value!r}")
            if not (root / value).is_dir():
                raise ShardConfigError(f"test shard {name!r} names {value!r}, not a directory")
            if not any(_within(value, test_root) for test_root in roots):
                raise ShardConfigError(
                    f"test shard {name!r} names {value!r}, which is in no configured test root"
                )
            for other in claimed:
                if _within(value, other) or _within(other, value):
                    raise ShardConfigError(
                        f"{value!r} and {other!r} overlap, so a test would run twice"
                    )
            claimed.append(value)
    return tuple(claimed)


def shard_arguments(
    project_root: Path, name: str, shards: dict[str, tuple[str, ...]] = SHARDS
) -> tuple[str, ...]:
    """Return the repository-relative pytest arguments that select one shard."""
    root = project_root.resolve()
    roots = configured_test_roots(root)
    claimed = _claimed_directories(root, roots, shards)
    if name in shards:
        return shards[name]
    if name != REMAINDER:
        raise ShardConfigError(
            f"unknown test shard {name!r}; the shards are {', '.join(shard_names(shards))}"
        )
    arguments: list[str] = []
    for test_root in roots:
        if test_root in claimed:
            continue
        arguments.append(test_root)
        arguments.extend(f"--ignore={path}" for path in claimed if _within(path, test_root))
    if not arguments:
        # pytest given no path runs its configured testpaths, which is the
        # whole suite rather than nothing.
        raise ShardConfigError("the named shards take every test root, so the remainder is empty")
    return tuple(arguments)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--list"]:
        print("\n".join(shard_names()))
        return 0
    if len(args) != 1 or args[0].startswith("-"):
        print("usage: test_shards.py NAME | --list", file=sys.stderr)
        return 2
    try:
        arguments = shard_arguments(Path(__file__).resolve().parents[1], args[0])
    except (TestRootConfigError, ShardConfigError) as exc:
        print(f"test shards: {exc}", file=sys.stderr)
        return 1
    print("\n".join(arguments))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
