- A public corpus shows its label set and the labels in it to everyone who can
  open the corpus, whoever owns them (`authorization/labels.py`). They stayed
  hidden before unless the publisher owned them. Publishing no longer changes
  their own public flag.
- Approving, rejecting and correcting extracted cells takes UPDATE on the extract,
  and editing a column takes UPDATE on its fieldset. Only the creator could do
  either before, even after sharing it. Deleting a column stays with its creator,
  because it deletes the column's values in every extract.
