### Changed

- **`load_mcp_tools` takes a server on this machine at an `http://` address**, such as `http://localhost:3000/mcp`, when `mcp_security` allows addresses. It refused one. What is sent over plain http to another machine can be read on the way, a credential in `headers` too, so such a server is taken only when `url_allowlist` has it as `"http://<host>"`. `OLLAMA_API_KEY` is no longer filled into a `url` or `headers`, as no other provider's key is.
