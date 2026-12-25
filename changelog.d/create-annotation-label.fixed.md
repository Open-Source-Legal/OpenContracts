- **The GraphQL mutation `createAnnotationLabel` works again.** It failed every time with
  "creator_id: This field is required", and would have ignored the `type` it was given
  (`config/graphql/label_mutations.py`). Nothing in the interface calls it, so only API
  clients were affected.
- **`createAnnotationLabelForLabelset` refuses the same values as `createAnnotationLabel`.**
  They now share `_create_label`. The former used to store a `labelType` that does not
  exist, and answered a text of more than 128 characters with a database error. Spaces
  around the text are now removed.
