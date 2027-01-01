### Fixed

- A process forked while a provider's host name is being looked up can look up that name itself. It waited on a thread it does not have.
