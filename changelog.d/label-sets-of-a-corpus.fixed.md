- Editing a corpus while an upload runs no longer undoes the upload's changes to the
  corpus. `updateCorpus` waited for the upload and then saved every field as it was
  before, including the label set (`CorpusService.lock_current`).
- `myPermissions` on labels takes one query for a whole label set. It took several for
  each label and each label set that contains it (`rights_on_labels`).
