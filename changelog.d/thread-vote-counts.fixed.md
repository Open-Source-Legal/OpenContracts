- **Votes on threads are counted.** `voteConversation` stored the vote, but nothing counted it, so `upvoteCount` and
  `downvoteCount` of every thread stayed 0 and `frontend/src/components/threads/ThreadListItem.tsx` showed a score of 0.
  `opencontractserver/conversations/signals.py::recalculate_vote_counts` now counts the votes on messages and on threads
  whenever one is saved or deleted, without touching `modified`. Two votes at the same time, of which PostgreSQL could
  count only one (also on a message), are both counted. `DiscussionVoteService`
  (`conversations/services/votes.py`) returns the thread with the new counts. Migration
  `conversations.0022_count_thread_votes` counts the votes that threads already have.
