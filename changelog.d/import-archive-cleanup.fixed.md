- **Uploaded archives are deleted once their import has ended.** Each import stores the
  uploaded ZIP for its worker (`opencontractserver/corpuses/models.py::TemporaryFileHandle`).
  - The ZIP itself was never deleted, only its database row. It stayed under
    `uploadfiles/temporary_files/` in the media storage. `TemporaryFileHandle.delete` now
    removes both.
  - The row stayed as well after a refusal (publication, quota, failed validation), after a
    failure, and after every import of a corpus export.
  - `opencontractserver/utils/celery_tasks.py::discards_archive` now cleans up after all
    three import tasks. A worker that is stopped halfway leaves the archive in place,
    because Celery runs the task again. The lite profile does not, and deletes it at the
    next start (`opencontractserver/lite/recovery.py`).
  - Archives from before this change stay in storage until someone removes them.
