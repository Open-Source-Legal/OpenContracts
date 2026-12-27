- **GraphQL: the `pdfFile` argument of `updateDocument`.** It exchanged the file of a
  document without a new version, without parsing it, and without asking for UPDATE on the
  corpus. The file control in the document edit form is gone as well. To replace a
  document, import a ZIP file that has it at the same path; that keeps the earlier version.
- **GraphQL: the `assignor_Email` and `assignee_Email` arguments of `assignments`.**
  They told whether an email address belongs to a colleague.
