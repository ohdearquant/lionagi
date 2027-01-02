### Fixed

- **A run waits for the tool calls that were made on it from outside, as by a command-line agent.** They were cancelled when it ended and not waited for, so a tool could still be at work after the run was over, and its result was missing in the stored run.
