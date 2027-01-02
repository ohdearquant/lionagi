# Plugin trust

A lionagi plugin is a directory bundle under `.lionagi/plugins/<name>/` carrying
a `plugin.toml` manifest, which declares tools. None of them runs until a human has
explicitly trusted that exact content. This document covers how that trust is computed
and stored.

## Trust model

What is trusted is content ([ADR-0088](../adr/010-tools/ADR-0088-plugin-system.md) D2). `compute_trust_hashes()`
(`lionagi/plugins/trust.py`) hashes the values of the manifest and every file that a tool of it is in. `trust_plugin()`
puts these hashes into the user's settings, and `trust_state()` compares them when the plugins are read: `UNTRUSTED`
without a record, `CHANGED` when one hash is another, and `TRUSTED` when all are the same. There is no trust in a part of
a plugin.

The records are in the user's `settings.toml`, in `~/.lionagi` or the directory `LIONAGI_HOME` names, and never in a
project, which could otherwise trust the plugin it brings. The record of a plugin that was deleted stays. It is for the
same content, if that comes back.

`trust_plugin()` raises `FileNotFoundError` when a declared file cannot be read, since there is no content to trust.

## Settings lock

Everything that writes `settings.toml` goes through `locked_user_settings()`
(`lionagi/plugins/_user_settings.py`), a single exclusive POSIX lock (`flock`
on POSIX, `msvcrt.locking` on Windows) held for the entire read-modify-write.
That is the one choke point that makes concurrent writers safe: without it, a
writer's stale in-memory snapshot could silently clobber another writer's
change between its read and its write.

The context manager yields the parsed settings dict for the caller to mutate
in place, and writes back only if the dict actually changed — a no-op pass
touches neither the file's mtime nor a concurrent reader. It opens the file
with `O_CREAT` but deliberately never `O_TRUNC`: truncating before the lock is
held could blow away content a racing creator already committed, so
truncation only happens after the lock is acquired, immediately before the
rewrite.

`read_user_settings()` takes a shared lock for a point-in-time snapshot, safe
against a concurrent writer's truncate-then-rewrite. Two calls of it and a write between them
are not one step: whatever reads, changes and writes goes through `locked_user_settings()`.

The text is made before the file is emptied, so a value that TOML has no form for leaves the
file as it was. Comments in the file are not kept when it is written.
