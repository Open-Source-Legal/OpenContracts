- **Publishing a corpus checks the publisher again when the queued work runs.**
  `corpuses/services/visibility.py::CorpusVisibilityService.publish` only used
  `publisher_id` to choose which rows to open, so a corpus still became public
  after its publisher had lost READ or PERMISSION, been walled off or been
  deactivated. It now requires both and the right to show the label set, with the
  corpus row locked, and otherwise publishes nothing and releases the lock.
  `CorpusService.set_visibility` always names the publisher. A publication
  without one is the admin action, which checks nobody's rights. Work that an
  older release queued for a corpus creator also names nobody and runs unchecked,
  so let the queue drain before upgrading if that matters to you.
- **Archives of public documents are checked again too.**
  `tasks/import_tasks.py::process_documents_zip` and
  `::import_zip_with_folder_structure` made the documents public in a private
  corpus when the uploader had lost PERMISSION, or the corpus had been closed,
  since the request. They now import nothing and report the reason. Documents for
  a public corpus no longer get a public flag of their own from the import, so
  closing the corpus while it runs closes them all. The same goes for archives
  from worker tokens.
