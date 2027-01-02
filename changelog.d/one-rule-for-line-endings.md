### Changed

- `edit` has one rule for line endings, with `replace_all` and without: the text it finds is replaced, nothing else in the
  file changes, and a new line ends as the line the text begins on. In a file with mixed endings, several lines replaced at
  once each kept the ending of the line before them. An `old` with `\r\n` in it is found in a file that has it.

### Removed

- `reend` and `replace_once` of `lionagi.handlers.code`, which were steps of `edit`.
