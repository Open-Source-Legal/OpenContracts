# Ethical walls

An ethical wall (information barrier) keeps named people away from a matter.
It **takes access away** and overrides everything else in the permission
system: authorship, the public flag, a direct grant and a grant through a
group. Walls come from the Django Walls library ([README](https://github.com/Open-Source-Legal/Django-Walls#readme)); this page
covers how OpenContracts applies them.

> **Off by default.** Walls are stored and administered either way, but they
> are only applied when `WALLS_ENFORCE_WALLS=true`. With the setting off no
> permission query changes and none is added. Read
> [What is and is not covered](#what-is-and-is-not-covered) before turning it on.

## The two kinds of wall

| Kind | Effect | Typical use |
| --- | --- | --- |
| **Screen** | The listed users and groups are kept out. Everyone else is unaffected. | A lateral hire who acted for the other side. |
| **Restricted** | Only the listed users and groups may enter. Everyone else is kept out, whatever they were granted. | A confidential deal team; an internal investigation. |

- Listing a **group** covers every member, including people who join later.
  This is the "negative group" / exclude list.
- Being listed on a restricted wall is **not a grant**. A listed party still
  needs a permission; the wall only stops everybody else.
- A wall can be **limited to permissions**. With none listed it blocks
  everything, including read. A restricted wall with no parties that lists only
  `update_*` and `remove_*` permissions is a **legal hold**: the objects stay
  readable but nobody can change or delete them. That goes for the author of a note too.
  The hold can be around the document or corpus, and name `annotations.update_note` or the
  permissions of the document or corpus itself. It can also be around one row of any model
  that has permissions, such as a folder, a badge or an annotation.
- A hold on a **discussion** names `conversations.update_conversation` (locking, pinning,
  restoring), `remove_conversation` (deleting), `update_chatmessage` (the text of a message)
  or `remove_chatmessage`. Around a corpus or document it covers the threads about it. It
  stops authors, moderators and superusers alike. People can still write new messages.
- A wall can have a start and an expiry, and can be switched off without being
  deleted.

## Putting up a wall

In the Django admin under **Walls → Ethical walls**, or in code:

```python
from walls import audit, barriers

with audit.actor(request.user):
    barriers.screen(
        "Lateral hire - Acme v. Beta",
        parties=[lateral_hire],          # users and/or groups
        objects=[acme_corpus],
        reason="Acted for Beta at previous firm",
        reference="CONF-2291",
    )
```

`barriers.restrict(...)` and `barriers.hold(...)` create the other kinds.
`Wall.add_parties`, `remove_parties`, `protect` and `unprotect` change an
existing wall.

### What to protect

Usually the **corpus**. A wall around a corpus also covers every document
filed in it, including documents filed later, the trash and earlier versions
(`opencontractserver/shared/services/authorization/wall_cover.py::register_cascades`).
Annotations, relationships, notes and discussion threads follow, because their
visibility is derived from corpus and document READ.

Protect corpuses and documents, not what hangs off them. A wall around a single
annotation, folder or thread hides that row wherever it is listed, searched, named or
exported, and says nothing about the text of the document or about the rows next to it. A
citation goes with the annotation that cites. What is in such a folder shows at the top of
the corpus, and the folder still shows in the address of each document that is filed in it.

**When the corpus is deleted**, its documents stay. Every wall around the corpus is put
around them first, trash and earlier versions included, and around the extracts, analyses,
conversations, notes and label sets that outlive it
(`shared/services/authorization/wall_cover.py::hand_down`). A document that is deleted
for good hands its walls down in the same way, to the conversations about it and to runs
without a corpus. That happens whichever way they are deleted, also while enforcement is
off, and is in the audit trail. If the wall was limited to a permission such as
`corpuses.read_corpus`, it is given the same one for what is left, such as
`conversations.read_conversation`. If it also protects something else, that goes on a copy
of the wall instead, named after the corpus, so that it takes nothing more from the rest.
Lift both to open what is left.

A research report that quotes the corpus is different. It is closed for good if walls are
enforced when the corpus is deleted, and not if they are only switched on later.

**A fork** is behind the walls of its source (`CorpusService.create_fork`), and so are the
copies of documents, conversations, labels and the label set that have a wall of their own
(`wall_cover.py::copy_walls`). It is the same wall, so lifting it opens both. A wall
that forbids no reading, such as a legal hold, stays with the source: whoever works on the
copy may change it, and what has to be kept is the original. Taking the source off the wall
leaves the fork on it, and a wall that goes up around the source later does not reach the
fork.

A wall can also go around a **single document**. It goes around the versions that replace
this one as well (`documents/versioning.py::add_version`), but not around earlier ones,
which stay in the history. Protect those too if they matter. The corpus stays readable;
that document, its annotations, notes and relationships, and anything search
would return from it, are hidden. OpenContracts normally lets READ on a corpus
stand in for READ on the documents filed in it. The document's wall is applied
where that happens: `shared/services/authorization/corpuses.py::covered_paths`.

A legal hold that should freeze a corpus's documents must list the document
permissions too (`documents.update_document`, `documents.remove_document`): a
permission-limited wall cascades for the child's own permissions. A held
document can still be moved to a corpus's trash, which changes the corpus. It
cannot be deleted from there.

A hold that lists `documents.remove_document` also keeps what else is recorded about the
document. An analysis, extract, column, annotation, relationship, corpus action or corpus
cannot be deleted while that would delete a result, metadata value, summary, path or
relationship of a held document, or the note that a run was given it
(`shared/services/authorization/deletion.py::reaching_a_hold`). Nor can another
document that is linked to it. The same goes for anyone whom a screen keeps from the
document. A citation belongs to the text that cites, so it keeps nothing. Deletions that
the system makes by itself and those in the Django admin are not checked.

An annotation goes with the one above it, and a row with the label that it carries. So a
hold or a screen around a single annotation also keeps whoever it stops from deleting those
above it, and a label that one of these carries (`labels.py::label_reaches_beyond`).

People cannot trash, move or rename a document that they are walled off from. Emptying the
corpus, or deleting a folder with its contents, still trashes it with the rest. It can
be restored.

## How it is enforced

`shared/services/authorization/policies.py` asks about the wall around the row itself, for
every model and every action. Two functions decide what creators, grants and the public flag
give, and both consult walls too, because rules ask them about parents:

- `shared/services/authorization/standard.py::by_own_rights` builds the queryset
  predicate behind `Model.objects.visible_to_user(user)`.
- `shared/services/authorization/standard.py::has_own_rights` answers
  `obj.user_can(user, permission)`.

A rule that lets someone in for any other reason applies the walls around what the row belongs
to:

| The rule says | Use |
| --- | --- |
| "The document is in a corpus they can read" | `corpuses.py::covered_paths`, with `on_one_of` as a condition on a row. Never `active_paths`, which only says that the document is there. |
| "They wrote it", "they moderate it" | `ethical_walls.py::scope_fence(user, corpus=..., document=...)`, a `Q` that drops rows whose corpus or document is walled off. `scope_walled` asks the same about one row. |
| Something about a corpus or document itself | `ethical_walls.py::fence(model, user, action)`, a `Q` on that model. `walled` asks the same about one object. |

Each `Q` is empty while enforcement is off, so it can be added without a
condition. The expected behaviour of each surface is in
`opencontractserver/tests/permissioning/test_ethical_walls.py` and
`test_ethical_wall_surfaces.py`.

## What is and is not covered

**Covered** when enforcement is on:

- Corpuses and documents, for reads and writes, through both
  `visible_to_user` and `user_can`.
- Rows whose rule requires corpus or document READ: annotations,
  relationships, notes, discussion threads, document relationships, document
  metadata, agent results, and corpus and folder document listings.
- Search: the retrieval scope every search surface starts from
  (`BaseService.filter_retrievable`).
- Exports and forks: the documents, metadata and paths they include.
- Moderation: a screened owner, moderator or administrator cannot moderate the
  matter's threads or read their history, and is not notified of replies.
- Replacing a document, and deleting it permanently.
- Visitors. A restricted wall shuts them out of public content too, sitemap
  included.
- What a screened user **made** about the walled matter: notes, threads, private
  chats, extracts, analyses, actions, metadata fields, posters, badges, feedback.
  Authorship does not reach back over the wall (`wall_cover.py::_ABOUT_A_MATTER`;
  `test_policies.py::WallReachTests` fails for a new model that is left out).
- Extracts and analyses without a corpus, as soon as one of their documents is
  behind the wall.
- `@`-mention search.
- The ingestion lists of a superuser. A row about a walled matter stays, without title,
  file name, owner and error text (`IngestionAdminService.behind_wall`). That includes the
  original of a document in the matter, unless it is in a corpus of its own.
- GraphQL, MCP and agent tools, to the extent that they resolve access through
  the functions above, which the service-layer rule requires.

**Not covered:**

- **Totals.** Corpus and folder document counts include walled documents, and the counts
  of a label set include walled labels.
- **A label on something that the person can read.** A wall around one label takes it out
  of every list of its set or analyzer, and nobody behind the wall can put it on
  anything, also with an import, or take it out of the set. Annotations that carry it
  still show it, also in an export.
- **A bulk upload without a corpus.** It goes to the uploader's personal corpus, but does
  not name it. The ingestion lists show its file name and owner, also when that corpus is
  behind a wall.
- **Names that repeat a title.** A folder name or a corpus description is part
  of the corpus, whatever it mentions.
- **Label sets that people made themselves.** The set that a corpus got for itself
  (`LabelSet.corpus`) is behind the wall. Any other has rights of its own, also if only
  the walled corpus uses it. Put a wall around it if its labels or title say too much.
- **Work that runs without a user.** Ingestion, embedding and other background pipelines
  read documents as the system. A wall does not stop processing; it stops people
  (`tasks/doc_tasks.py::_processing_refusal`). The run
  of an analyzer acts for whoever started it, so a wall ends it or leaves out the document
  (`AnalysisLifecycleService.still_allowed` and `documents_to_run`).
- **Votes.** They say nothing about its content.
- **Feedback on a structural annotation.** Only superusers can leave it, and the
  annotation can be shared by copies of a file in several matters.
- **Copies made before the wall went up.** Forks, exports, downloaded files,
  notifications already sent, and anything a user saved elsewhere.
- **A document that someone adds to another corpus.** That makes a copy without the wall,
  neither its own nor that of the corpus it comes from.
- **`user.has_perm()` for superusers.** Django answers `True` for an active
  superuser before any backend is asked. OpenContracts does not use that call
  for data access (superusers get no blanket data access), so walls bind
  superusers here. Set `WALLS_SUPERUSER_BYPASSES_WALLS=true` to exempt them.
- **Site administration.** Whoever can edit walls in the admin can lift one.
  That change is recorded in the audit trail.

Treat the first deployment with enforcement on as a rollout: put up a wall
around a test corpus and check each surface your users rely on.

## Uploads by a worker

What a worker uploads belongs to the owner of the corpus, but it is the worker that comes in.
So the walls around the account of the **worker** count, on every way in, and those around
the owner do not (`ethical_walls.py::_whose`). A token also needs somebody who could still
issue it (`CorpusAccessToken.why_invalid`), so it stops with a wall around **whoever issued
it**. That person may know the key.

| | Uploads |
| --- | --- |
| The owner is screened, and somebody else issued the token | go in. The owner sees nothing of them. |
| Whoever issued the token is screened | are refused. A superuser can issue a new token. |
| The worker account is screened | are refused, and so are its status requests |
| The corpus is on hold | are refused. The worker can still ask for the status. |
| The corpus is restricted | go in if the worker account and the issuer are parties |

`WorkerTokenAuthentication` asks at the door, and `require_live_token` once more when a
staged upload is processed and when the annotations of a ZIP are added. What an upload sets
off, such as an action of the corpus, acts for whoever made that action, and their own walls
count.

A token from before the issuer was kept has none to ask about. When you screen somebody,
revoke those that they made or know.

## Cost

With enforcement **off**: none.

With enforcement **on**:

- One short query finds out which walls stand in the way of this person, and what they take
  (`shared/services/authorization/ethical_walls.py::_walls_in_the_way`). An HTTP request asks
  once and remembers the answer, and so does an MCP call. Sockets and Celery tasks ask
  once for every list and every check, so a new wall takes effect while they run.
- **People no wall concerns** pay nothing else: their queries are the ones of an
  install without walls. A screen concerns the people listed on it. A restricted
  wall concerns everybody who is *not* listed, so the first one brings the cost
  below to nearly everyone. A wall limited to some permissions (a legal hold)
  leaves reading as it was.
- **People a wall concerns** pay for one or two short lookups of what is behind their walls,
  for each model that a rule asks about. What is behind a wall around a corpus is found by
  the IDs of the corpuses, and so on (`ethical_walls.py::_rows_behind`). A request does that
  once and puts the IDs into its queries. Rows that are added in the meantime count from the
  next request on. Above `MAX_WALLED_IDS` rows
  (`constants/permissioning.py`) the walls stay in the query as `NOT IN` subqueries, one
  for each place where corpus or document access is decided. So do those of queries that
  are built inside an event loop, as agent tools do, and there for everyone.
- A single-object check costs them one more indexed query for each permission it needs,
  on the row and on the parents its rule looks at (an annotation's document and
  corpus). A request remembers most of these answers, and after a list it knows them.

Measured on 216,000 synthetic annotations in 7,200 documents, 4 cores, PostgreSQL 16 with
the shared settings of this repository, for someone outside a restricted wall. The times
include building the query, which is most of a page. Measure your own install during the
rollout.

| Restricted wall around | Rows behind it | Putting the query together | Count of all visible annotations | First page of 20 |
| --- | --- | --- | --- | --- |
| 4 corpuses | 120 documents | 0.03 s | 0.11 s | 0.04 s |
| 30 corpuses | 900 documents | 0.04 s | 0.13 s | 0.06 s |
| 200 corpuses | 6,000 documents | 0.04 s | 0.13 s, as a subquery | 0.06 s, as a subquery |
| each of 6,000 documents | 6,000 documents | 0.04 s | 0.16 s, as a subquery | 0.06 s, as a subquery |

Lists of more than 1,000 IDs were no faster than the subquery, hence the limit.
[The script](../test_scripts/ethical_wall_query_cost.md) fills a database and measures how
long putting the query together takes, for 4 corpuses.

## Audit trail

`walls.AuditEvent` (admin: **Walls → Audit events**, read-only) records who changed
access, when, for which user or group, and on which object, what people were
[refused](#refusals), and if you want to, what they [opened](#openings):

- every change of a wall, its parties and its objects;
- every permission that is granted or revoked. Saving the same grants again records
  nothing. A new version of a document records the grants it takes over. Grants that go
  because their object or holder is deleted are not recorded, and neither are those that
  `remove_unread_grants`, `corpuses.0064` or the migrations `drop_unread_grant_tables`
  delete, which did not count;
- every corpus, extract, analysis, schema, analyzer, agent and corpus group that is made
  public or private (`made_public`, `made_private`), also along with a corpus. So is a
  document or version that is uploaded as public into a private corpus or none. The
  documents that open or close with their corpus have no entry of their own, and neither
  has the label set that a public corpus shows. In the admin site only the flag of a corpus
  or document does this;
- everyone who joins or leaves a group (`group_joined`, `group_left`);
- every change of `is_superuser`, `is_staff` or `is_active` of an account
  (`account_changed`);
- who moderates a corpus, and with which powers (`moderator_set`, `moderator_removed`);
- every key for a program that is made, changed or revoked: automation credentials, upload
  tokens and worker accounts (`credential_changed`). `detail` says what happened and what the
  key opens, and never holds the key;
- every run of `prune_audit_trail` that deletes something (`audit_pruned`).

All but the first two and the last are written by `shared/access_events.py`. A bare `QuerySet.update`
leaves no entry; use `set_public` there for the public flag.

Entries stay readable after the wall, user or group they mention is deleted.

The person comes from the way in: the user of the request (session or token), of the
socket, or of the MCP call. A Celery task acts for whoever queued it
(`shared/audit_actor.py`), and a worker upload for the account of the worker. The entry
names nobody if the system acts by itself: scheduled tasks, management commands,
migrations and the personal corpus of a new account. In a script, wrap the change in
`with walls.audit.actor(user):`.

Creating an object grants its creator rights, so a large import or extract adds several
rows for each document or cell. Only `prune_audit_trail` deletes old entries.
`WALLS_AUDIT_GRANTS=false` leaves grants out, and two of the [settings](#settings)
refusals. `AUDIT_OPENS=true` adds openings. Everything else is always recorded.

### Append-only

On PostgreSQL a trigger refuses to change or delete an entry, also from a script or a
queryset (`users/migrations/0036_audit_trail_is_append_only.py`). An entry only loses its
link to an account, group or wall that is deleted, and keeps the name. Delete old entries
with

```bash
python manage.py prune_audit_trail --older-than-days 365 --action grant
```

This stops slips and bugs. It does not stop whoever administers the database, and neither
does it stop `TRUNCATE`, which `manage.py flush` uses to empty all tables. For that, send a
copy of the entries somewhere they cannot reach.

### Refusals

| `action` | When |
| --- | --- |
| `write_refused` | somebody tried to change something and may not |
| `read_refused` | somebody asked for a row by its ID or address and cannot read it |

An entry has who tried, the permission it takes and the object, or no object for what
concerns none, such as creating one. In `detail`, `via` is the way they came, such as
`graphql deleteCorpus`, `mcp list_documents`, `agent update_document_note`,
`socket UnifiedAgentConsumer`, `task …` or `http GET /api/…`. A field further down in a
GraphQL query has `http POST /graphql/`. An agent acts for a person, so `via` tells its
attempts from theirs. `reason` is `wall` if an ethical wall or a legal hold around the
object, or around its corpus or document, was in the way. `one_of` is there if an address
without an owner fits that many objects: the person may have meant any of them.

Many people share the account of a worker, so an entry about one also says which upload
token it came with (`token_id`, and `token` for the start of the key) and who made that token
(`issued_by`, `issued_by_id`). Tokens from before that was kept have no issuer. For those,
look for the `credential_changed` entry of the token.

Code that refuses a write asks one of these, which end in `refused` or `went_without` in
`shared/services/authorization/__init__.py`:

| To check | Use |
| --- | --- |
| a row at hand | `BaseService.require_permission` |
| for one row among those the person may change | `one_of` |
| what stays with site administrators or authors | `BaseService.administers`, `owns`, `own_row` |
| what a batch leaves out because the person cannot read it | `went_without` |

Code that looks for one row to read uses one of these. The same lookup written out leaves no
entry. `tests/architecture/test_unseen_lookups.py` finds the usual form, one chain such as
`filter_visible(…).filter(pk=…).first()`, and not one that is spread over several statements:

| To find | Use |
| --- | --- |
| a row by its ID | `BaseService.get_or_none`, `is_readable` |
| the same among rows that are readable where they ask, such as those of a corpus | `BaseService.find` |
| a row by an address | a query, and `BaseService.not_found` if it finds nothing |
| several rows at once | a query, and `BaseService.not_found` for those that are missing |
| what belongs to one row, such as the messages of a thread | a query, and `not_found` for that row; it says nothing if they can read it |

- Nothing is stored before the answer is out (`shared/refusals.py`). So an entry survives
  a rollback, and lookups answer with the same queries whether or not somebody else's
  object exists. Sockets store after each message or agent turn, tasks at their end, MCP
  over SSE beside the answer, and scripts at once.
- `read_…` as the permission of a refused write says that the person could not even read
  what they wanted to use or change, for instance because of a wall. That is what a
  mutation, an agent tool that writes or an MCP tool that writes looked up by READ and did
  not find by ID or address, if it fails. If it succeeds all the same, that is a refused
  read. A lookup for the change itself names the change, whether or not the person can read
  the row: `removeAnnotation` leaves `remove_annotation`.
- A batch that leaves such rows out records them as refused writes although it succeeds
  (`went_without`). The answer stays the same, so it does not tell whether they exist.
- An ID or address that belongs to no row leaves nothing. The exception is somebody who may
  change no row of the kind, such as a worker account: that entry names no object.
- Somebody who reads a document through its corpus can read it, and is refused no read. If a
  write takes a grant on the document itself, the entry names what they wanted to do. A
  mutation that looks the document up by READ says so with `wanted_for`
  (`BaseService.get_or_none`).
- A refused read counts for the person behind the request only. The application also looks
  things up about others, such as the recipients of a notice. `attempt=False` says that
  nobody asked for a row.
- Pages ask again and again, so one person and object leave one refused read in
  `READ_REFUSED_ONCE_IN_SECONDS` for each kind of way in, such as `graphql` or `agent`. That
  takes the cache: without it, and in a script, each one is kept. So are all refused writes.
- A socket records somebody who sends a message after they lost access. If they do nothing,
  it closes and leaves no entry.
- `use_automationcredential` says that a credential lacks the scope for a write.
- One request leaves at most `MAX_REFUSALS_AT_ONCE` entries, writes first, and among them
  what the person cannot read. A line in the log says how many more there were.
- **Not recorded:** what a list or a search leaves out, also if it was filtered by an ID,
  visitors, the progress of an upload that belongs to somebody else, what the interface
  asks to show or hide a button, objects in a state that nobody could change them in
  (filed, locked, deleted), and the Django admin site, which applies no rules.

Most refused changes also write a line `Access denied: user=… action=… object=…` to the
application log, visitors included. It has IDs only. If a person asked for a row that they
may not change, the line is there even if no such row exists.

### Openings

With `AUDIT_OPENS=true` an entry `opened` says who opened which document or corpus, when,
and in `via` by which way: `graphql corpusBySlugs`, `mcp get_document_text`,
`agent ask_document`, `socket …`, `task …` or `http GET /api/…`. It is off by default,
because the table then grows with use and says what people work on. If a program came with
an API key of theirs, `api_key` and `api_key_id` say which. Refusals have them too.

- Somebody opens what they ask for by its ID or address and can read. So each lookup leaves
  one of two entries, `opened` or `read_refused`, and both come from the same places:
  `BaseService.get_or_none`, `is_readable` and `find` by themselves, other code with
  `authorization.opened` next to `not_found`.
  `tests/architecture/test_openings_are_recorded.py` finds code that has only one of them.
- The link to a file of a document counts as well, also in a list (`list documents`),
  because the storage that serves the file does not know who asks for it. An icon shows
  nothing and does not count.
- One person and object leave one entry in `OPENED_ONCE_IN_SECONDS` for each kind of way in.
  A page looks the same document up many times.
- Entries are stored when the answer is out, like refusals, and take no query before
  (`shared/openings.py`). If the server stops in between, they are lost.
- It counts when the row is looked up. A socket or query can still end for another reason.
- A mutation counts if it succeeds and looked the row up by READ. A run of an extract or
  analyzer opens documents for whoever started it.
- **Not recorded:** what a list or a search shows of a document, apart from links to files;
  visitors; scripts; the Django admin site; downloads that start from a link somebody has
  already.

Delete old ones with `prune_audit_trail --older-than-days 90 --action opened`.

## Settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `WALLS_ENFORCE_WALLS` | `false` | Apply walls. |
| `WALLS_SUPERUSER_BYPASSES_WALLS` | `false` | Exempt superusers. |
| `WALLS_AUDIT_GRANTS` | `true` | Also audit grants and revocations. |
| `AUDIT_REFUSED_WRITES` | `true` | Also audit refused writes. |
| `AUDIT_REFUSED_READS` | `true` | Also audit refused reads. |
| `AUDIT_OPENS` | `false` | Also audit who [opens](#openings) a document or corpus. |
