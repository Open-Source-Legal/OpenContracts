# OpenContracts permission system

This guide states the rules that apply today. The code that decides is
[`authorization/policies.py`](../../opencontractserver/shared/services/authorization/policies.py):
one entry for each model that answers for access, in words and in code. A model without
one is refused with an error.

## The rules in short

1. **An object belongs to its creator**, who has every right to it. Everyone else
   needs a grant, directly or through a group. A public object can be read by anyone.
   Annotations, relationships and folders are not objects in this sense: writing one
   gives no right to it.
2. **A corpus shows its documents.** READ on a corpus covers every current document
   in it and what is attached to that document. Some things ask for more, see
   [READ on the document itself](#read-on-the-document-itself).
3. **Writing takes the right on everything involved.** For an annotation that is the
   document and the corpus. Reading a document through its corpus never gives a right
   to change it. **Nobody changes what they cannot read**: whoever loses the corpus can
   no longer change or delete what they made in it, and a grant without READ does
   nothing. People keep their own notes, chats and feedback on what they lost, and can
   still change those.
4. **Some results are private to the analysis or extract that made them.** See
   [Private results](#private-results).
5. **Structure found by a parser is read-only**, except for superusers.
6. **Superusers cannot open other people's data.** They do run the installation, which
   shows them some of it. See [Administrators](#administrators).
7. **An ethical wall overrides all of this**, for the creator as well. Walls do nothing
   until `WALLS_ENFORCE_WALLS` is set. See [`ethical_walls.md`](ethical_walls.md).
8. **A deactivated account may do nothing**, not even read what is public
   (`shared/user_can_mixin.py::is_deactivated`). Others keep what it made, and its rights
   return with the account. Code that works for everyone in a corpus must therefore not
   look things up as `corpus.creator`.

Checks in the browser only decide what to show. The server checks every operation.

A copy needs the same care as the row. What an export, a log or a summary repeats from a row
takes the right that the row takes, and a filter that names a hidden row must answer as if
there were none (`config/graphql/core/filtering.py::visible_rows`,
`tests/permissioning/test_copied_details.py`).

**A link to a file is not checked again.** The server hands out signed links to people who
may read the document. Such a link works for whoever has it until it expires, also after
access is taken away: see
[storage](../configuration/choose-storage-backend.md#how-long-a-link-to-a-file-works).

## Which function do I call?

Those without a class are methods of `BaseService`, and so of the services that inherit it.

| You want to | Call |
| --- | --- |
| List what somebody can read | `filter_visible(Model, user)`, or `filter_visible_qs(rows, user)` to go on from a query |
| Look one up by its ID | `get_or_none(Model, pk, user)`. `is_readable` if the answer is enough |
| Look one up among rows that they **can read already** | `find(rows, pk, user)`, e.g. in what `filter_visible` gave. It does not check |
| Look it up to change it | `get_or_none(Model, pk, user, action)`, or `get_all_or_none` for a batch |
| Check a row before a change | `require_permission(row, user, action)`. It returns why not, so it is **true if refused** |
| Know which of many they may change | `allowed(rows, user, action)` |
| Show or hide a button | `user_has(row, user, action)`, or `rights(rows, user)` for a page. `rights_by_name` is what the API calls them |
| Delete | DELETE, and then `require_deletable(row, user)` or `require_all_deletable` about what goes along |
| Keep something to its author | `owns(user, row, action)`, `own_row(rows, pk, user, action)` by ID, `owned_rows(rows, user, action)` |
| Keep something to administrators | `administers(user, subject, action)`. It does not ask for the walls: add `ethical_walls.py::walled` for a row |
| Search | `filter_retrievable(Model, user, corpus_id=…)`, and `retrieval_documents` for where the rows are from. See [Retrieval scope](#retrieval-scope) |
| Show the documents of a corpus | `CorpusDocumentService.get_corpus_documents(user, corpus)`, and `find` among them for one |
| Know whether they can open a document, by itself or through any corpus | `CorpusDocumentService.can_open` |
| Add an annotation or a relationship | `AnnotationService.place_for` says whether and where. What a relationship links: `AnnotationService.valid_endpoints` |
| Use or add a label | `LabelService.can_use_label`, `LabelService.can_extend_labels` |
| Write in a conversation | `ConversationService.can_post` |
| Moderate one | `ConversationService.can_moderate(conversation, user, action, message)`. Without an action it only says whether they moderate there at all. `message` is the one that it is about |
| Run something in a corpus | `AnalysisLifecycleService.runnable_corpus`, `ExtractService.corpus_to_run_in` |
| Run a corpus action | `CorpusActionService.run_action` on one document, which is for administrators, or `CorpusActionService.batch_run_action`. They ask `start_or_refuse`. For a button, ask `CorpusActionService.can_start` and whether it is `disabled` |
| Put documents or versions into a corpus | `ImportDestinationService.destination`, `DocumentVersionService.can_replace_document` |
| Change the metadata or summary of a document | `DocumentRecordService.change_error` |
| Know why | `manage.py explain_access`, as below |

A missing row and a forbidden one get the same answer. What else an app offers is in the
[service catalogue](../architecture/query_permission_patterns.md#per-app-service-inventory-tier-1).

**A rule of your own** belongs into a service. `by_own_rights(Model, user)` and
`has_own_rights(user, row, action)` are what the row itself gives somebody, walls included.
For anything else, ask for the walls as well: `ethical_walls.py::walled(user, row, action)`, or
`fence` and `scope_fence` in a query. These two are about READ unless you name the action, and
`unwalled`, for loaded rows, always is. A legal hold lets people read and stops only the
change, so before a write name what you are about to do. Tell the audit trail what you turned away:
`one_of(rows, pk, user, action)` does so for a lookup among the rows of your rule, and
`refused`, `not_found` and `went_without` are for the rest. `opened` is for a document or corpus that
somebody asked for and got. A service returns rows that it has chosen by such a rule through
`checked`, so that GraphQL does not filter them again (`is_checked`, `readable_by`). Let
`explain_access` know with `other_rules.py::also_decides`.

`is_locked_by_other`, `shared_with`, `shared_beyond` and `published` say something about a row,
and not what somebody may do.

## Why does someone have access, or not?

```bash
python manage.py explain_access <account> <app.Model> <pk> [action]
python manage.py explain_access alice corpuses.Corpus 12 update
```

The account is a username, a user ID, or `anonymous` for a visitor. The answer names the
wall in the way, the creator, the public flag and the grants, and does the same for the
corpus and documents behind the object. It says so when the rule asks for more than that,
or opens the object without it. For a document it also names the corpuses that show it to
the person when READ on the document itself is refused. The lines that start with `besides`
answer for rules that are not in the policy table, such as who may replace a document,
moderate a thread or run an analyzer on a corpus. Those of the authorization package are in
`explain.py::OTHER_RULES`, and an app service adds its own next to the rule with
`also_decides` (`tests/architecture/test_explained_rules.py`). Asked about DELETE, it also
says whether something that has to stay would go along. Corpuses, folders and documents have
a line of their own for what their service deletes. Records that refer to a row and keep it,
such as the ingestion runs of a corpus, are no question of rights and not in the answer. It
names walls and groups, so treat it as confidential.

Most refused changes are logged at INFO with IDs that fit the command:
`Access denied: user=7 action=UPDATE object=corpuses.Corpus:12`. They are also in the
[audit trail](ethical_walls.md#audit-trail), which also has the rows that
people asked for and cannot read, and says what is left out.

## Actions

`opencontractserver/types/enums.py::PermissionTypes`, with their meaning in
[`actions.py`](../../opencontractserver/shared/services/authorization/actions.py).

| Action | Stored as | Notes |
| --- | --- | --- |
| CREATE, READ, UPDATE | `create_…`, `read_…`, `update_…` | EDIT is another name for UPDATE |
| DELETE | `remove_…` | On a corpus it also covers trashing and purging its documents |
| COMMENT | `comment_…` | See [Comments](#comments) |
| PERMISSION | `permission_…` | Manage access, and make a corpus public or private |
| PUBLISH | `publish_…` | Stored, but nothing checks it |
| CRUD, ALL | | All of CREATE, READ, UPDATE, DELETE; or all actions |

GraphQL returns these names in `myPermissions`: what the viewer may do, whatever it
rests on, worked out once for a whole page
(`config/graphql/core/permissions.py::resolve_my_permissions`). The frontend turns them
into `CAN_…` values (`frontend/src/utils/transform.tsx::getPermissions`). Use them to
show or hide a control, never to decide access.

## Documents and corpuses

**Reading.** `CorpusDocumentService.get_corpus_documents(user, corpus)` is the entry
point for every view of a corpus. A document counts while its path in that corpus is
current and not in the trash. A path in another corpus, an older version or a trashed
path gives nothing. `get_corpus_documents_visible_to_user` also asks for READ on the
document itself, for operations that need it. Do not swap one for the other.

### READ on the document itself

This means being its creator, having a grant, or the document being public. Reading it
through a corpus does not count. It is needed for

- citations (`CorpusReference`), because they give away that their target exists. They
  also take READ on the annotation that cites,
- threads about the document,
- cells of an extract, and results looked up through an analysis,
- creating annotations, commenting, and changing metadata or the summary,
- choosing inputs for an extract or a corpus action,
- restoring the document from the trash, and
- opening an agent on the document.

### Changing a corpus

**One corpus per document.** A document ID belongs to one corpus, trash and history
included; PostgreSQL enforces it (`one_corpus_per_document`). `Corpus.add_document`
makes a copy with grants of its own. The copy is public if the corpus or the original
is.

Before applying documents migration 0047 to an older database, run
`python manage.py check_document_isolation`. Resolve what it reports with the owners of
the data, keep the history, and run it again. The migration needs the PostgreSQL
extension `btree_gist` and locks the table of paths, so plan a maintenance window.

**Publishing.** Making a corpus public makes its current documents public, and makes
its label set readable for as long as a public corpus uses it, whatever the flag of the
set says (`authorization/standard.py::shown_by_public_corpus`).
So publishing a corpus with a private label set also takes UPDATE on the set, unless it is
the corpus's own. So does choosing such a set for a public corpus.
Closing the corpus closes its documents, earlier versions, trash, extracts and analyses.
Earlier versions stay private when it is published again. A document in the trash of a
public corpus is private until it is restored. [Sharing](../architecture/sharing.md) has
the details: whose extracts and analyses open along with the corpus, what stays public
after closing, and how to repair data from old releases.

**Replacing a document**, by upload or by restoring a version, takes UPDATE on the
corpus, and UPDATE on the document or having created its first version
(`versions.py::can_replace_document`). Restoring also takes READ on the old version. The
new version belongs to the creator of the first one and keeps its grants. The person who
added it is recorded on its path. Editing a document (`updateDocument`) cannot exchange
its file.

**Trashing and purging** a document take DELETE on the corpus. Restoring it takes UPDATE
on the corpus and READ on the document itself. The trash lists only documents with READ
of their own, and emptying it leaves the others (`corpuses/services/lifecycle.py`).
Superusers need the same rights.

**Posters** are read with their corpus, whatever their public flag says. Whoever made one
changes it, while they can read the corpus.

**Folders** have no rights of their own. READ on the corpus shows them, UPDATE creates,
renames and moves them, and DELETE deletes them, because that can trash what is inside.
Moving documents between folders takes UPDATE on the corpus, and covers the documents that
the person can read there. A path starts below the nearest folder further up that a wall
hides from the person, also in an export (`folder_rules.py::folder_paths`).

**Relationships between documents** need READ on the corpus and on both documents.
Changing one takes the same right on all three
([`links.py`](../../opencontractserver/shared/services/authorization/links.py)). Their
author has no more rights than anyone else.

**Only the creator** can appoint moderators (from the profiles they can see), save the
article of a corpus with `updateCorpusDescription` or have a logo made for it, embed it again,
manage ingestion sources, change a corpus action or delete a column of an extract,
whatever has been granted. Upload tokens are for the creator and superusers. All of this
stops at a wall, and at a legal hold on UPDATE, whatever right it takes itself
(`BaseService.owned_rows`, `owns`). Only taking an upload token back works under a hold,
because the hold does not stop the uploads that the token lets in. A token works for as long
as whoever issued it could issue it (`CorpusAccessToken.why_invalid`): not after they were
deactivated, lost the corpus or the role, or were walled off. Tokens from before the issuer
was kept have none, so only the other limits end them (expiry, revocation, the worker account).
To bring one under this rule, revoke it and issue another. An upload that names no corpus
goes to the personal corpus of the user by the same rule as any other
(`import_destinations.py::personal_destination`). The short description and the icon of a corpus are not
reserved: `updateCorpus` changes them for anyone with UPDATE. The article editor on the
corpus page uploads `Readme.CAML` to the path of the article
(`document_imports/services.py::_article_path`), so the rules for uploads apply to it instead:
UPDATE on the corpus, and for a new version also what `versions.py::can_replace_document` asks.

## Annotations, relationships and notes

[`annotations.py`](../../opencontractserver/shared/services/authorization/annotations.py) for lists,
[`annotation_rights.py`](../../opencontractserver/shared/services/authorization/annotation_rights.py)
for a row at hand,
[`notes.py`](../../opencontractserver/shared/services/authorization/notes.py)

| | Rule |
| --- | --- |
| Read in a corpus | READ on the corpus, and the document is current there |
| Read a row that belongs to no corpus | READ on the document itself. Visitors get annotations made by the parser only |
| Create in a corpus | READ on the document itself, READ and CREATE on the corpus |
| Change, delete | the right on the document **and** on the corpus |
| Private to an analysis or extract | also the same right on that. Whoever made a result of an analysis does not need it |
| Structural (made by the parser) | READ on the document, or on any corpus in which the document is current, also if the row names no corpus. Only superusers can change it or comment on it |
| Images of an annotation | READ on the annotation. Visitors get those of structural ones only |

Parser output is on the set that all copies of a document share. Rows from before there
were sets are on the document itself, until `manage.py migrate_structural_annotations`
moves them. Both name no corpus, and `corpuses.py::shown_in` counts them as part of each
corpus that has the document.

Annotations and relationships have no grants of their own, and no rule reads their
`is_public` flag. Lists and checks leave out rows of trashed and replaced
documents.

Dropping an annotation that was carried to a new version of its document also deletes the
relationships that it leaves without one of their ends. All of it stays if a wall or a legal
hold keeps one of these, or if the person can read one and may not delete it. One that is
private to somebody else's analysis or extract goes along
(`version_review.py::_edges_have_to_stay`).

### Private results

Two pairs of fields look alike and mean different things:

- **`created_by_analysis` and `created_by_extract` make a row private** to whoever can
  read that analysis or extract. They are set on results of extracts, of external
  analyzers, and of a run on a document outside a corpus. A row has one or the other. What
  an extract quotes is in the name of whoever set the run off, for instance with an upload,
  and follows the extract for that person too. A copy that an agent makes of a row under
  another label keeps the field of the original.
- **`analysis` only chooses a view.** What a built-in analyzer or the enrichment writes
  into a corpus belongs to the corpus. Every reader of the corpus can find it, even if
  the analysis itself is private.

Deleting an analysis deletes the annotations and relationships that have it in
`analysis`. Rows that only have it in `created_by_analysis` stay and become ordinary, so
remove first what should not become visible. Deleting an extract deletes its annotations;
its relationships stay and become ordinary.

### Notes and feedback

A note is read like an annotation, and its author keeps every right to it. Visitors see
public notes only. Writing one in a corpus takes what an annotation takes there, and
CREATE on the document without a corpus, in the app and through an agent
(`NoteService.create_note`). In the app only the author edits a note. Deleting it, and
changing it through an agent, also works with the right on the document and the corpus.
The answers to a note stay when it is deleted, because they belong to whoever wrote them.

Feedback can be read by whoever can read the annotation. Only its author, or a grant,
changes it. All copies of a file share its parser output, and feedback on a
`StructuralAnnotationSet` does not say on which copy it was written. So there it takes READ
on each copy, the original upload included, and READ through a corpus is not enough. Public
feedback and a grant on it are not affected. Counts follow the same rule.

### Comments

COMMENT lets someone approve, reject and comment on an annotation.

| | COMMENT requires |
| --- | --- |
| No corpus | READ and COMMENT on the document |
| Corpus | READ on the document itself, and COMMENT on both |
| Corpus with `allow_comments` | READ on the document itself and on the corpus |

So with `allow_comments`, everyone who is signed in can comment in a public corpus.

### Labels

Adding a label takes UPDATE on the label set. The same goes for agents, imports and
worker uploads, except for the labels of built-in features
([`corpuses/services/labels.py`](../../opencontractserver/corpuses/services/labels.py)).
The label selector also takes UPDATE on the corpus. If the set has the label already, but
not for this person, nothing is added twice: they get the same refusal as for a label that
they may not add (`label_rules.py::unavailable_labels`).

New corpuses use the default label set, which everyone sees. The first label that it
lacks gives the corpus a set of its own (`Corpus.ensure_labels_and_labelset`), which
starts with the same labels. That takes UPDATE on the corpus, as it does for a corpus
without a set.

Such a set (`LabelSet.corpus`) follows its corpus for as long as the corpus uses it: READ
and UPDATE on the corpus give the same on the set
([`labels.py`](../../opencontractserver/shared/services/authorization/labels.py)). The set
of an imported or forked corpus does so too. Rights on the set itself count as well. Any
other private set needs a grant of its own, also from people who can read a corpus that
uses it. Whoever may annotate in a corpus can use the labels of its set without such a
grant (`label_rules.py::can_use_label`).

An export or fork takes along the labels that its rows carry. It adds the unused labels of
the set for whoever may annotate in the corpus or read the set, and for anyone else those
that they can read on their own. Unused labels behind an ethical wall stay out
(`label_rules.py::offered_labels`). An `ANALYSES_ONLY` export adds no unused labels at all.

Labels that are later added to or removed from the default set don't change the sets that
started from it. A label itself is shared, so a new name or color shows everywhere.

Renaming or deleting a label is for its creator, and only if they may change every label
set and row that carries it. Deleting it also stops at a wall around one of these rows
([`label_service.py`](../../opencontractserver/annotations/services/label_service.py)).
Nobody changes one that is read-only. `myPermissions` of a label says whose it is. Where it
is in use is asked when it changes.

## Analyses and extracts

[`sources.py`](../../opencontractserver/shared/services/authorization/sources.py)

- Seeing one takes READ on it **and** on its corpus. Results looked up through it are
  also limited to documents with READ of their own. Results may be visible in the corpus
  as well, see [Private results](#private-results).
- Visitors can see a public analysis in a public corpus. They never see extracts.
- Starting an extract writes results into its corpus. So it takes UPDATE there, whichever
  mutation or tool starts it, and so does making one in a corpus
  (`ExtractService.corpus_to_run_in`). It also takes UPDATE on the extract and READ on its
  schema (`ExtractService.startable`). An extract without a corpus takes READ on its
  documents.
- Running an analyzer on a corpus takes UPDATE on the corpus, and the analyzer must be
  readable and enabled. Superusers can run one on any corpus they can read, unless a legal
  hold stops changes to it (`AnalysisLifecycleService.runnable_corpus`). Nobody else hears whether one is running.
  `analyzer/services/run_input.py::vetted_run_input` decides which options are allowed.
  A run on documents that are named takes READ on each of them.
  On a document outside a corpus, READ is enough, and the results are private.
  Agents go by the same rules (`AnalysisLifecycleService.start_document_analysis`).
- Rights can go while a job waits in a queue. So the jobs that run an analyzer, send
  documents to an external one, store what that one reports, delete or publish an analysis,
  or embed a corpus again ask for them once more (`AnalysisLifecycleService.still_allowed`, `deletable` and
  `publishable`). So do those that write the annotations of an import when the parser is
  done (`import_destinations.py::may_still_annotate`), run discovery for an administrator, or let a
  mentioned agent answer. A run started by a corpus action rests on the rights of whoever set the
  action up. A refused run ends as failed. A document that has left the corpus, or that
  the person cannot read any more, is left out, and the import log of the analysis names it.
- Making an analysis public takes a superuser who can read it.
- The enrichment tier that calls a language model takes a superuser
  (`enrichment/services/authority_permissions.py::may_use_llm_tier`).
- An analysis shows its analyzer, and an extract its schema, to people who can read that
  too. Filters and agent tools follow the same rule, so they cannot confirm a guess.
- A cell is read with its extract and with READ on the document itself, and so is what it
  quotes. A grant on the cell is not needed (`sources.py::datacell_details`).
- Correcting, approving or rejecting a cell takes UPDATE on the extract and READ on the
  document itself (`ExtractService.editable_datacell`).
- A corpus can choose the embedders that are enabled in the pipeline settings
  (`CorpusService.embedder_error`).
- Tracebacks and logs are for whoever the row belongs to and for site administrators:
  those of analyses, cells, documents and corpus actions
  (`config/graphql/core/permissions.py::resolve_diagnostics`). The short error message of
  a document stays visible to its readers.
- A callback token works once, for the submitted documents only.

**Schemas.** An extraction schema (`Fieldset`) and its columns have rights of their own,
and the schema supplies its columns. A column changes with its schema. A metadata schema
belongs to a corpus: whoever can read the corpus reads its fields, and UPDATE or DELETE on
the corpus changes them, whoever created them (`sources.py::COLUMN_CHANGES`).
Deleting a column deletes its values in every extract that uses the schema. So its author
cannot delete one with values that they could not delete by themselves or along with the
extract (`deletion.py::column_reaches_beyond`).

**Metadata and the summary** of a document belong to the corpus and are read with it.
Changing them takes a document that the corpus still has, READ on the document itself, and
UPDATE (or DELETE) on the corpus,
through GraphQL and through an agent (`document_records.py::change_error`). A legal hold
on the document covers them. Who wrote
the earlier versions of a summary makes no difference. Each version names its author.
The cells of an extract never count as metadata, not even if it uses the metadata schema
(`MetadataService.values`). A field that an extract uses cannot be deleted, because its
results would go with it.

**Corpus actions** ([`corpus_actions.py`](../../opencontractserver/shared/services/authorization/corpus_actions.py)).
Creating one takes READ and CRUD on the corpus. Whoever has UPDATE on the corpus sees its
actions and can delete them, whoever created them. The instructions and tools of an
action take READ on the action itself, also in an export and in the log of a run. Its
creator can change one while they
have READ and UPDATE on the corpus. Running one by hand takes UPDATE on the corpus and
rights on the action itself. Creating or deleting one that runs on all corpuses also takes
a superuser. An entry of the execution log has rights of its own, and also needs READ on
the corpus. It lists what the run made as far as the viewer can read that
(`CorpusActionService.readable_affected_objects`). Agents that corpus actions start run without anyone to approve their steps and
are held to their corpus, see [unattended
runs](../architecture/llms/README.md#unattended-runs).

## Conversations

[`discussions.py`](../../opencontractserver/shared/services/authorization/discussions.py)

| | Chat | Thread |
| --- | --- | --- |
| For | one person and an agent | everyone who works on the matter |
| Read | creator, grants; the public flag opens it to everyone signed in | whoever can read the corpus **and** the document itself, as far as it is about them, and whoever it was shared with |
| Write in it | whoever is signed in and can read it, unless it is locked | the same |

A thread belongs to the matter and not to whoever started it. If they lose the corpus or
the document, they lose the thread as well, with what others go on writing in it. They can
still read their own messages. The grant that comes with starting a thread does not count
then, but a grant to one of their groups does, for reading. If the corpus is deleted
later, the thread stays closed to them (`Conversation.closed_to_creator`), and stays open
to a creator who had access until then.

Sharing a chat therefore lets people write in it. `moderation_rules.py::postable` is that rule.
GraphQL, MCP and agents write through `ConversationService.post_message`, and GraphQL edits
through `edit_message`. Both hold the length limit, link mentions and call mentioned agents,
except for what an agent posts. An agent writes for
the user who called it, and only where that user could at the start of the turn. It may
use everything that user can read, also in a thread whose other readers cannot open it.
Owning the corpus does not open other people's chats. A message can be read with its
conversation, by its author, and by a grant on it. Whoever can read a message may save a
copy to their own workspace. Starting a thread takes READ on what it is about.

Editing a message takes READ on the conversation, and CRUD on the message or owning the
conversation or, for a thread, its corpus or document (`moderation_rules.py::can_edit_message`).
Moderators cannot edit messages, and nobody edits the answer of an agent. A legal hold stops
all of them (`moderation_rules.py::can_remove`, `can_moderate`).

**Moderating a thread** is for superusers, its creator while what it is about is open to
them, the owner of its corpus or document, and a `CorpusModerator` with the power for that action (`lock_threads`,
`pin_threads`, `delete_threads`, `delete_messages`). UPDATE on the corpus is not enough.
Moderating is not a way to read: a moderator without READ gets the outcome only.
Whoever deletes someone else's thread or message leaves a `ModerationAction`, whichever
mutation or tool they use, and its author is notified, if they can still read the thread.
Agents moderate by the same methods as the mutations (`ConversationService.moderate`,
`delete`), and always leave one, with their reason.
An author who takes back their own
with `deleteConversation` or `deleteMessage` leaves none (`ConversationService.delete`).
Undoing an action takes the power to do the opposite, and it must be the latest of its kind
on that thread or message (`ConversationService.roll_back`). Having started the thread is
not enough to bring back a message of your own that someone else removed.
Replies are announced to participants who can read the thread at that moment. The
moderation history of a corpus is for its owner, its moderators (with or without powers)
and superusers. Who
moderates a corpus is known to its owner and to each moderator for themselves.

**Voting** takes READ, and nobody votes on their own work. Visitors can vote on public
corpuses, once per session (`corpuses/services/votes.py`).

**Mentions.** People can mention public corpuses, public documents outside corpuses they
cannot read, and private ones they can write to. The text of a mention, often a title, is part of the message, so every
reader of the message sees it. Details beyond that go only to readers who can open the
object. See [`mention_permissioning_spec.md`](mention_permissioning_spec.md).

## People

[`discovery.py`](../../opencontractserver/shared/services/authorization/discovery.py)

- Everyone sees public profiles. In search and in the author lists, people also see
  the private profiles of those they work with: both own the same corpus or have a
  grant of their own to change it. Deactivated accounts are never shown.
- The author of something is always shown, by slug. Real name, username and email are for
  the person alone. That goes for notifications and for what agents read as well: outside
  GraphQL, use `User.public_handle`.
- An award is visible with the profile of its holder, and so is a reputation score. One
  for a corpus also takes READ on that corpus, and so does the badge itself, even a
  public one. Badges are awarded to people whose profile the awarder can open,
  and to those with whom the corpus of the badge is shared. Superusers award them to
  anybody. While a legal hold keeps the badge or the award as it is, nobody takes it back.
- Notifications are for their recipient, assignments for the people involved. A
  notification names a corpus only if its recipient can read that corpus. So does what
  an agent reads about a thread. It quotes a message or the title of a thread for as long
  as the recipient can read that, and gives the reason of a moderator for as long as they
  can read the thread, or could until it was deleted. That a document was processed is told
  to those of its creator, whoever added the version and the owner of the corpus who can
  open it (`corpus_documents.py::can_open`).
- Exports belong to their creator and can be shared. Imports cannot be shared.

## Research reports

A report is for its creator alone, and it quotes its sources. It closes, finished or
not, when its creator

- cannot read its corpus, or any corpus the run searched,
- is walled off from a document it cites, or
- can no longer read a private analysis or extract it cites.

It stays closed if the source that closed it is deleted. A run stops when its creator
loses access. The Markdown copy in the creator's workspace is a document of their own
and stays, like a download. See `ResearchReportService`.

## Agents, memory and corpus groups

**An agent has the rights of the person it works for**, and never more. That is checked
when the socket opens and with every message, when its tools are chosen
(`llms/agents/agent_factory.py`), and before every tool call
(`llms/tools/pydantic_ai_tools.py::_check_user_permissions`). Tools that write need CRUD
on the agent's document, or on its corpus if it has no document, and on every corpus,
document, annotation and note they name. What the agent of a document adds to the corpus
also takes UPDATE there. Writing a summary, moving, renaming or trashing a document, and
running an extract or analyzer change the corpus alone. Those tools take READ on the document
and, on the corpus, what `constants/tools.py::CORPUS_ENTRY_RIGHTS` names: DELETE to trash,
UPDATE for the rest. They then follow the rules for [changing a corpus](#changing-a-corpus)
and for [runs](#analyses-and-extracts). Posting in a thread and moderating it take what the
thread takes (`THREAD_TOOLS`), and no right on the corpus. In a tool, permission
errors stop the run; other errors go back to the model as text. Tools check rights with
`BaseService.user_has` or `get_or_none`, inside `database_sync_to_async`.

Tools that need approval, on a public corpus or document: an unattended run gets none of
them (`pydantic_ai_agents.py::_tools_in_scope`). A chat keeps those that every agent
brings, and a person approves each call, but gets none that an agent configuration adds.

**Agent configurations.** A global agent is for everyone, and any superuser manages it.
Having made one gives no right to it. A corpus agent is for whoever can read the corpus, and
changing it takes CRUD there. While an agent is switched off, only those who may change it
see it, so that they can switch it on again (`discovery.py::agents_shown`). Nobody can use
it: code that starts, mentions or picks an agent asks for `is_active` as well. In a chat, a
corpus agent answers only in its own corpus, whether it was picked or mentioned. A chat
ends when the agent that was picked for it can no longer be used. If that was a default
agent, the next one in line answers from the next message on.

**Memory.** The memory of a corpus is read with the corpus and changed with CRUD on it. A wall
around the document that holds it counts as well (`corpus_memory_service.py::can_read_shared`).
Personal memory is for one person. An agent gets it only in a chat nobody else can read,
which is asked before every message, and an MCP client only when signed in as that person.
History is for whoever may change the memory (`agents/services/corpus_memory_service.py`).

**Corpus groups** never open a corpus. Members are filtered by the viewer's corpus READ
on every call, and an editor can add or remove only members they can see. See
[Corpus groups](../features/corpus_groups.md).

**Categories** are for everyone. Superusers manage them.

**Links between authorities** (`AuthorityRelationship`) belong to the installation. Whoever
imports the text of an authority may add some. Only an authority administrator
(`roles.py::is_authority_admin`) changes or removes one, and that goes for the owner of a
corpus that a worker pushes sections into as well
(`authorities.py::AuthorityCorpusBootstrapper._sync_relationships`).

## Retrieval scope

One rule decides what any search may return:
[`retrieval.py`](../../opencontractserver/shared/services/authorization/retrieval.py),
reached through `BaseService.filter_retrievable(Model, user, corpus_id=, document_id=)`.
**A search finds what its caller can already list, and nothing else.**

| Where | What it finds |
| --- | --- |
| In a corpus | What the corpus view lists. The document needs no grant of its own |
| One document, or everywhere | Rows that belong to no corpus, on documents with READ of their own, and rows of a readable corpus in which the document is current. READ on a document never opens rows of a corpus the caller cannot read. Visitors get parser output only |
| Anywhere | Rows that are [private](#private-results) to an analysis or extract take READ on that, except for their author |

Nothing else depends on who wrote a row, and nothing on its public flag. The trash and
older versions are left out unless the caller asks for history. A missing object and a
forbidden one both give an empty result.

Vector stores hold no rules; they narrow the scope and rank it. Conversations and notes
are searched through `BaseService.filter_visible`, so they follow their own rules above.
`tests/permissioning/test_retrieval_isolation.py` states all this as sentences about five
people, and `tests/architecture/test_retrieval_scope.py` keeps rules out of the stores.

## Visitors

| Visible without signing in | When |
| --- | --- |
| Corpus, corpus group, profile | it is public. A group shows its public members |
| Document | it is public, or current in a public corpus |
| Annotation | in a public corpus. Elsewhere, parser output of public documents |
| Relationship | in a public corpus. Without a corpus, on a public document, also when a person made it |
| Metadata | in a public corpus |
| Thread | it is public, or the corpus and document it is about are |
| Analysis | it and its corpus are public |
| Extract | never. The link preview of a public one in a public corpus shows its name (`extract_service.py::previewed_extracts`) |
| Chat, research report | never |
| Totals of the installation (`systemStats`) | always, on purpose. They count users, documents, corpuses, conversations and annotations, private ones too, for the landing page. They name nothing |

## Administrators

In the app a superuser opens corpuses, documents, conversations, extracts and profiles
like everyone else: as creator, by grant, or because they are public. In addition they

- change structural annotations and relationships that they can read,
- moderate every conversation and edit messages in it, private chats included,
- run analyzers on any corpus they can read, and change any poster in it,
- manage the installation: pipeline settings, badges, categories, global agents, public
  analyses, worker uploads, automation credentials and assignments.

Code that decides about access asks `shared/services/authorization/roles.py::site_admin`
and does not read `is_superuser` itself. The frontend still shows the admin pages by
`me.isSuperuser`, so another way to hold the role needs a field there too.

**The ingestion lists show them the title, owner and email address of every document**,
import and bulk upload (`documents/services/ingestion_admin.py`). For a matter that a
wall keeps them from, the row and its status stay, and its names and error text are left
out.

To inspect or repair someone's data, use the Django admin site, which applies no rules.
To purge a document in the app, first grant yourself READ and DELETE on its corpus.

## Where to change a permission

Who reads and changes the rows of a model is in the
[authorization package](../../opencontractserver/shared/services/authorization/). It is
internal: `BaseService` and the services of the apps ask it, and
`tests/architecture/test_authorization_boundary.py` lists the few names that others may
import. What only one kind of object has is in the services of its app: moderating and posting
(`moderation_rules.py`), folders (`folder_rules.py`), setting up and running actions
(`action_rules.py`), using and adding labels (`label_rules.py`), importing
(`import_destinations.py`) and mentioning (`mentions.py`).

| Question | Module |
| --- | --- |
| Which rule decides for this model? | `policies.py` |
| What do the actions mean? | `actions.py` |
| The parts that rules about changing a row are made of | `rules.py` |
| Creator, grants, public flag, and what a public corpus shows | `standard.py` |
| Documents in a corpus | `corpuses.py` |
| Annotations and relationships between them: which ones, and where to add some | `annotations.py` |
| Annotations and relationships between them: changing, deleting, comments | `annotation_rights.py` |
| Notes and feedback | `notes.py` |
| Analyses, extracts, their results, schemas, metadata | `sources.py` |
| Relationships between documents, citations | `links.py` |
| Who reads conversations and messages | `discussions.py` |
| Profiles, awards, agents, folders, posters, reports, notifications | `discovery.py` |
| Labels and label sets | `labels.py` |
| Finding one row, or a batch, for somebody | `lookups.py` |
| What a search may return | `retrieval.py` |
| Who sees corpus actions, and the limits of an unattended agent | `corpus_actions.py` |
| Authorship and site administration | `roles.py` |
| Ethical walls | `ethical_walls.py` |
| Why someone has access | `explain.py` |

`roles.py::is_creator` and `site_admin` only compare. Use them on a row that a service has just
returned for this user. Before a write, `owns` asks for the walls as well, and leaves a record.
`administers` leaves one too, but it **does not ask for the walls**: add
`ethical_walls.py::walled` for the row.

### Adding a model

1. Base its manager on `BaseVisibilityManager` and the model on `InstanceUserCanMixin`
   (`BaseOCModel` has it). That gives it creator and public flag. Grants also need the
   two tables next to the model, as in `CorpusUserObjectPermission` and
   `CorpusGroupObjectPermission`. Without them a grant has no effect. Leave them out if the
   rule of the model does not read grants.
2. Add an entry to `POLICIES`, with `STANDARD` if that is the rule. `rows` is a query for
   those who read it. `change` is a `Rule` for those who change it, put together from the
   parts in `rules.py` with `&`, `|` and `~`: `AUTHOR`, `OWN_RIGHTS`, `Via("corpus")` and so
   on. The same rule answers for a query and for a row in hand. What a page loads at once,
   and which of its rows are alike, follow from it. Without `change` nobody changes a row.
   If a condition is missing, add a part with both of its halves, `where` and `allows`,
   next to the model it is about (`labels.py::RIGHTS` has one). Name in `parents` the
   fields that lead to what a row belongs to. If a service decides instead, or nobody ever asks
   for a row, say so in `DECIDED_ELSEWHERE` next to it;
   `tests/architecture/test_policy_register.py` fails for a model in neither. Do not override
   `visible_to_user` or `user_can`; `tests/architecture/test_policy_ownership.py` fails
   if you do.
3. Add a row to `build_rows` in `tests/permissioning/test_policies.py`. It checks that
   the list and the check agree for every kind of user, with a public corpus and behind
   a wall. `test_row_walls.py` puts a hold around it.
4. If its rows are about a matter but keep rights of their own, add it to
   `wall_cover.py::_ABOUT_A_MATTER`. What its `parents` lead to is what walls it
   (`matters_of`).

### Granting and caching

Write grants with `utils/permissioning.py::set_permissions_for_obj_to_user`. It
**replaces** the grants of that user on that object, in one transaction, and discards
what has been remembered. The admin forms and changes to group membership do the same.
For a model whose rule reads no grants, such as an annotation or a label, it writes
nothing (`policies.py::takes_grants`), because such a model has no grant tables.
`python manage.py remove_unread_grants` deletes what earlier versions wrote to the generic
tables.
Make direct writes to the grant tables inside
`shared/grant_cache.py::permission_grant_change`.
After changing the creator or the public flag of a loaded row, load it again before you
check it.

A creator is also granted rights when a corpus is made. When the creator of a corpus
changes, in the admin site or by any other `save()`, the former one loses every grant of
their own on it (`CorpusService.withdraw_creator_permissions`), because nothing tells those
that came with the role from others. Grants to groups stay. Corpus actions they set up stop
running unless a group still gives them READ and UPDATE. Upload tokens they issued stop
working unless they are a superuser, but one without a recorded issuer goes on, so revoke it.
Share the corpus with them again if they should keep access. A bare
`QuerySet.update(creator=…)` takes no grants back.

Give a document to somebody else with `DocumentService.change_creator`, as the admin site
does. The versions that belonged to the former creator go along, because the next version
will belong to the creator of the first, and the former creator loses every grant of their
own on any version. A bare `save()` does neither. A copy in another corpus is a document of
its own and stays as it is.

Grants are remembered for the HTTP request being answered. See
[caching](../architecture/query_permission_patterns.md#grants-on-single-objects).

## In the frontend

- Query `allAnnotations(corpusId:)` for the annotations of a document. Without
  `corpusId` only structural ones come back. Without `analysisId` it returns those that
  belong to no analysis; with it, those of that analysis. That is a choice of view and
  applies before permissions.
- `useAnnotationAccess`
  (`frontend/src/components/annotator/context/useAnnotationAccess.ts`) decides which
  controls the viewer shows. Creating follows `canCreateAnnotations(corpusId:)`. Deleting
  follows the row's `myPermissions`. Editing takes those and UPDATE on the corpus and the
  document.
- See [read-only mode](read_only_mode.md) and
  [corpus-optional features](corpus_optional_features.md).

## Tests

`opencontractserver/tests/permissioning/` holds the rules as tests. Start with
`test_policies.py` (every model against every kind of user) and
`test_authorization_invariants.py`. Every mutation goes into a table of
`test_mutations_follow_checks.py`, which runs it with its rights and without each of them. A
field that returns another row or JSON without a resolver goes into `test_plain_fields.py`.
See [testing permissions](testing_permissions.md).
