- **Two votes on a corpus at the same time are both counted.** On PostgreSQL, two requests that overlapped each counted
  the votes without the other one, so `upvoteCount`, `downvoteCount` and `score` of the corpus missed a vote until the
  next one came. `opencontractserver/corpuses/signals.py::_recalculate_corpus_vote_counts` now locks the corpus
  (`shared/db_utils.py::hold_row`) before it counts.
