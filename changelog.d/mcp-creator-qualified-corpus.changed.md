- **Corpus entries in `/.well-known/mcp.json` have new keys:**
  `cite-{creator_slug}_{corpus_slug}` instead of `cite-{corpus_slug}`. Corpuses with
  the same slug used to overwrite each other's entry, and one with the slug
  `authenticated` replaced the `cite-authenticated` server
  (`opencontractserver/discovery/views.py::well_known_mcp`).
