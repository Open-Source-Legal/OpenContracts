- Every access rule now has one entry in one table
  (`shared/services/authorization/policies.py::POLICIES`). `visible_to_user` and
  `user_can` both ask it, so a list and a check cannot follow different rules. The
  copies in the agent, research, extract, conversation, feedback, annotation, note
  and folder managers are gone, and
  `tests/architecture/test_policy_ownership.py` keeps them out.
  - The rules for document relationships and citations moved to
    `shared/services/authorization/links.py`.
  - A `CorpusAction`, an `Analysis` and an `Extract` need READ on their corpus
    everywhere, not only in GraphQL and in their own services.
