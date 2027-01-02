### Added

- `write`, a tool of `lionagi.handlers.builtin` that makes a file, with the directories it needs, or
  replaces one whole. `edit` only changes a file that is there, so a model could not make one. It is in
  `BUILTIN`, and a program that lists its tools by name adds it to the list. `LocalTree.write` makes the
  directories too, and a file it makes has the mode the umask leaves.
- `edit` takes `replace_all`, as the editor tool of 1.x did. Without it a text that occurs more than once
  is still refused.
- `builtin` takes `env`, the whole environment of the lines of `bash`. They had ten variables of the process and
  a program could give them no other.

### Fixed

- `read_lines` with an `end` before its `start` is an error. It answered with a heading and no lines.
