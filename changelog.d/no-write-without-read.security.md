- **Nobody changes or deletes what they can no longer read.** Someone who had lost a
  corpus was refused READ on their own analysis, extract, corpus action, agent result,
  analysis row or data cell in it, but `user_can` and `require_permission` still gave them
  UPDATE and DELETE. The mutations asked for READ on their own, so this was one forgotten
  check away from being a hole. The same held for annotations on trashed documents. Every
  action now also takes READ (`shared/services/authorization/policies.py::can` for one
  row, `standard.py::authorized` for lists). `explain_access` names this as the reason.
- **A grant without READ gives nothing.** This also concerns corpuses and documents: a
  grant of UPDATE or DELETE alone used to work in single checks and not in lists. Add
  READ to such a grant.
- **A legal hold also stops superusers** from changing parser output of the held document,
  and of every document that shares it. They can correct it only where they can read it
  (`annotations.py::repairable`).
- `myPermissions` of annotations and relationships says what the server allows: nothing but
  READ on an earlier version of a document, no comments on parser output or on private
  results that the user may not comment on.
- The parser relationships that copies of a document share are found by ID and in the
  global list, like the annotations.
