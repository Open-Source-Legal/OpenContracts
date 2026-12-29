- **Any superuser manages global agents, and nobody else does.** Before, that was whoever had
  made one, also after losing the role, and other superusers could not change it
  (`policies.py::_agent_change`). Grants on an agent had no other effect, so none are written
  any more. `manage.py remove_unread_grants` deletes old ones.
- `startExtract` takes UPDATE on the extract, as the guide and the task say. It was for the
  creator only, whatever had been granted, and ignored a legal hold.
- `runCorpusEnrichment` asks for UPDATE before anything else. A reader of the corpus could
  learn that a run was active, and could end up as the owner of the analyzer.
- **One rule for reading a cell** (`sources.py::datacell_details`): an extract supplies its
  cells and a corpus its metadata. The `datacells` list and the lookup by ID used to ask for a
  grant on the cell as well, which the extract itself did not. What the cells of a document
  quote takes READ on the document now, as the cells do
  (`AnnotationService.get_extract_annotation_summary`, `extract_annotation_ids`).
- The agent that writes the article of a new corpus gets the two tools it needs and no others,
  because it reads the web without anyone watching (`corpuses/services/branding.py`).
