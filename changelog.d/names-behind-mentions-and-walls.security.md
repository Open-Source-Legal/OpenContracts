- **A mention no longer says which corpus something is in.** Picking a document from the
  `@` menu wrote "Lease (in Acme v. Beta)" into the message, and the links to documents,
  annotations and corpus agents carried the corpus slug or title. Every reader of the
  thread saw that, also without access to the corpus. The corpus is now named only in a
  thread of that same corpus (`frontend/src/utils/mentionLink.ts`). Elsewhere the server
  tells it to readers who may open the corpus (`resolve_mentions_for_user`), and a click
  takes them there. A document link from elsewhere does not work for readers who can only
  read the document through its corpus. Messages that were already posted are unchanged.
- **The ingestion monitor respects ethical walls.** A superuser who is walled off from a
  matter still sees its rows and their status, but no title, file name, owner, email
  address or error text. The original of an uploaded document counts as part of the matter
  (`IngestionAdminService.behind_wall`,
  `config/graphql/ingestion_admin_queries.py`). Nothing changes while
  `WALLS_ENFORCE_WALLS` is off.
