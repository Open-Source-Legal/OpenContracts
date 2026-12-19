- **Corpus READ covers current documents in that corpus.** Standalone access,
  private chats, source permissions and write grants remain separate. The
  viewer checks annotation creation and editing independently.
- **Document records belong to one corpus.** Before applying documents
  migration 0047, run `python manage.py check_document_isolation`. Resolve
  reported conflicts by reviewing and separating shared records. Publication
  stops if a document is also active in another owner's private corpus.
- **Grant replacement is atomic.** Failed revocations stop the change.
  Moderator actions require the corresponding delegated permission, and
  administrators follow the same mention visibility rules as other users.
