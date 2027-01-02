### Changed

- **`load_mcp_tools` takes a server at an `http://` address**, when `mcp_security` allows addresses. It refused one on this machine too, such as `http://localhost:3000/mcp`. What is sent over plain http to another machine can be read on the way, a credential in `headers` too.
