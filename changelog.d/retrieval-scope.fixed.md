- **Blocks built from parser output are searchable again.** Subtree groups are
  stored on a file's shared structural set and have no document of their own.
  The relationship store and block context looked them up through the global
  relationship listing, which excludes such rows, so `semanticSearchRelationships`,
  MCP block search and `blockContext` returned nothing for those documents.
  They now use the retrieval scope, which reaches shared structure through a
  readable copy of the file. Block search results link to the same eligible
  copy that citations use.
- `PermissionedTreeQuerySet.with_tree_fields` (`shared/QuerySets.py`) dropped
  the parent's `tree_fields` argument, so `Corpus.objects.without_tree_fields()`
  raised `TypeError`.
