### Added
- The Studio daemon can read its bearer token from an open file descriptor (`LIONAGI_STUDIO_AUTH_TOKEN_FD`) or from a file only its user can read (`LIONAGI_STUDIO_AUTH_TOKEN_FILE`), read once at startup. The sandboxes of the agents and commands it runs deny reading that file, and on Linux the daemon then marks itself non-dumpable.

### Changed
- A daemon given its token through `LIONAGI_STUDIO_AUTH_TOKEN` logs a warning naming the two other sources. It refuses to start with more than one source set.
