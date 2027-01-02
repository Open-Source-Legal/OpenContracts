- **Changing or removing a vote on a message returns the new counts.** `voteMessage` and `removeVote` answered with the
  `upvoteCount` and `downvoteCount` from before the change, and `frontend/src/components/threads/VoteButtons.tsx` wrote
  them into its cache, so a wrong score could stay on the screen until the next refetch. A signal had counted the votes
  on another copy of the message. `opencontractserver/conversations/services/votes.py::DiscussionVoteService` now reads
  the counts again before it returns the message (`_read_counts`). The stored counts were always right, and votes on
  corpuses were not affected.
