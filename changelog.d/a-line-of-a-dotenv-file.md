### Fixed

- A line of a dotenv file that is neither a name nor `NAME=value`, or whose quote is not closed, is logged as a warning with the file and the line's number,
  once. Its text is not shown. It was skipped without a word, and the key it was meant to set was then reported as missing.
