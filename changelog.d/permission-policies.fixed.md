- An ethical wall around a matter now also covers what a screened person made about
  it: their extracts, analyses, actions, action results, metadata fields and values,
  posters, badges, moderation entries and feedback. Before, they kept their own rights
  to them, so extract names, metadata questions and feedback comments stayed readable
  (`shared/services/authorization/ethical_walls.py::_ABOUT_A_MATTER`). An extract or
  analysis without a corpus closes with any of its documents.
- An ethical wall around a corpus also covers its trash and the earlier versions of its
  documents. A screened uploader could still read and change those
  (`ethical_walls.py::register_cascades`).
- `user_can(READ)` on an annotation or relationship says no once its document is in the
  trash or replaced by a new version, as the lists already did.
- A grant to a group on feedback counts in lists too, not only in the check.
- Folder lists follow the corpus, as the check for a single folder already did. They
  left out the folders for people a corpus was shared with, and kept them for a
  creator who had lost the corpus.
- A corpus action that uses a global agent can run for everyone who can see that
  agent. The list offered it, but the check refused it to all except its creator.
- `myPermissions` of a document relationship says what the mutations allow. It gave
  the author every right even without a right to the documents
  (`documents/services/relationships.py::get_visible_relationships`).
