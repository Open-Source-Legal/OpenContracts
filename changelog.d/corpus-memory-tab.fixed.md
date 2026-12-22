- **Two writers can no longer undo each other's change to a memory.** Curation
  and the memory tool read a memory, worked out the new text and later wrote it
  back whole, so a change made in between was lost. Both now work from the text
  as it stands under the write lock (`opencontractserver/tasks/memory_tasks.py`,
  `opencontractserver/llms/tools/core_tools/memory.py`).
- **A storage failure no longer erases shared memory.** A failed read counted as
  an empty memory, which the next write then saved. The write is now abandoned
  (`opencontractserver/agents/memory.py::write_memory`). A failed or rolled-back
  write no longer loses the old text either: its file is deleted only once the
  new one is committed.
- **A corpus with a shared memory can be forked.** The fork kept a link to the
  original's memory, which only one corpus may have, so saving it failed. It now
  starts without one (`config/graphql/corpus_mutations.py`,
  `opencontractserver/utils/corpus_forking.py`).
- **Curation no longer cuts a long list of personal notes to 40 entries.** A run
  removes at most as many of the oldest as it adds, and none when it learned
  nothing (`opencontractserver/agents/memory.py::apply_curation`).
- **One very long line can no longer exceed the prompt budget for a memory.** It
  is cut to what fits
  (`opencontractserver/agents/memory.py::_trim_section_to_budget`).
