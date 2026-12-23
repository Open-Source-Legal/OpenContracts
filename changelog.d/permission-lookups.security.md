- An ethical wall now also stops the creator where a right rested on authorship
  alone: appointing corpus moderators, upload tokens and the upload queue,
  automation credentials, ingestion sources, and approving, rejecting or
  correcting extracted cells (`authorization/roles.py::owned_rows`). Site
  administrators behind a wall no longer reach that corpus's tokens and uploads.
- Requests that name a hidden row answer like requests for one that does not
  exist. This covers page annotations, conversation search (which also loaded the
  embedder of a hidden corpus), folders of another corpus, rolling back a
  moderation action, metadata edits, the agent chat socket (now always 4003), and
  the label and analyzer filters that name a label set, corpus or analysis.
- Labels that agents, worker uploads and sidecar files need are added to a label
  set only for someone who may edit the set. Label sets are shared between
  corpuses. Existing labels, and those of the built-in features, stay available,
  and the install-wide default set still takes labels from every corpus that uses
  it. A worker upload that needs any other new label fails with that reason
  (`corpuses/services/labels.py::CorpusLabelService`).
- MCP gives the title and description of a corpus's label set only to those who
  may read the set (`mcp/tools.py::get_corpus_info`, `mcp/resources.py`).
- Relationships are listed for a document only in a corpus it is filed in. READ on
  both was enough before (`annotations/services/relationship_service.py`).
- An agent can post a message as another agent only if its user can see that one.
- Analyses no longer expose `callbackTokenHash`. `errorTraceback` and `importLog`
  are for whoever ran the analysis and for site administrators.
- The sample of citations on an authority's page lists only those in corpuses the
  administrator can read. The totals still cover the installation.
- Making corpuses public in the Django admin takes the right to change them.
- Uploaders and corpus owners who are behind a wall around a document are no
  longer notified about its processing, which named its title.
