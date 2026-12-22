- **An MCP client can name one corpus, and nobody can disturb it by reusing its
  slug.** Corpus slugs are unique per creator only, but the MCP server and
  `/api/search/` looked them up alone. A second readable corpus with the same slug
  made every call fail with `get() returned more than one Corpus`, and a shared link
  could lead to another user's public corpus.
  - Scoped endpoint `/mcp/corpus/{creator_slug}/{corpus_slug}/`, optional
    `creator_slug` on every tool that takes a `corpus_slug`, resource URIs such as
    `document://{creator_slug}/{corpus_slug}/{document_slug}`, and an optional
    `creator` on `/api/search/`. Corpus results, `list_public_corpuses` included,
    return `creator_slug`.
  - A corpus slug alone still means the caller's own corpus, or else the only one they
    can read. If several others match, the error lists the full forms (HTTP 409),
    naming only corpuses the caller can read.
  - The scoped server caches in `opencontractserver/mcp/server.py` are keyed by
    creator and corpus slug.
  - The lookup is `CorpusService.get_by_slug`
    (`opencontractserver/corpuses/services/corpus_service.py`).
  - The MCP button (`frontend/src/components/common/MCPShareButton.tsx`),
    `/llms.txt`, `/llms-full.txt` and `/.well-known/mcp.json` give the full form.
