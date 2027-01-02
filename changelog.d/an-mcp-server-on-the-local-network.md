### Changed

- **`MCPHTTPClient` takes plain `http://` to another machine**, such as a server on your own network or in another container. It took this machine alone. What is sent there can be read on the way, a credential in `headers` too.
