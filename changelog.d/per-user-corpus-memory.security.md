- **A private chat no longer feeds memory that other users' agents read.**
  With memory enabled on a corpus, every reader's private agent chat was
  summarised by a model and merged into one shared memory document, which was
  then injected into every other reader's agent prompt and returned by the
  `get_corpus_memory` tool. The only barrier was a prompt asking the model not
  to record specifics. Chats are now distilled into the personal memory of the
  conversation's owner (`agents.CorpusUserMemory`, one private row per user per
  corpus) (`opencontractserver/tasks/memory_tasks.py`,
  `opencontractserver/agents/memory.py`).
- **Personal memory reaches only the agent in its owner's own private chat.**
  Corpus actions, thread replies and research reports run as the user who set
  them off but publish what they write, so they never receive it; nor does a
  chat that is public or shared. The interactive chat consumer opts in
  (`AgentConfig.personal_memory`) and
  `llms/agents/agent_factory.py::_may_receive_personal_memory` checks the
  conversation. The `get_corpus_memory` tool reads shared memory only.
- **A chat that someone else wrote in is not distilled.** Anyone who can see a
  shared chat can continue it, which would have let them write into its
  owner's memory (`tasks/memory_tasks.py`,
  `ConversationService.has_messages_from_others`).
- **A read-only user can no longer steer other users' agents through memory.**
  The automatic path skipped the write-permission check that the explicit
  memory tool enforces, and a curation proposal could replace any text in the
  shared document. Shared memory is now written only through
  `asuggest_memory_update`, which requires corpus CRUD and, in a chat, the
  person's approval of each insight (`requires_approval` in
  `llms/tools/tool_registry.py`).
- **What a curation model may change is bounded in code**
  (`memory.plan_curation`): per run it adds a limited number of single-line
  insights of limited length and may replace one existing insight line with
  another. It can no longer write or rewrite headings, frontmatter or part of
  a line. A personal memory keeps only its newest insights per section
  (`PERSONAL_MEMORY_MAX_INSIGHTS_PER_SECTION`), and a memory that is one long
  section is trimmed to the prompt budget instead of being injected whole
  (`memory.get_memory_for_injection`).
- **Staff cannot read or edit a personal memory in the Django admin.** The
  page lists that a row exists and allows deleting it
  (`opencontractserver/agents/admin.py`).

  **Migration notes.** `agents/migrations/0019_corpususermemory.py` adds the
  table; it changes no existing data. Shared memory documents keep whatever
  earlier automatic runs wrote into them. They are ordinary corpus documents
  titled "Corpus Memory", so a corpus owner can review or clear them.
