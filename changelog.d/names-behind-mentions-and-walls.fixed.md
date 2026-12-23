- Replies in the discussion sidebar of a document search for mentions in the corpus of the
  thread, as new threads already did. Before, they offered documents, annotations and
  agents from every corpus (`frontend/src/components/threads/ThreadDetail.tsx`).
- The link to a mentioned corpus agent holds the slug of the corpus instead of its title,
  so `mentionedResources` finds the agent.
