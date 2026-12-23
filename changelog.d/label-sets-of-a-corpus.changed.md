- With the default label set, new labels take UPDATE on the corpus. The label selector and
  imports used to refuse them, and an agent of someone who may not edit the corpus could
  add them (`shared/services/authorization/corpuses.py::can_extend_labels`).
- A label set that is created along with the first label belongs to the creator of the
  corpus, not to the person who added the label. Migration `annotations/0112` ties the
  "Corpus N Set" label sets that uploads created earlier to their corpus, unless another
  corpus uses them too. Before, the owner of the corpus could be unable to use them.
