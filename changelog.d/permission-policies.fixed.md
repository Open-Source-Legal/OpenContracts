- An ethical wall around a matter now also covers what a screened person made about
  it: their extracts, analyses, actions, action results, metadata values and
  feedback. Before, they kept their own rights to them, so extract names and feedback
  comments stayed readable
  (`shared/services/authorization/ethical_walls.py::_ABOUT_A_MATTER`).
- Folder lists follow the corpus, as the check for a single folder already did. They
  left out the folders for people a corpus was shared with, and kept them for a
  creator who had lost the corpus.
- A corpus action that uses a global agent can run for everyone who can see that
  agent. The list offered it, but the check refused it to all except its creator.
- `myPermissions` of a document relationship says what the mutations allow. It gave
  the author every right even without a right to the documents
  (`documents/services/relationships.py::get_visible_relationships`).
