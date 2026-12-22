- **Two writers can no longer undo each other's change to a memory.** Curation
  and the memory tool read a memory, worked out the new text and later wrote it
  back whole, so a change made in between was lost. Both now work from the text
  as it stands under the write lock (`opencontractserver/tasks/memory_tasks.py`,
  `opencontractserver/llms/tools/core_tools/memory.py`).
- **A storage failure no longer erases shared memory.** A failed read counted as
  an empty memory, which the next write then saved. The write is now abandoned
  (`opencontractserver/agents/memory.py::write_memory`).
