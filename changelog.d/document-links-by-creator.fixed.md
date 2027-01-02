- **Links open the document they were made for, also when two in a corpus share a slug.** Document slugs are unique per
  creator only, and everyone who can write to a corpus can add documents to it. When two people each added an "NDA",
  `/d/{user}/{corpus}/nda` always opened the older one. Clicking the newer one in the list of documents showed the other
  person's, and who could read it through the corpus only had no link to it at all.
  - Links into a corpus name the creator of the document: `/d/{user}/{corpus}/{document}?by={creator}`
    (`frontend/src/utils/navigationUtils.ts::getDocumentUrl`, `CentralRouteManager.tsx`). Links without `?by=` open what
    they always did. If the person named has no such document there, the answer is "not found", never another document.
  - `documentInCorpusBySlugs` and `ogDocumentInCorpusMetadata` take an optional `documentCreatorSlug`
    (`DocumentAddressService.resolve`, `opencontractserver/documents/services/addresses.py`). Link previews use it too
    (`cloudflare-og-worker`).
  - Mentions, links written by agents, citations and the links in an imported article follow the same rule. The next
    enrichment of a corpus adds `?by=` to the citations it has already.
  - `DocumentType.linkCorpus` is no longer null where an older document has the slug. People who work on a corpus can
    therefore mention every document in it, also one that they can read through the corpus only.
