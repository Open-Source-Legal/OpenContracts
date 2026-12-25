- **Grants that no access rule reads are no longer stored.** Annotations and notes take
  their rights from the document and the corpus. Relationships, labels, badges and
  relationships between documents have no grant tables, so their grants went to the
  generic ones, which no check reads. Imports, analyzers and worker uploads still wrote
  up to seven rows for each of them, in up to 15 queries.
  `opencontractserver/shared/services/authorization/policies.py::takes_grants` now says
  which models take grants, and `set_permissions_for_obj_to_user` writes nothing for the
  others. Nobody gains or loses access.
- **New command `python manage.py remove_unread_grants`** deletes the rows that are
  already stored, in batches. Run it once after the upgrade, when all workers run the new
  version, and `--dry-run` first to see how many there are. The generic grants of deleted
  objects go as well.
- The admin site no longer offers an "Object permissions" page where a grant would do
  nothing: annotations, relationships, labels, notes, embeddings, relationships between
  documents, and imports.
