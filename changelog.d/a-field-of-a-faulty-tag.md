### Fixed

- A field whose `<lvar>` cannot be read counts as written. `<lvar report.body b The text</lvar>`, with its `>` left out, and a tag with a word too many or an alias that is none lost their value without a word when the output did not name it. The model is told now, and answers again.
- A reply that repeats `OUT{` with an escaped quote in it is read about nine times faster.
