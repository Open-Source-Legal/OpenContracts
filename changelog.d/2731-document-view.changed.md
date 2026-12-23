- **Opening a document no longer queries per annotation and relationship
  (#2731).** Feedback is loaded once through the viewer's visibility rule
  (`UserFeedbackService.prefetch_visible`), and `userFeedback`,
  `feedbackCount`, `sourceAnnotations` and `targetAnnotations` use the rows
  that the document services have loaded instead of querying them again. A
  document with 10 annotations and 8 relationships takes 46 queries instead of
  108, and the number no longer grows with the document. `feedbackCount` now
  counts the rows that `userFeedback` lists. It used to include reviews that
  the viewer may not read, so some viewers see a lower number.
