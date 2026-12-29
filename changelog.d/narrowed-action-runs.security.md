- A corpus action for all corpuses that was limited to its own corpus still ran its analyzer
  on another one if the run was waiting in a queue. It is refused now, like the run of an
  action that was switched off (`AnalysisLifecycleService.still_allowed`,
  `authorization/corpus_actions.py::applies_to`).
