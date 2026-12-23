- **People can see and edit what agents remember about a corpus.** A new
  **Memory** tab shows the viewer's own private notes and, to anyone who can
  read the corpus, the shared memory
  (`frontend/src/components/corpuses/CorpusMemory.tsx`). Users edit their own
  notes; editing shared memory takes corpus CRUD, the same right the memory
  tool asks for. An edit based on a version that has since changed is refused
  and the typed text is kept. The rules live in `CorpusMemoryService`
  (`opencontractserver/agents/services/corpus_memory_service.py`) and are
  served by `corpusMemory`, `corpusMemoryHistory` and `updateCorpusMemory`
  (`config/graphql/corpus_memory_api.py`).
- **Every change to a memory is recorded.** `agents.CorpusMemoryRevision` keeps
  the author, whether an agent wrote the change for them, and the lines removed
  and added, for edits in the tab, the memory tool and automatic curation alike
  (`opencontractserver/agents/memory.py::write_memory`). Whoever can edit a
  memory can see its history. A personal memory's history is deleted with it.

  **Migration notes.** `agents/migrations/0020_corpusmemoryrevision.py` adds the
  table; it changes no existing data. History starts with the first change after
  the migration.
