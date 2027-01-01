### Fixed

- An image's address is checked without looking its host up, so making an instruction no longer waits on the network or holds up the event loop. An address that names a machine of the local network, in any spelling, is refused as before. A host name is no longer refused for what it resolves to: the provider fetches the image, not lionagi.
- A model with an input ceiling answers on a machine that can not download the `o200k_base` encoding. The tokens are estimated from the length of the text there; the request was refused before.
