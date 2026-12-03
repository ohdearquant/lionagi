### Fixed

- A codex launch with the network on is no longer refused on a host where codex's network
  proxy refuses every local socket. The probe's network-on socket check now passes when the
  child is refused the control socket as well as the denied one, as the network-off check
  already did, and the record names which case it saw. A host whose record failed that check
  runs `python -m lionhub.providers.openai.codex_sandbox_probe` again.
