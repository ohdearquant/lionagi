### Added

- `web_fetch` takes `start`, which reads on in a page longer than `max_chars`. The line after a cut names it, and how long the text is. Nothing
  past the first 100,000 characters could be read.
- `web_fetch` reads every type that ends in `+json` or `+xml`, such as a feed. They were refused.

### Fixed

- `web_fetch` keeps the indentation of the lines of `<pre>`. Code on a page reached the model without it.
- The cells of a table are set apart by `|`, and captions, summaries and other blocks stand on lines of their own. Their texts ran together, `Name` and
  `Type` as `NameType`.
- A page whose `Content-Type` names no encoding is read in the one that its first bytes mark, as those of UTF-16 do, or that its `<meta>` or its XML line
  names. It was read as UTF-8, and its letters became `�`. Names such as `gb2312` and `iso-8859-1` stand for the larger sets that browsers read them as.
