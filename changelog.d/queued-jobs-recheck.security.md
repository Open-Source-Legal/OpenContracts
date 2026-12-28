- Whoever lost a right while their job waited in a queue still got it carried out. These
  jobs now check it again when they start:
  - built-in analyzers, once for the run and once for each document
    (`tasks/corpus_tasks.py::run_task_name_analyzer`, `shared/decorators.py`), and external
    ones before anything is sent (`tasks/analyzer_tasks.py::start_analysis`). That includes
    an action that was switched off meanwhile, and the option to use a language model. A
    refused run ends as failed, with a message on the analysis and on the corpus action
    execution. A document that is not open to the run any more is left out, which the
    import log of the analysis and the execution say;
  - deleting an analysis (`tasks/cleanup_tasks.py::delete_analysis_and_annotations_task`),
    which now takes a `user_id`;
  - embedding a corpus again (`tasks/corpus_tasks.py::reembed_corpus`), which unlocks the
    corpus and leaves it as it was.
  Deletions that an earlier version queued fail, and have to be requested again.
- A corpus analyzer whose owner could not read the corpus any more never ended, so its run
  counted as active and nobody could start enrichment or a crawl on that corpus.
- The executions of a corpus action are linked to their analysis before it starts
  (`tasks/corpus_tasks.py::process_corpus_action`). Otherwise a run that is refused at once
  left them running for ever, as did every run of an analyzer that works on a whole corpus
  (`AnalysisLifecycleService.end_executions`). The documents of an analysis are listed when it starts, not
  when it ends, so the ones that it leaves out stay out.
- The job of one document no longer overwrites what other jobs of the same analysis stored
  meanwhile (`AnalysisLifecycleService.record_outcome`), and one that works no longer
  clears the error of another. A finished run of a built-in analyzer has the status
  `COMPLETED`. It stayed `CREATED`.
