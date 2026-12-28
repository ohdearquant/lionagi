# Plugin trust

A lionagi plugin is a directory bundle under `.lionagi/plugins/<name>/` carrying
a `plugin.toml` manifest. Nothing it declares — a tool, a hook, an agent
profile, a playbook — runs until a human has explicitly trusted that exact
content. This document covers how that trust is computed and stored. lionagi itself
uses the tools of an active plugin; the registry lists agent profiles and playbooks for a
program that wants them.

## Trust model

Trust is content-pinned, not declaration-pinned. `compute_trust_hashes()`
(`lionagi/plugins/trust.py`) hashes the canonical-JSON manifest plus every
file the manifest declares — tool/provider targets, hook binaries, agent
profile files, playbook files, pack data files. `trust_plugin()` persists
those hashes; `trust_state()` recomputes them on every load and returns
`CHANGED` the instant any one of them differs, `UNTRUSTED` if there's no
record at all, `TRUSTED` only when every hash still matches. There is no
partial trust — one changed file reverts the whole plugin.

Trust records live in `~/.lionagi/settings.toml`, always user-level, never
project-level. A repository cannot self-trust a plugin it carries by
committing a settings line; only the human on the machine approves. The
record also pins the bundle's resolved directory path, which is what garbage
collection checks for presence.

`gc_trust_records()` prunes a trust record only when its bundle directory is
confirmed gone — not when the manifest merely fails to parse. A `plugin.toml`
mid-edit or hit by a transient read error is not the same as uninstalled, and
losing its trust record over a blip would force re-approval for no reason.
The presence check also closes a resurrection path: without it, a stale
record for a genuinely removed bundle would silently re-trust a different
bundle that later reappears under the same name and happens to hash the same
— exactly what content-pinning exists to prevent.

`trust_plugin()` raises `FileNotFoundError` rather than trusting a partial
bundle: if a declared capability file can't be read, there's nothing to pin
a hash to, and trusting is pinning content — a bundle missing a file it
declares can't be trusted.

## Settings lock

Every mutator that touches `~/.lionagi/settings.toml` — GC, trust, plugin
enable/disable — goes through `locked_user_settings()`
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

## The files of 1.x

lionagi 1.x wrote the same settings to `settings.yaml` and read a manifest from `plugin.yaml`.
2.0 reads neither, and passes over neither in silence:

- A bundle that has only a `plugin.yaml` is listed as invalid, with the command that converts it. A
  warning gives the command once in a process.
- When a plugin with a valid `plugin.toml` is found and the settings directory has only a `settings.yaml`, `user_settings_path()`
  raises `SettingsNotConvertedError`, which names the command. The operation whose tool call asked
  ends with it (`lionagi/operations/act/act.py`). Without such a plugin a tool call does not read the settings.
- A `settings.yaml` or `settings.toml` in the `.lionagi` directory of a project is not read. A warning
  names it once in a process (`lionagi/plugins/discovery.py`).

The hash of a manifest is taken over its parsed values, so a plugin trusted in 1.x is still trusted
once its manifest and the settings are converted.
