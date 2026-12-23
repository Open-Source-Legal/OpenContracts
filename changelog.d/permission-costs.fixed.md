- `docAnnotations` on a document finds the same rows whichever arguments come with
  it (`config/graphql/custom_resolvers.py::_annotations_on`). With `first`, `offset`
  or a text filter it could leave out the structure a document shares with its
  copies. Its pages now have a fixed order, so they do not overlap or skip rows, and
  `totalCount` and `offset` count what is really there.
