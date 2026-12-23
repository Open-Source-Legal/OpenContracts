- Importing into a corpus that already has a metadata schema no longer deletes
  its columns and values unless the importer has DELETE on the corpus. Without
  it the corpus keeps its schema and the rest of the import goes ahead
  (`utils/import_v2.py::import_metadata_schema`).
- Deleting several documents at once no longer fails as a whole when one of them
  is filed in a corpus. That one is kept and counted, and the others go.
- A research run now stops when it is cancelled, in the queue or while it works,
  and when its creator loses access or their account is deactivated. Every tool
  asks before it does anything (`tasks/research_tasks.py::_audited`). The stop
  signal was handed back to the model as an ordinary tool error, so the run went
  on and ended as completed (`llms/exceptions.py::AgentRunStopped`).
- When two workers hold one research run, the first to end it decides how it
  ended. The other no longer overwrites the status or the report, and no longer
  sends a second notice (`research_reports.py::_move_to`).
