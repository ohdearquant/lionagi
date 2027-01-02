### Fixed

- A call that DeepSeek writes in its own markup is never taken for prose, nor run without its arguments. One whose name is no command's, such as
  `web-search`, or that is not closed, lost its markup, and the values of its arguments stood as the answer. One with a parameter that could not be
  read was made without it. Each is now a command that is refused, with the name and the text it came with, and the model is told. A call that is
  not closed ends where the next one, a `<lact>`, a `<lvar>` or `OUT{}` begins, and what begins there is read; the first was made with the arguments of both.
  One that follows a tag cut before its `>` is read: it was dropped with that tag, or given to the command under a name made of both.
- A native call from a model that was offered no tools is read as one from a model that was: without arguments it is made without any, and arguments
  that are no JSON object are refused. They were given to the command as `value`.
- The error of an MCP tool that failed and says why in its structured content alone holds that content. It was empty.
