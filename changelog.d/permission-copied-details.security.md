- **Closed four ways to read or confirm something that the row itself withholds.** The
  rows were checked, and a copy of what they hold was not.
  - An `OPEN_CONTRACTS_V2` export with the action trail gave the instructions and tools of
    a corpus action to anyone with UPDATE on the corpus. It takes READ on the action now,
    as in GraphQL (`opencontractserver/utils/export_v2.py::package_action_trail`).
  - `carryForwardAnnotation` accepted any label that was in no label set while the corpus
    had no set, and returned its text and description. It accepts labels of the set of the
    corpus only, and none behind an ethical wall
    (`opencontractserver/annotations/services/version_review.py::carry_forward`).
  - `AgentActionResultType.executionMetadata` and `toolsExecuted` named the tools and the
    agent of an action to every reader of the corpus, visitors included. They take READ on
    the action now (`config/graphql/agent_types.py`).
  - Filters confirmed the ID of a hidden label set, analysis, corpus, document, corpus
    action or Gremlin engine, on annotations, conversations, analyzers and the nested
    lists of agent results and executions. A hidden row now answers like a missing one
    (`config/graphql/filters.py`, `config/graphql/core/filtering.py::visible_rows`).
- `searchMessages` no longer loads the embedder of a corpus or thread that the caller
  cannot read (`config/graphql/conversation_queries.py`).
- The nested arguments `corpusAction_Id`, `document_Id` and `corpus_Id` accept the global
  IDs that their type promises. They used to take bare numbers only, which still work.
