# Query Permission Patterns

Reference for how OpenContracts filters querysets by user permissions.

## Architecture Overview

Permission-filtered access is organised in **three tiers**:

```
Tier 0  Model managers           user_can() / visible_to_user()
        (authorization           — single-object + queryset gates
         primitives)             — internal foundation, NOT a public entry

Tier 1  Service packages         opencontractserver/<app>/services/
        (THE public layer)       — get_* / list_* / create_* / update_* / delete_*
                                 — every user-context caller goes here
                                 — BaseService.{get_or_none, filter_visible,
                                                filter_visible_qs,
                                                require_permission, user_has}
                                   provides the generic surface

Tier 1.5  Optimizers             Private prefetch / bulk-permission helpers
        (internal detail)        — live INSIDE services; not referenced
                                   outside their owning service
```

**Rule of thumb after Phase 6 (issue #1720):** resolvers, MCP/LLM tools, REST
views, and user-context Celery tasks **never touch Tier 0 directly**. They
call Tier 1. See [Enforcement](#enforcement).

## Migration Recipes — "I just got an `opencontracts.E001` error, what do I type?"

If you landed here from a Django `manage.py` error or a pytest failure
mentioning `opencontracts.E001` / "Tier-0 permission primitive", the
recipe below is the answer. Both the test and the system check route
through the same helper (`opencontractserver.shared.architecture_audit.
format_violation`), so the failure output you saw is the same content
as what follows — copy whichever recipe matches the identifier the
scanner flagged.

In every recipe: add the import once at the top of the file:

```python
from opencontractserver.shared.services.base import BaseService
```

Checks share what they look up with the HTTP request being answered, without being
told. Nobody hands a request to a service. A test that runs without the middleware and
wants the same uses `with request_memo.answering(request):`.

### Recipe 1 — `visible_to_user`

```python
# ❌ Forbidden
Model.objects.visible_to_user(user)
Model.objects.visible_to_user(user).get(pk=id)

# ✅ Listing visible rows (queryset, chainable like before)
BaseService.filter_visible(Model, user)

# ✅ IDOR-safe single-object fetch — returns None instead of raising;
#    collapses not-found and permission-denied into one branch
obj = BaseService.get_or_none(Model, pk, user)
if obj is None:
    return MyMutation(ok=False, message="Not found")
```

The "raises DoesNotExist on miss" form is intentionally gone. Returning
`None` is the IDOR-safe contract — callers must surface a single
generic error string for both "missing" and "forbidden" cases so the
two branches stay indistinguishable to the client. If the surrounding
code relied on `DoesNotExist`, replace the `try/except` with a
`if obj is None:` branch returning the same error.

### Recipe 2 — `user_can`

```python
# ❌ Forbidden
if not obj.user_can(user, PermissionTypes.UPDATE):
    return MyMutation(ok=False, message="Denied")

# ✅ Fail-fast gate — returns "" on grant, error string on denial
error = BaseService.require_permission(obj, user, PermissionTypes.UPDATE)
if error:
    return MyMutation(ok=False, message=error)
```

```python
# ❌ Forbidden (boolean UI flag)
can_edit = obj.user_can(user, PermissionTypes.UPDATE)

# ✅ Boolean for UI-state fields (can_edit_summary, can_view_history, etc.)
can_edit = BaseService.user_has(obj, user, PermissionTypes.UPDATE)
```

`require_permission` is for resolvers that need to abort with an error
message. `user_has` is for resolvers that need a `True/False` to feed a
UI-state GraphQL field. Don't reach for `not BaseService.require_permission(...)`
when you can use `BaseService.user_has(...)` directly.

### Per-row fields in a list

A resolver runs once per row, so a permission check inside one costs a query
per row. Rows loaded through `config/graphql/core/pages.py::as_page` answer
such a field together, on the first row that asks. Connections and fields that return
a plain list do this on their own (`list_as_pages`).

- **Foreign keys** through `resolve_visible_fk` and **`myPermissions`** are
  already answered per page. A type with its own `get_node` takes part only if
  it registers with `batch_fk=True`, which declares that `get_node` and
  `get_queryset` apply the same rule.
- **Anything else** (a count, the viewer's vote) goes through
  `answer_for_page(row, info, field, load)`. `load` receives all rows and must
  apply the same visibility rule as the single-row query it replaces.

### When the generic helpers aren't enough

If a dedicated per-app service method exists that matches your
operation semantically (e.g. `CorpusDocumentService.get_corpus_document_by_slug`,
`ConversationService.get_threads_for_corpus`, `AnnotationService.get_document_annotations`),
prefer it — it may layer prefetches, request-scoped caching, or extra
domain logic on top of the generic `BaseService.*` call. The per-app
service inventory below lists every one.

If your operation is a complex multi-object flow that doesn't fit
either bucket, that's a signal to add a new method to the relevant
per-app service rather than re-composing inline. The point of the rule
is that permission-laden orchestration stops being "the same six lines
copy-pasted everywhere" and starts being named, testable, importable
operations.

## The `BaseService` entry point

`opencontractserver.shared.services.base.BaseService` is the generic surface
every per-app service inherits. It centralises the four cross-cutting
operations that resolvers / tools used to inline against Tier 0:

| Method | Use for | Returns |
|--------|---------|---------|
| `BaseService.filter_visible(Model, user, **kwargs)` | Listing a model's visible rows. `**kwargs` go to the manager's `visible_to_user(...)`: for documents, the corpus to read in and whether to load the label badges. | `QuerySet` |
| `BaseService.filter_visible_qs(queryset, user, **kwargs)` | Same intent as `filter_visible`, but starts from an **existing queryset or related manager** — chains the queryset's own `visible_to_user` so the visibility predicate stays in the same `WHERE` expression tree as any prior `.filter(...)` clauses (no correlated `pk__in` subquery). Use this in `DjangoObjectType.get_queryset` overrides and reverse-relation field resolvers. Requires a model whose *queryset* carries `visible_to_user` (`PermissionManager`, `PermissionedTreeQuerySet`, per-app QuerySets); models that keep the bare `BaseVisibilityManager` (`UserExport`, `UserImport`, ...) fail closed with `TypeError` — use `filter_visible(Model, user).filter(pk__in=related.values("pk"))` for those (see `config/graphql/user_types.py::_filter_visible_transfers`). | `QuerySet` |
| `BaseService.filter_retrievable(Model, user, *, corpus_id=None, document_id=None, history=False)` | The `Annotation` or `Relationship` rows a **search** may return. It finds what the caller can already list in that scope: the corpus view inside a corpus, the cross-corpus listing outside one. Start every retrieval from it and only narrow it. See [Retrieval scope](../permissioning/consolidated_permissioning_guide.md#retrieval-scope). | `QuerySet` |
| `BaseService.retrieval_documents(user, *, corpus_id=None, document_id=None, history=False)` | The documents those rows come from, for resolving a shared structural hit to one copy. | `QuerySet` |
| `BaseService.get_or_none(Model, pk, user, permission=None)` | IDOR-safe single-object fetch — returns `None` for both not-found and not-permitted so callers cannot enumerate via differential errors. | Instance \| `None` |
| `BaseService.is_readable(Model, pk, user)` | Whether `get_or_none` would find the row, for checks that discard it. | `bool` |
| `BaseService.require_permission(instance, user, permission, *, error_message=None)` | Fail-fast gate on a single object. Returns `""` on grant; a human-readable denial string otherwise — feed it straight into a `ServiceResult` / `ok=False` envelope. ⚠️ Truthy on **denial** (inverse of the legacy `if user_can(...)` idiom — see the in-method docstring). | `str` |
| `BaseService.user_has(instance, user, permission)` | Boolean yes/no for UI-state fields (`can_edit_summary`, `can_create_labels`, etc.). | `bool` |

To check many rows, use `BaseService.allowed(rows, user, permission)` (the rows that
allow it), `BaseService.rights(rows, user)` (everything, for each row) or
`BaseService.get_all_or_none(Model, pks, user, permission)` (all of them, or `None`).
They give the answers of `user_has` without a query for each row. GraphQL takes
`myPermissions` from `rights`, once for each page. Connections and fields that return a
plain list both make pages (`config/graphql/core/pages.py`).

A service that has chosen rows by a rule of its own, such as the annotations of a document
in a corpus, returns them through `BaseService.checked`. The hook of the
GraphQL type then does not filter them again by the rule for rows of any corpus.

### Names inside the authorization package

Each question has one name for many rows and one for a loaded row.
`tests/permissioning/test_rights_of_lists.py` compares the two for every model.

| Question | Many rows | One row |
|----------|-----------|---------|
| May they do this? The whole rule of the model (`policies.py`) | `visible`, `allowed`, and `rights` for every action | `can` |
| Does the row itself give it to them: author, grants, public flag (`standard.py`)? | `by_own_rights`, `rows_by_own_rights` | `has_own_rights` |
| Is it theirs, for what stays with an author (`roles.py`)? | `owned_rows` | `owns`, and `own_row` by ID |
| Do they run this installation (`roles.py`)? | | `site_admin`, and `administers` before a write |

`may` is `can` for what somebody attempts: it leaves a record of a refusal, and is behind
`require_permission` and `user_has`. With `attempt=False` it only asks, and so does `owns`.
`rights_by_name` is what the API calls some `rights`.

Who may change a row is said once for each model, as a `Rule` (`rules.py`): `notes.CHANGES`,
`annotation_rights.CHANGES`, `sources.CELL_CHANGES`. `where` is the query, and `allows` the
check of one row (`tests/architecture/test_policy_register.py`). Ask the functions above and
not the rule itself: it says nothing about READ or a wall around the row.

## Tier-0 primitives (internal foundation)

`visible_to_user(user)` (lists) and `user_can(user, instance, permission)`
(single objects) live on managers and querysets. They are **not** the entry point
for application code: they power `BaseService.*` and the per-app services.

Neither holds a rule. Both ask the model's policy, so a list and a check cannot
disagree. `opencontractserver/shared/services/authorization/policies.py` has one
entry for each model that answers for access, in words and in code. A model without
one raises `TypeError`.

**To add a model:** give it a manager based on `BaseVisibilityManager`. Add an entry to
`POLICIES`, `STANDARD` if creator, grants and public flag describe who may see it,
and a row to `build_rows` in `tests/permissioning/test_policies.py`, which then
checks the list against the check for every kind of user. Do not override the two
methods (`tests/architecture/test_policy_ownership.py`).

**To find out why someone has access or not:**
`python manage.py explain_access <account> <app.Model> <pk> [action]`, or
`authorization/explain.py::explain_access` in code. The account is a username or a
user ID. Most refused changes are logged by ID (`authorization/__init__.py::refused`),
which gives the arguments. Refused reads are in the audit trail only.

## Per-app service inventory (Tier 1)

| App | Service module | Key methods |
|-----|----------------|-------------|
| `corpuses` | `services/corpus_service.py` (`CorpusService`) | `get_by_slug` (the one lookup by corpus slug, with an optional creator slug; a corpus slug alone can match several corpora), `delete_corpus`, `set_visibility`, `update_description`, `fork`, `re_embed`, `grant_creator_permissions`. Some also take the ID of the corpus (`…_by_id`) |
| `corpuses` | `services/corpus_documents.py` (`CorpusDocumentService`) | `get_corpus_documents` (corpus-as-gate), `get_corpus_documents_visible_to_user` (MIN-perm), `get_corpus_document_by_slug` (with an optional creator slug; a document slug alone can match several documents of a corpus), `add_documents_to_corpus`, `remove_documents_from_corpus` (also `…_by_id`) |
| `corpuses` | `services/corpus_actions.py` (`CorpusActionService`) | `create_action`, `update_action`, `add_template`, `run_action` (on one document), `batch_run_action` |
| `corpuses` | `services/labels.py` (`CorpusLabelService`) | `list_offered`, `find_or_add` (for people), `ensure` (for imports and agents) |
| `corpuses` | `services/votes.py` (`CorpusVoteService`) | `vote`, `take_back` |
| `corpuses` | `services/corpus_groups.py` (`CorpusGroupService`) | `list_visible_groups`, `get_group_by_id`/`get_group_by_ref` (IDOR-safe, pk or slug), `get_group_corpora_visible_to_user` (call-time member-corpus gate for `search_across_corpora`), group CRUD |
| `corpuses` | `services/folders.py` (`FolderCRUDService`) | `get_visible_folders`, `get_folder_by_id`, `create_folder`, `update_folder`, `move_folder`, `delete_folder` (also `…_by_id`) |
| `corpuses` | `services/folder_documents.py` (`FolderDocumentService`) | `move_document_to_folder`, `move_documents_to_folder` (also `…_by_id`), `get_document_folder` |
| `corpuses` | `services/lifecycle.py` (`DocumentLifecycleService`) | `get_deleted_documents`, `soft_delete_document`, `restore_document`, `permanently_delete_document`, `empty_trash`, `empty_corpus`. All but the first two also as `…_by_id` |
| `corpuses` | `services/paths.py` (`CorpusPathService`) | `DocumentPath` disambiguation internals |
| `documents` | `document_service.py` (`DocumentService`) | `create_document`, `change_creator`, `check_user_upload_quota`, `validate_file_type`, `retry_processing` |
| `documents` | `services/ingestion_sources.py` (`IngestionSourceService`) | `create`, `update`, `delete`, `for_upload` (only for whoever made the source) |
| `documents` | `services/actions.py` (`DocumentActionsService`) | `get_document_actions` |
| `documents` | `services/addresses.py` (`DocumentAddressService`) | `resolve` (the one lookup by the slugs in a document's URL; never look a document up by its slug alone), `paths_in` (the link that opens a document in a corpus for one user) |
| `documents` | `services/relationships.py` (`DocumentRelationshipService`) | `get_visible_relationships`, `get_relationships_for_document`, `get_relationship_counts_by_document`, `user_has_permission`, `create`, `update`, `delete`, `delete_all` |
| `documents` | `services/summaries.py` (`DocumentSummaryService`) | `revise` (the one way to write a summary for a user) |
| `documents` | `services/versions.py` (`DocumentVersionService`) | `get_version_counts_by_tree`, `get_contributors`, `can_restore`, `restore_to_version` |
| `annotations` | `services/annotation_service.py` (`AnnotationService`) | `get_document_annotations`, `get_corpus_annotations`, `get_extract_annotation_summary`, `place_for` (where somebody may add one), `create`, `create_link`, `delete` |
| `annotations` | `services/geographic_service.py` (`GeographicAnnotationService`) | `create`, and the pins of the maps |
| `annotations` | `services/relationship_service.py` (`RelationshipService`) | `get_document_relationships`, `get_relationship_summary`, `create`, `change_ends`, `edit_all`, `delete`, `delete_all` |
| `annotations` | `services/label_service.py` (`LabelService`) | `require_change`, `delete_labels`, `add_to_set`, `remove_from_set` |
| `annotations` | `services/note_service.py` (`NoteService`) | `create_note`, `update_note` |
| `analyzer` | `services/analysis_service.py` (`AnalysisService`) | `check_analysis_permission`, `get_visible_analyses`, `get_analysis_annotations` |
| `analyzer` | `services/analysis_lifecycle_service.py` (`AnalysisLifecycleService`) | `make_public`, `start_document_analysis`, `delete_analysis` |
| `extracts` | `services/extract_service.py` (`ExtractService`) | `check_extract_permission`, `get_visible_extracts`, `get_extract_datacells`, `create`, `update`, `iterate`, `add_documents`, `remove_documents`, and the same for schemas and their columns |
| `extracts` | `services/metadata.py` (`MetadataService`) | `get_corpus_metadata_columns`, `get_document_metadata`, `get_documents_metadata_batch`, `check_metadata_mutation_permission`, `create_column`, `update_column`, `delete_column`, `set_document_value`, `delete_document_value` |
| `conversations` | `services/conversation_service.py` (`ConversationService`) | `get_threads_for_corpus`, `get_corpus_thread`, `get_messages`, `get_corpus_conversation_counts`, `can_read`, `filter_readers`, `get_message_for_edit`, `moderate`, `start_thread`, `post_message`, `save_to_workspace` |
| `conversations` | `services/moderators.py` (`ModeratorService`) | `appoint`, `dismiss`, `change_permissions` (only for the creator of the corpus) |
| `conversations` | `services/votes.py` (`DiscussionVoteService`) | `vote_on_message`, `vote_on_thread`, `take_back_from_message`, `take_back_from_thread` |
| `users` | `services/user_service.py` (`UserService`) | `get_visible_users`, `check_user_visibility` |
| `users` | `services/exports.py` (`UserExportService`) | `start` |
| `enrichment` | `services/enrichment_runs.py` (`EnrichmentRunService`) | `start` (references in a corpus, and the crawl), `discover` (for authority administrators) |
| `research` | `services/research_reports.py` (`ResearchReportService`) | `start_by_id`, `cancel` |
| `badges` | `services/badge_service.py` (`BadgeService`) | `get_visible_user_badges`, `check_user_badge_visibility`, `create`, `update`, `delete`, `award`, `revoke` |
| `agents` | `services/agent_configuration_service.py` (`AgentConfigurationService`) | `list_visible_agents`, `search_mentionable_agents`, `get_active_agents_by_slugs`, `get_agent_by_id`, agent CRUD |
| `agents` | `services/agent_action_result_service.py` (`AgentActionResultService`) | `list_visible_results` |
| `agents` | `services/corpus_memory_service.py` (`CorpusMemoryService`) | `get_memory`, `edit_memory`, `list_history`, `can_edit_shared`, `switch` |
| `notifications` | `services/notification_service.py` (`NotificationService`) | `list_for_user`, `get_for_user`, `unread_count`, `mark_read` / `mark_unread` / `mark_all_read`, `delete_for_user` |
| `feedback` | `services/user_feedback_service.py` (`UserFeedbackService`) | `approve_annotation`, `reject_annotation` |
| `worker_uploads` | `services/corpus_access_token_service.py` (`CorpusAccessTokenService`) | `list_for_corpus`, `create_token`, `revoke_token` |
| `worker_uploads` | `services/worker_account_service.py` (`WorkerAccountService`) | `list_visible_accounts`, `create_worker_account`, `set_active` |
| `worker_uploads` | `services/worker_document_upload_service.py` (`WorkerDocumentUploadService`) | `list_for_corpus` |

## Permission models by object type

| Object | Own Permissions | Inherited From | Pattern |
|--------|----------------|----------------|---------|
| Corpus | Object (direct) | — | `read_corpus` via `corpususerobjectpermission` |
| CorpusGroup | Object (direct) | — | `read_corpusgroup` via `corpusgroupuserobjectpermission`; member corpora additionally gated per-user at read time (`CorpusGroupService.get_group_corpora_visible_to_user`) |
| Document | Object (direct) | — | `read_document` via `documentuserobjectpermission` |
| Annotation | None (inherited) | Document + Corpus | Active corpus membership supplies READ. Writes retain both checks. |
| Relationship | None (inherited) | Document + Corpus | Same as Annotation |
| Note | Its author | Document + Corpus | Same as Annotation, and its author keeps every right. Visitors see public notes only |
| Analysis | Hybrid | Own + Corpus | Own object permissions + corpus visibility |
| Extract | Hybrid | Own + Corpus | Own object permissions + corpus visibility |
| Conversation (chat) | Object (direct) | — | Never opened by its corpus or document |
| Conversation (thread) | Object (direct) | Corpus + Document | Also open to whoever can read both |

## Key patterns

### Document access in a corpus

Use `CorpusDocumentService.get_corpus_documents` or `BaseService.filter_visible(Document, user, corpus_id=pk)` for current corpus members. Both require corpus READ. Omit the context for standalone search. A supplied but missing corpus must deny. Use `get_corpus_documents_visible_to_user` for operations that explicitly require both grants.

[The shared authorization package](../permissioning/consolidated_permissioning_guide.md#where-to-change-a-permission) owns the policy. Use `parent_rights` for inherited permissions, `source_visible` for private results and `BaseService.filter_visible` for an ordinary list. Keep the creator, group, action and public checks out of transports. Write gates and private-source checks are independent of inherited READ.

### Rules about the rows a row points at

Ask with `Exists(rows_by_own_rights(Model, user).filter(pk=OuterRef("…_id")))`, as
`authorization/links.py::_readable` does for citations, when queries are about a few rows
of a large table. `field__in=rows_by_own_rights(…)` suits queries that cover much of the table.
Do not load the readable ids and put them into the query: it grows with the library
([measurements](../test_scripts/citation_access_query_cost.md)).

A `get_queryset` hook filters the rows it is given. `filter(pk__in=<all visible rows>)`
checks access for the whole table.

### Request-Level Caching
What services and resolvers remember about access for one request goes in
`opencontractserver/shared/request_memo.py::request_memo`, with the user in the key.
Grant changes and GraphQL mutations empty it. Code that changes rights in another way,
and checks them in the same request, calls `forget_memos`.

### Grants on single objects
A check looks up the grants of a person on a row once for a request, however often the row
is loaded. They are in the same memo as everything else
(`opencontractserver/shared/grant_cache.py`), so nothing is remembered outside a request or
a single decision, and nothing hangs on the rows. For a page, `BaseService.rights` looks
all of them up at once (`grant_cache.py::load_grants`), and GraphQL fields ask
`config/graphql/core/permissions.py::viewer_rights`.

`set_permissions_for_obj_to_user`, the Walls admin forms and changes to group membership
make what was remembered useless, also in requests that other threads are answering. Only
direct writes to the grant tables need `grant_cache.py::permission_grant_change` around
them.

Tests: `opencontractserver/tests/permissioning/test_grant_cache.py`.

### IDOR Protection
Mutations use `BaseService.get_or_none` with unified error messages to prevent
object ID enumeration. The helper returns `None` for both not-found and
not-permitted, so the caller surfaces a single string that does not leak
which condition failed.

## Enforcement

CI also runs `test_authorization_consumers.py` against GraphQL, the sockets and all of `opencontractserver/`, services included. It flags direct manager checks, `walls` imports, object permission tables and common inline actor checks. Outside services it also flags rows fetched by their creator, id or slug alone. E001 remains scoped to GraphQL.

See [`docs/development/architecture_invariants.md`](../development/architecture_invariants.md)
for the invariant index and the pattern for adding new ones.

Two independent layers point at the same scanner
(`opencontractserver/shared/architecture_audit.py`) so a violation cannot
slip through either:

1. **Django system check** (`opencontractserver/shared/checks.py`,
   registered via `users/apps.py:ready()`). Fires on every management
   command — `manage.py runserver`, `migrate`, `shell`, `test`,
   `check --deploy`. Emits `opencontracts.E001` and blocks the command
   with a non-zero exit code on any inline Tier-0 use. This is the
   "fail on startup" guardrail — devs see violations immediately on
   the first `manage.py` invocation, not only when CI runs pytest.
2. **Pytest invariant**
   (`opencontractserver/tests/architecture/test_graphql_service_layer.py`).
   Runs in CI on every push, alongside `test_authorization_invariants`
   and `test_security_hardening`. Pins the same scanner plus a
   regression test that the Django check stays registered.

The allowlist
(`opencontractserver.shared.architecture_audit.ALLOWED_FILES`) is empty.
Every `config/graphql/` module is scanned (recursively, including
subpackages such as `core/`) — `filters.py`
no longer needs an entry because its only remaining references to forbidden
identifiers are inside comments (which the AST scanner already ignores).

When you add a new resolver/mutation/MCP tool/REST view that needs
permission-filtered access, either:

1. Call an existing dedicated service method (preferred when one matches your
   operation semantically).
2. Call `BaseService.{get_or_none, filter_visible, filter_visible_qs,
   require_permission, user_has}` directly for generic "list visible X" /
   "chain visibility onto an existing queryset" / "fetch X for user" /
   "gate write on X" / "boolean has-perm-on-X" operations.

Do **not** import Tier-0 identifiers into consumer code.

## See Also

- `docs/permissioning/consolidated_permissioning_guide.md` — full permissioning architecture
- `docs/architecture/sharing.md` — object sharing patterns
- `docs/refactor_plans/2026-05-19-service-layer-centralization-design.md` — the design that produced this layering
