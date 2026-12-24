- **A worker killed while it saved a parsed document could duplicate that
  document's annotations.**
  `utils/structural_sets.py::create_structural_annotation_set` moved the rows into
  the structural set one commit at a time and linked the document last. A process
  that died in between left a partly filled set, and the retry added every row to
  it again. The move is now one transaction, on PostgreSQL as well.
