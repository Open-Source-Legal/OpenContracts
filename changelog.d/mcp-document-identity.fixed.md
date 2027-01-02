- **MCP clients can read every document of a corpus, also when two share a slug.** Document slugs are unique per
  creator only, and everyone who can write to a corpus can add documents to it. When two people each added an
  "NDA", `get_document_text`, `list_annotations`, `list_relationships`, `list_threads` and the `document://` and
  `annotation://` resources failed for both with Django's `get() returned more than one Document`.
  - The tools take an optional `document_creator_slug`, and resource URIs take
    `{document_creator_slug}:{document_slug}` in place of `{document_slug}`
    (`CorpusDocumentService.get_corpus_document_by_slug`, `opencontractserver/corpuses/services/corpus_documents.py`).
  - `list_documents`, `search_corpus`, `get_document_text` and the `document://` resource return
    `document_creator_slug`.
  - A slug alone still works when it matches one document that the caller can read. When it matches several, the error
    lists how to name each of them. Documents that the caller cannot read are never counted or mentioned.
  - `resources/list` on a corpus-scoped endpoint gave both documents the same URI. Each now has its own.
  - The list of matches in that error, for documents and for corpuses, goes to the caller only. It no longer reaches the
    application log.
  - `llms-full.txt` lists the fields that a `search_corpus` hit really has.
  - No migration: the creator and the slug of a document were unique together already. See "Naming a Document" in
    `docs/mcp/README.md`.
