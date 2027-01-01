- **The 18 grant tables that no access rule reads are gone.** They held grants on single
  assignments, document paths, folders, annotations, notes, reputations, moderators,
  moderation actions and agents. Those rows follow their corpus, document or owner, and
  4.0.0 already ignored such grants and stopped writing them. Compared with 4.0.0 nobody
  gains or loses access.
  - The GraphQL field `objectSharedWith` no longer lists such grants on folders, notes and
    agents. They gave the people it named nothing.
  - **If you upgrade straight from 3.x,** some of these grants still counted there, such as
    those on agents. Export the tables first if you need a record of who held them. The
    audit trail has no entry for what the migrations delete.
  - Migrations `drop_unread_grant_tables` in `users`, `documents`, `corpuses`,
    `annotations`, `conversations` and `agents` drop the tables with their contents. Stop
    the old release before you migrate: without the tables it cannot delete users or
    annotations.
  - **Before you roll back to 4.0.0, make the tables again.** See "Rolling back" in
    `docs/permissioning/django_walls.md`.
  - `Policy.grants` in `opencontractserver/shared/services/authorization/policies.py` is
    gone. A model takes grants if it has the tables, and `test_unread_grants.py` fails if a
    model has them while its rule does not read them.
  - `manage.py remove_unread_grants` now cleans the two generic tables only.
