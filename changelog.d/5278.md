### Fixed

- With `LIONAGI_PROJECT_SEARCH_ROOT` set, a project directory written with a `..` after a link
  is now judged by where it resolves. Before, the `..` was removed as text first, so
  `inside/link/..` counted as `inside` and read the root's settings even when the link led
  outside the root.
