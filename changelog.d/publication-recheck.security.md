- **Publishing a corpus checks the publisher again when the queued work runs.**
  `corpuses/services/visibility.py::CorpusVisibilityService.publish` only used
  `publisher_id` to choose which rows to open, so a corpus still became public
  after its publisher had lost PERMISSION, been walled off or been deactivated.
  It now requires PERMISSION and the right to show the label set, with the
  corpus row locked, and otherwise publishes nothing and releases the lock.
  `CorpusService.set_visibility` always names the publisher. A publication
  without one is the admin action, which checks nobody's rights.
