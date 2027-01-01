### Changed

- **A web search and a page fetch run on the event loop, over `httpx`.** They took one of eight threads each, and a ninth call waited for one. Searches share lionagi's kept connections, so a second search of the same service opens none. Certificates are checked against the roots of `certifi`, as in every call of a model; `SSL_CERT_FILE` names others for a search, such as those of a private SearXNG.
- A cancelled search or fetch closes its connection at once. It went on in its thread until its time was up.
- A search provider refuses a key with a space, a line end or a character that is not ASCII when it is made. It was refused at the first search, by an error that quoted the key.

### Fixed

- A key that a search service repeated across the 300th character of an error was blanked only in part.
- An image address is refused when it has a backslash before a host that is not public, as in `http://127.0.0.1\@example.com/`. A browser reads that host as `127.0.0.1`.
- A page of `web_fetch` is asked for uncompressed, and one that comes compressed is refused before it is read.
