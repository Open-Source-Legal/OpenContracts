- **Every model that answers for access has an entry in the policy table**
  (`opencontractserver/shared/services/authorization/policies.py`). A model without one
  followed creator, grants and public flag without anyone having decided that. It now
  raises `TypeError`, and `tests/permissioning/test_policies.py` fails for a new model
  until it has an entry. Posters, extraction and metadata schemas, columns, badges,
  moderators, moderation actions, reputation scores, the execution log of corpus actions,
  corpus categories and document paths got rules of their own. For most of them the rule
  was already applied somewhere else, by a service or a resolver, and now is in the table.
  What changes for users:
  - **Metadata fields** follow the corpus. READ and UPDATE on it let someone change a field
    a colleague created, and DELETE lets them remove it. READ on a single field no longer
    opens it to people outside the corpus, its creator included. `updateMetadataColumn` and
    `deleteMetadataColumn` already asked the corpus, but looked the field up by rights of
    its own first, which only its creator had. Colleagues were told it did not exist.
  - `column(id:)` and `columns` show the columns of every schema the user can read. A
    schema shared with a colleague came without them.
  - A public badge that belongs to a corpus is listed only for people who can read it.
  - An entry of the execution log also needs READ on its corpus. It stayed open to its
    creator after they had lost the corpus.
  - `moderationAction(id:)` answers a moderator whose powers were all taken away, as the
    list of the corpus already did. The appointment counts, not the powers.
