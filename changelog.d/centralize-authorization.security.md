- **Corpus READ covers current documents in that corpus.** Standalone access,
  private chats, source permissions and write grants remain separate. The
  viewer checks annotation creation, editing and deletion independently.
  Annotation and relationship authors lose inherited permissions when
  access to the parents is revoked. Updates cannot move relationships
  between documents or attach endpoints from other documents.
- **GraphQL checks related data before returning rows and counts.**
  Private sources, chats, trashed paths and historical versions require
  their own read access. Only users who can manage sharing can list
  collaborators. Model connections without a visibility policy
  return no rows. Clients must handle null for `MessageType.conversation`,
  `AssignmentType.document`, `NoteType.document`, and `corpusAction` on
  `CorpusActionExecutionType` and `AgentActionResultType`.
- **Document records belong to one corpus.** Before applying documents
  migration 0047, run `python manage.py check_document_isolation`. Resolve
  reported conflicts by reviewing and separating shared records. Publication
  stops if a document is also active in another owner's private corpus.
- **Grant replacement is atomic.** Failed revocations stop the change.
  Moderator actions require the corresponding delegated permission, and
  administrators follow the same mention visibility rules as other users.
