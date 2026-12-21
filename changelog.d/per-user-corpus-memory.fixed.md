- **The first automatic memory run no longer blanks the memory.** Merging
  insights into a memory with no sections yet found no place to put them and
  wrote back an empty result, so automatic memory accumulated nothing until
  someone added an insight by hand. Missing sections are now created
  (`opencontractserver/agents/memory.py::merge_curation_into_memory`).
- **The shared memory document belongs to the corpus owner.** It was created
  in the name of whoever triggered it, which could leave the corpus owner
  unable to edit it. The import itself, its path history and the corpus
  actions it triggers stay attributed to the person who caused it
  (`memory.get_or_create_memory_document`).
- **Chats that can never be distilled no longer block the curation queue.** A
  chat whose owner lost access to the corpus was skipped but left eligible, so
  the periodic checker dispatched it again on every run, oldest first, and
  enough of them kept newer chats out of the batch
  (`tasks/memory_tasks.py`).
- **An unexpected reply from the curation model no longer loops.** A `null`
  where a list was expected raised and released the chat for another try on
  every run. Fields of the wrong shape are now ignored, and the task reports
  only the changes that were applied (`memory.plan_curation`).
