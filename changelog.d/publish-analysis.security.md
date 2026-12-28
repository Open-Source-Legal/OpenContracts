- `makeAnalysisPublic` asked only whether the caller is a superuser. It published analyses
  that the superuser could not read or was walled off from, and reported success for one
  that does not exist. It now takes READ, stops at an ethical wall, and gives one answer
  for a missing and an unreadable analysis. The job checks again when it runs
  (`analyzer/services/analysis_lifecycle_service.py::AnalysisLifecycleService.publishable`).
