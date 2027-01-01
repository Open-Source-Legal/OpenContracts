- **A single row follows the rule of its model wherever it is shown, counted or changed**, walls and legal holds
  around that row included.
  - Folders: `parent`, `path`, `folderInCorpus`, the folders in `pathHistory` and those in an export are the ones
    that the viewer can read. A path starts below the nearest folder further up that they cannot read
    (`shared/services/authorization/corpuses.py::folder_paths`). `package_corpus_folders` takes the `user` of the
    export, and folders that come at the top of an export or fork with the same name are numbered. The agent tool
    `search_corpus_documents` follows the same rule, and lists the files of a public corpus for visitors.
  - Citations need READ on the annotation that cites (`authorization/links.py`). The enrichment does not take a
    row that is private to an analysis or extract for a mention (`enrichment/writer.py`).
  - `relationshipSummary`, `communityStats`, the leaderboard of messages, the data story, `currentSummaryVersion`,
    `summaryContent`, the revisions of a note and the agent tools for the versions of a summary
    (`DocumentSummaryService.revisions`) cover what the person can read.
  - The review of a new document version lists the annotations and successors that the reviewer can read. Approving
    takes UPDATE on the successor. Dropping keeps everything if a relationship that would go with it has to stay
    (`version_review.py::_edges_have_to_stay`).
- `removeAnnotation`, `removeRelationship` and `removeRelationships` keep an annotation or relationship as long as
  something that goes with it has to be kept. `revokeBadge` leaves an award if a wall or a legal hold keeps that or
  its badge as it is, and `removeAnnotationLabelsFromLabelset` covers the labels that the user can read.
- Moving, renaming and trashing one document follow the rules for many documents at once
  (`CorpusDocumentService._may_file`).
- The annotations and relationships of an import that waits for the parser get the labels that the importer may use
  (`labels.py::offered_labels`). A worker repairs embeddings for as long as it could upload (`require_live_token`).
- A notice that a document was processed goes to those who can open the document at that time.
- `createAuthorityNamespace` and `updateAuthorityNamespace` link a corpus that the administrator can read, and answer
  "Corpus not found." for any other.
- Folders of one corpus are moved, renamed and deleted one at a time (`FolderCRUDService._hold_tree`), so two people
  at once cannot put two folders into each other. The children of a folder and the folders of a corpus are looked up
  for a page at once.
