- **Lists look up their foreign keys together (#2731).** Resolvers ran once per
  row, so each foreign key in a list cost its own permission query. Rows of a
  connection now share those answers (`config/graphql/core/pages.py`), and
  `resolve_visible_fk` (`config/graphql/core/relay.py`) looks up a page's
  targets through the same visibility rule in one query. Opening a thread of 30
  messages takes 78 queries instead of 128, a page of 20 corpuses 50 instead of
  68, and 20 annotation cards 4 instead of 23. Corpuses that rows
  of several lists point to are still read once per request
  (`register_type(cache_fk=True)`, which replaces the `get_node_for_fk` hook).
