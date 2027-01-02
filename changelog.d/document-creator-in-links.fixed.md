- **Every document in a corpus can be opened there, also when two share a slug.** Document slugs are unique per
  creator only, and everyone who can write to a corpus can add documents to it. When two people each added an "NDA",
  the corpus opened the older one whichever was clicked, and someone who could read the newer one only through the
  corpus had no address for it.
  - Links into a corpus now name the creator of the document: `/d/{corpus creator}/{corpus}/{document}?creator={slug}`
    (`getDocumentUrl` in `frontend/src/utils/navigationUtils.ts`, `opencontractserver/utils/frontend_paths.py`). That
    covers the document list, search results, extracts, research reports, mentions, links from agents, citations and
    the README of an imported corpus.
  - Links without `?creator=` keep opening what they open today: the oldest document with that slug that the reader
    can read there. A link that names a document which is gone or hidden gives "not found", never another document.
  - `documentInCorpusBySlugs` and `ogDocumentInCorpusMetadata` take an optional `documentCreatorSlug`, and
    `corpusVersions` returns one (`DocumentAddressService.resolve`, `opencontractserver/documents/services/addresses.py`).
    Previews of shared links follow it (`cloudflare-og-worker`). Deploy the worker after the backend.
  - `DocumentType.linkCorpus` no longer leaves out documents whose slug an older one has, and the @ menu of a corpus
    offers them to everyone who may mention them.
  - Citation links that are stored already get the creator the next time the references of their corpus are linked
    (`EnrichmentService.link_external_references`). No migration.
- **The document viewer no longer crashes for people who can read a document only through its corpus.** It asked for
  the summary without naming the corpus, got nothing and failed on it
  (`frontend/src/components/knowledge_base/document/floating_summary_preview/hooks/useSummaryVersions.ts`).
- **Documents that only their corpus opens can be reached from it in more places.** Sources in a corpus chat, pins on
  the corpus map, "Cited by" in the References panel and `create_markdown_link` looked a document up without its
  corpus and found nothing for someone without READ on the document itself
  (`frontend/src/hooks/useNavigateToDocumentById.ts`, `opencontractserver/llms/tools/core_tools/links.py`).
