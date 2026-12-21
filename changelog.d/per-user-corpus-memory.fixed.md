- **The first automatic memory run no longer blanks the memory.** Merging
  insights into a memory with no sections yet found no place to put them and
  wrote back an empty result, so automatic memory accumulated nothing until
  someone added an insight by hand. Missing sections are now created
  (`opencontractserver/agents/memory.py::merge_curation_into_memory`).
- **The shared memory document belongs to the corpus owner.** It was created
  in the name of whoever triggered it, which could leave the corpus owner
  unable to edit it (`memory.get_or_create_memory_document`).
