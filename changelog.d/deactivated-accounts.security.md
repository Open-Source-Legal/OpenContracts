- **A deactivated account now fails every access check**, whichever way it is asked:
  `visible_to_user` returns nothing, `user_can` says no, and it holds no role as creator,
  moderator or administrator (`shared/user_can_mixin.py::is_deactivated`). Before, each
  background task had to look at `is_active` itself, and one that forgot went on working
  with all rights of the account. Nothing that the account made is lost to others, and its
  grants count again once it is reactivated.
  - Links to public law in a private corpus stay when its owner is deactivated
    (`EnrichmentService._link_external`). Links that only the owner could open go away the
    next time the corpus is linked. Newly imported public law still reaches such a corpus
    (`EnrichmentService.relink_corpora_for_keys`).
  - Agents still find the description of such a corpus (`get_corpus_description`).
  - `backfill_intelligence_block` skips such a corpus.
