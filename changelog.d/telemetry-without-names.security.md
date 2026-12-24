- **Usage statistics no longer name corpuses or documents.** With `TELEMETRY_ENABLED`
  on, which is the default outside the lite profile and the desktop app, every MCP
  tool call and resource read sent PostHog the slug of the corpus and the document,
  and requests to a corpus endpoint sent it in the address. Slugs are made from
  titles and can name a client or a matter. The events now have only the tool, the
  kind of resource or `/mcp/corpus` (`opencontractserver/mcp/telemetry.py`,
  `opencontractserver/mcp/server.py::MCP_SCOPED_PATH`), so dashboards can no longer
  be split by corpus or document. Events that were already sent are not changed.
- `docs/telemetry/Backend.md` now lists every backend event, and says to set
  `TELEMETRY_IP_SALT`: the default is public.
