- **A mention means the document at its whole address, not any document with that
  slug.** Slugs are unique per creator, but
  `opencontractserver/utils/mention_parser.py::link_message_to_resources` looked the
  document up by its slug alone, without asking whether the author of the message may
  read it. A message could be linked to someone else's private document, and was linked
  to nothing if two creators used the slug. The document is now found by the slugs of
  its creator, or of its corpus and that corpus' creator, as the author of the message
  (`documents/services/addresses.py::DocumentAddressService.resolve`, shared with the
  queries `documentBySlugs` and `documentInCorpusBySlugs`). Annotations are linked under
  the same condition. With several documents in a message, the first one in the text is
  linked; it was an arbitrary one.
- **`mentionedResources` tells corpuses and documents with the same slug apart** by the
  creator in the link (`config/graphql/conversation_types.py::resolve_mentions_for_user`).
  A reader who could open two of them got the details of an arbitrary one.
- **A mention shows and opens the document that its link names.** `mentionedResources`
  has a new field `link`, the path as the message has it, and
  `frontend/src/utils/mentionLink.ts::findMentionedResource` compares that. It went by
  the slug, so with two documents `lease` in a message both chips opened the same one.
  The server leads a reader through a corpus only if the address there opens that very
  document (`DocumentAddressService.corpuses_leading_to`), no longer counts trashed or
  superseded entries, and names documents that the reader can read through the corpus.
