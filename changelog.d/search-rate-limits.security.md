- **Searches that embed a query now have a request budget.** GraphQL
  `semanticSearch`, `semanticSearchRelationships`
  (`config/graphql/search_queries.py`), `searchConversations` and
  `searchMessages` (`config/graphql/conversation_queries.py`) had no rate
  limit, although each call runs the embedder and may run a reranker, and
  `searchConversations` is open to visitors. They now use the `READ_MEDIUM`
  category (30/min base, scaled by user tier), each with its own counter.
- **`GET /api/search/` is limited per IP** (`opencontractserver/discovery/views.py`,
  `READ_MEDIUM`, HTTP 429 with `Retry-After`). The endpoint is public, embeds a
  query when a corpus is named, and was unthrottled. The limit is printed next
  to the endpoint in `llms-full.txt`.
