- A page of a GraphQL connection no longer counts all rows, unless `totalCount` is selected
  or the page is taken from the end (`last`, `before`). It fetches one row more than asked
  for, which answers `hasNextPage` (`config/graphql/core/relay.py::_page_from_the_front`).
  The last page also tells how long the list is, so `totalCount` after it takes no query.
  The count over everything that a person can see took most of the time of the annotation
  list across all corpuses. Pages, cursors and `pageInfo` are the same. Views that show a
  total still select it.
- A page of a connection whose `before` is not behind its `after` is empty. It raised
  `Negative indexing is not supported.`
