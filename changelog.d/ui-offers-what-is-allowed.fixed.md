- **The document view offers only what the server accepts.** "New Discussion" in
  `DocumentDiscussionsContent.tsx` takes READ on the document itself, as `createThread`
  does, so people who read it only through its corpus no longer see it. "Edit Summary" in
  `UnifiedKnowledgeLayer.tsx` also takes UPDATE on the corpus, as `updateDocumentSummary`
  does.
  Every reader saw both before.
