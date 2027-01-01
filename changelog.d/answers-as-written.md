### Added

- **`Branch.run(..., parts=True)` gives an answer as it is written.** The pieces come as `AnswerPart`, with the `text` and
  the number of the `attempt` at the answer, and the message follows them, whole, as before. Every provider that is reached
  over HTTP gives them. A call of a tool is in no part. Closing the run within an answer ends the request.
