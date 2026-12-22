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

`setCorpusVisibility` takes the PERMISSION right on the corpus. Its creator and
superusers have it. `updateCorpus` cannot change visibility.

`opencontractserver/corpuses/services/visibility.py::CorpusVisibilityService`
decides what changes along with the flag. `Corpus.save` calls it, so the admin
site and commands follow the same rules.

- **Publishing** runs in the background. It opens the current documents, and
  the annotations and relationships that aren't private to someone else's run.
  It also opens the extracts, analyses, fieldsets, analyzers and label set that
  the publisher made. Other members' work keeps the visibility its owner chose.
- **While publication is queued** the corpus is locked. Changing its visibility
  again has to wait.
- **Closing** takes effect at once. Documents that no other public corpus shows
  become private, with their earlier versions and trash. So do extracts and
  analyses in the corpus. Label sets, fieldsets and analyzers stay as they are,
  because other corpuses can use them.
- **A new document version** starts with the visibility of its corpus. It does
  not take over the public flag of the version it replaces.
- **Uploads with `make_public`** into a private corpus take the same right as
  publishing that corpus.
- **Forks** start private and don't depend on their source, see
  [corpus forking](corpus_forking.md).

### Rows from earlier releases

Closing a corpus used to leave older versions, trash, extracts and analyses
public. `python manage.py reconcile_corpus_visibility` lists such rows and
changes nothing. Review the report, then add `--apply`, with `--corpus <id>`
for selected corpuses. A document that was published on purpose in a private
corpus is listed too.

## Not available yet

There is no mutation to share a corpus with one named person. Use the admin
site or `set_permissions_for_obj_to_user`. Such a mutation would take PERMISSION
on the corpus, let nobody grant a right they lack, and find people through
`UserService.get_users_for_mention`.
