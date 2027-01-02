### Changed

- The check of a Codex release reads at most 16 MiB of requests in all, and a connection still open when the
  check is over is closed with it. A request past the limit counts as one that cannot be read, and the release
  is not started.
- The factory of a catalog's `Provider` is always called with `max_input_tokens=`, None where no input ceiling
  is checked. It was left out there, so a factory of your own that does not take it must now do so.
