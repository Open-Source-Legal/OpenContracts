- **Every installation hashes client addresses with a random salt of its own.** The
  usage statistics of MCP requests have a hash of the client's IP address. It was
  made with a default salt that is public, so whoever could read the events could
  look the address up, unless `TELEMETRY_IP_SALT` was set. The default is now a random
  salt in the installation's database (`Installation.telemetry_ip_salt`, migration
  `users/0034`; `opencontractserver/mcp/telemetry.py::_hash_ip`), which is never
  sent. A salt that you set yourself is still used. Without one, every client gets a
  new hash after the upgrade and counts as new once. Events that were already sent
  are not changed.
