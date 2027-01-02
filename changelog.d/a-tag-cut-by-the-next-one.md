### Fixed

- An answer in which the model repeats one slip to its length limit is read in a time that grows with its length. Two thousand unclosed `OUT{`
  held the event loop for two seconds, and twice as many for four times as long. The same holds for tags without their end, for heredocs
  without their closing line and for a call with many blank lines.
- A tag that is cut before its `>` no longer takes with it what comes next. In `<lact a>f(x=1)</lact`, then `<lact b>g(x=2)</lact>`, the second call was
  dropped without a word, and now both are made. An opening tag that is cut could take `OUT{}` with it. It ends now where the next tag, `OUT{}` or the
  end of the text begins, and the model is told of it. A closing tag that is cut closes, so a call whose `</lact` ends the answer is made.
