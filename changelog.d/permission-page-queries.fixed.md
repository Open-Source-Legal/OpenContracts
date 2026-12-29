- **Fewer queries for lists.** The `analysis` and `extract` of annotations and other rows,
  `fullSourceList` of cells, `creator` of `chatMessages`, `inUse` of fieldsets, `isPublished`
  and `objectSharedWith` took a query or more for each row. They take the same number for any
  page now. `allAnnotations`, `allStructuralAnnotations`, `allRelationships` and
  `allStructuralRelationships` answer such fields for all their rows at once.
- An MCP call remembers what access checks look up until it is answered, as an HTTP request
  does (`opencontractserver/mcp/server.py::_answer`).
