# Release Notes Standard

**Purpose**: what the notes of a lionagi release contain, how they are written, where they live, and the check that holds a release to them.

Cross-references: [deprecation-policy.md](deprecation-policy.md), [`changelog.d/README.md`](https://github.com/ohdearquant/lionagi/blob/main/changelog.d/README.md)

---

## 1. Where the notes live

Every release has one file, `docs/releases/v<version>.md`, added by the pull request that sets the version. The GitHub release body is that file, published with `gh release create v<version> --notes-file docs/releases/v<version>.md`. Nothing is typed into the release page by hand, and a published body is corrected by changing the file and running `gh release edit v<version> --notes-file` on it.

A beta or release candidate, such as 2.0.0b1, is published with `--prerelease`, so that the last final version stays the one GitHub calls the latest. Once 2.0.0 is final, a 1.x release is published with `--latest=false`.

`CHANGELOG.md` is the input, not the notes. The folded `## [<version>]` section lists every merged change in pull request order under Keep a Changelog headings. The notes are written from it for a person deciding whether and how to upgrade.

Between releases the version may end in `.dev0`, as `2.0.0.dev0` does on the way to 2.0.0. The notes of that next release are then kept in `docs/releases/v2.0.0.md` with `**Date**: not released yet`, and the pull request that sets the final version writes the day.

## 2. Shape

In this order:

1. `# lionagi v<version>` as the first line.
2. `**Date**: YYYY-MM-DD` and `**Previous**: v<previous version>`, one per line.
3. The install line in a `bash` code block.
4. `## Upgrading from <previous version>`, when a reader has to do or check something. One bullet per item, the action first. Leave the section out when there is nothing to do; never write an empty one.
5. `## Changelog`, with `###` sections named for what the reader cares about. Use the areas the release touched (for example `Provider CLIs`, `Changed behaviour`, `Added`, `Fixes`, `Documentation`), not the three changelog headings alone.
6. `### Project` last, one paragraph, for CI, lint, refactors and anything else a user of the package never sees.
7. `**Full changelog**:` with the compare link for the two tags.

## 3. Bullets

- A bullet starts with a bold lead that names the thing in the reader's words, then says what it does now. Say what it did before only when the reader may depend on the old behaviour.
- A bullet ends with a link to every pull request it describes, written `([#1234](https://github.com/ohdearquant/lionagi/pull/1234))`.
- Changes to one subject are one bullet with several links, not several bullets.
- Name commands, settings, paths and error names exactly, in backticks.
- A change that widens what a process can read, write or reach says what is exposed, in the same bullet.
- No hard line wraps. One paragraph or one bullet is one line, whatever its length.

## 4. What stays out

- How the change was reviewed, tested or produced, and who or what produced it.
- A change that was merged and reverted inside the same release.
- Promises about a later release, except a removal date required by the deprecation policy.

## 5. The check

`tests/docs/test_release_notes.py` runs in the documentation job on every pull request. It fails when:

- the version in `pyproject.toml`, without its `.dev0`, has no `docs/releases/v<version>.md` (versions before 1.1.0 are exempt);
- a notes file does not open with its title, date and previous-version lines, or lacks `## Changelog`;
- the notes of the version in development give a day, or any other notes give none;
- a bullet under `## Upgrading` or `## Changelog` has no bold lead;
- a bullet or paragraph under `## Changelog` links no pull request;
- a bullet is continued on a second line.

So a pull request that sets a new version cannot merge without notes in this shape. The check reads structure only. Whether the notes are true and useful is read by the person who publishes the release, as a user would read them, before the release is created.
