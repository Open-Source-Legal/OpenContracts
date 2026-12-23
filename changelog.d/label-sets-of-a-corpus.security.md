- **The labels of a corpus stay out of the default label set.** Corpuses start with the
  install-wide default set, which everyone sees. Uploads and built-in features added
  their labels to it, so everyone saw those too. The first label that the default set
  lacks now gives the corpus a set of its own, which starts with the same labels
  (`Corpus.ensure_labels_and_labelset`). The new field `LabelSet.corpus` ties the two
  together: while the corpus uses the set, whoever may read or edit the corpus may do the
  same to the set, and an ethical wall around the corpus covers it
  (`shared/services/authorization/labels.py`). The label sets of newly imported and forked
  corpuses are tied to them too. Labels that earlier uploads added to the
  default set are still there. Administrators should remove them soon, because each new
  set starts with a copy of the list.
- **Publishing a corpus with somebody else's private label set takes UPDATE on the set**,
  because a public corpus shows its label set to everyone. So does choosing such a set for
  a public corpus (`CorpusVisibilityService.label_set_error`). READ on the set was enough
  before. Corpuses that are public already stay as they are. An owner who is refused
  because a colleague created the set can choose another one, or ask the colleague or an
  administrator for UPDATE.
