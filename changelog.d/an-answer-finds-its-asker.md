### Fixed

- **An answer from another actor goes to the run that asked, and is not lost.** It was looked up by the actor's name, so a second actor of that name took it, and the one that asked waited on. One that came while the asking run was being closed, or for a command that had been cancelled, was dropped. It is now a reply in the actor's inbox. An `Inbound` holds the run that asked as `asker`, and has no `origin_run` and no `origin_alias`.
