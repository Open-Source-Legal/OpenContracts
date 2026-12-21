- **A private chat no longer feeds memory that other users' agents read.**
  With memory enabled on a corpus, every reader's private agent chat was
  summarised by a model and merged into one shared memory document, which was
  then injected into every other reader's agent prompt and returned by the
  `get_corpus_memory` tool. The only barrier was a prompt asking the model not
  to record specifics. Chats are now distilled into the personal memory of the
  conversation's owner (`agents.CorpusUserMemory`, one private row per user per
  corpus), which only that user's agent receives
  (`opencontractserver/tasks/memory_tasks.py`,
  `opencontractserver/agents/memory.py`).
- **A read-only user can no longer steer other users' agents through memory.**
  The automatic path skipped the write-permission check that the explicit
  memory tool enforces, and a curation proposal could replace any text in the
  shared document. Shared memory is now written only through
  `asuggest_memory_update`, which requires corpus CRUD.
- **What a curation model may change is bounded in code**
  (`memory.merge_curation_into_memory`): it adds single-line insights of
  limited length and may replace one existing insight line with another. It
  can no longer rewrite headings, frontmatter or part of a line.

  **Migration notes.** `agents/migrations/0019_corpususermemory.py` adds the
  table; it changes no existing data. Shared memory documents keep whatever
  earlier automatic runs wrote into them. They are ordinary corpus documents
  titled "Corpus Memory", so a corpus owner can review or clear them.
