# Sharing and publication

How a corpus and its contents become visible to other people. The rules
themselves are in the [permissioning guide](../permissioning/consolidated_permissioning_guide.md).

## Ways to give access

| Way | Who sees what |
| --- | --- |
| Publish a corpus (`is_public`) | Anyone can read the corpus and its current documents |
| Object grant (user or group) | What the grant names, on that object |
| Publish one document | Anyone can read that document |

`myPermissions` lists the viewer's own rights on an object. `objectSharedWith`
lists the people it is shared with. Grants are written by
`opencontractserver/utils/permissioning.py::set_permissions_for_obj_to_user`.

## Publishing and closing a corpus

`setCorpusVisibility` takes the PERMISSION right on the corpus. Its creator has
it. Superusers need a grant like anyone else, or use the admin action "Make
selected corpuses public". `updateCorpus` cannot change visibility.

`opencontractserver/corpuses/services/visibility.py::CorpusVisibilityService`
decides what changes along with the flag. `Corpus.save` closes a corpus by the
same rules. Saving the flag to publish one opens its documents only, so use the
mutation or the admin action for that.

- **Publishing** runs in the background. It opens the current documents, and
  the annotations and relationships that aren't private to someone else's run.
  It also opens the extracts, analyses, fieldsets and analyzers that the
  publisher made. Other members' work keeps the visibility it has. Nothing
  shows until the corpus itself opens, and a failure takes everything back.
  The rights to read and to publish are checked again at that point. A publisher
  who has lost one meanwhile, or whose account was deactivated, publishes nothing.
  Archives of public documents are checked again in the same way.
- **The label set** is readable while a public corpus uses it. If it is private
  and was not made for this corpus, the publisher needs UPDATE on it.
- **Publishing a public corpus again** changes nothing, so a second member can't
  open their work that way. The admin action checks nobody's rights. It opens
  the creator's work, also in a corpus that is public already.
- **While publication is queued** the corpus is locked. Changing its visibility
  or its settings has to wait. A lock whose job has died is released after a
  day (`tasks/corpus_tasks.py::release_abandoned_corpus_locks`).
- **Closing** takes effect at once. Documents that no other public corpus shows
  become private, with their earlier versions and trash. So do all extracts and
  analyses in the corpus, whoever made them. Label sets, fieldsets and
  analyzers stay as they are, because other corpuses can use them.
- **A new document version** starts with the visibility of its corpus. It does
  not take over the public flag of the version it replaces.
- **Uploads with `make_public`** into a private corpus take the same right as
  publishing that corpus. A worker token doesn't carry it.
- **Forks** start private and don't depend on their source, see
  [corpus forking](corpus_forking.md).

### Rows from earlier releases

Closing a corpus used to leave older versions, trash, extracts and analyses
public, and some ways of trashing a document in a public corpus left it public.
`python manage.py reconcile_corpus_visibility` lists such rows and changes
nothing. Review the report, then add `--apply`, with `--corpus <id>` for
selected corpuses. A document that was published on purpose in a private corpus
is listed too. Personal corpuses are skipped unless you name them.

## Not available yet

There is no mutation to share a corpus with one named person. Use the admin
site or `set_permissions_for_obj_to_user`. Such a mutation would take PERMISSION
on the corpus, let nobody grant a right they lack, and find people through
`UserService.get_users_for_mention`.
