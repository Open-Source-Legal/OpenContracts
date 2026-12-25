- **What a request remembers about access is kept, and forgotten, in one place.** Fourteen
  caches (among them readable conversations, visible users, model permissions, rights on
  folders, and the targets of foreign keys and citations) each had an attribute of their
  own on the request. They now use `opencontractserver/shared/request_memo.py`.
  `forget_memos` empties all of them after a change of grants or group membership and
  after every GraphQL mutation
  (`config/graphql/core/mutations.py::ForgetAccess`). Before, the second of two mutations
  in one request could show the state from before it, for example the time of an earlier
  move of a document. Five of the caches did not tell users apart, which mattered only to
  code that acts for several people with one request.
