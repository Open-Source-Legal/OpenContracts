- **A legal hold on a corpus stops its creator from replacing the article or the icon.**
  Nor can they have a new logo made or the corpus embedded again. These asked only who
  created the corpus, so a wall that takes UPDATE and leaves READ had no effect
  (`opencontractserver/corpuses/services/corpus_service.py::creator_may_change`).
- **Moderation tools do not reveal threads.** `lock_thread`, `unlock_thread`,
  `pin_thread`, `unpin_thread` and `delete_message` said whether a thread was locked or
  pinned before they asked whether the person may moderate it. The question now comes
  first, with one answer for a hidden and a missing thread
  (`opencontractserver/llms/tools/pydantic_ai_tools.py::_check_target_permissions`).
- **`/api/readiness/documents/<id>/`** answers alike for a hidden and a missing document
  (`opencontractserver/documents/readiness_views.py`).
- **Deep research** started from a chat links that chat only if the person can read it
  (`opencontractserver/llms/tools/research_tools.py`).
