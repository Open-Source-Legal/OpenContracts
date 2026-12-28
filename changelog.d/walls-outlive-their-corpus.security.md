- Deleting a corpus lifted the ethical wall around it: its documents stay as standalone
  documents, and whoever was screened from the matter could open them again with an older
  grant. The walls are now put around the documents, trash and earlier versions included,
  and around the extracts, analyses, conversations, notes and label sets that outlive the
  corpus (`shared/services/authorization/ethical_walls.py::hand_down`, called from
  `corpuses/signals.py` before any deletion). A wall that is limited to permissions keeps
  its effect as well. The same goes for a deleted document and the conversations and runs
  that were about it alone.
- A new version of a document was not behind the wall around that document. It now is
  (`documents/versioning.py::add_version`).
- The memory document of a corpus is behind the wall of the corpus. Its owner could still
  read it as a document.
- A wall around a conversation now also hides its messages from their authors, and stops
  whoever started it from moderating it.
