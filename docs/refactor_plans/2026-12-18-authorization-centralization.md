# One home for OpenContracts authorization

**Design for review · 18 December 2026 · checkout `e6754690a78ee989e6a356a32f7fe6cbf53de7a3`**

> **Historical design review.** This document records the original findings and proposed decisions. The [consolidated permissioning guide](../permissioning/consolidated_permissioning_guide.md#where-to-change-a-permission) describes the implemented rules. The approved work also includes the database constraint, publication preflight and scoped viewer fields.

## Recommendation

Keep the existing app services and Django APIs. Put the decisions they share in one in-process package, `opencontractserver/shared/services/authorization/`. Give each business question a named Python function. Managers, GraphQL, tools and workers should be able to ask the same question without knowing Guardian codenames, joins or which parent grants count.

Start with the standard document rule and the duplicated lookup helpers. Then move the common parent and source rules. These unlock the largest reductions without first resolving the disputed cases. **Target at least 600 fewer production code lines overall, including 315 fewer in the core policy work.** This is a proposed acceptance threshold. No application code, data, permissions or tests changed in this review.

The most consequential finding is the publication worker's second document update, which can undo the model's cross-owner exclusion. Other decisions concern moderation, mention search, revocation, inherited access and permission displays. [Review these separately](#decisions-that-require-owner-approval) before changing behavior or test expectations.

For implementation, jump to the [proposed API](#proposed-shared-service), [deletion budget and delivery order](#migration-and-deletion-budget) or [verification gates](#verification-and-release-gates).

## What is centralized today

The [May service-layer plan](2026-05-19-service-layer-centralization-design.md) moved many lookups behind application services. It treated managers as the finished foundation. The next step is to unify the rules *under* that boundary. Paths below are relative to `opencontractserver/` unless they start with `config/`, `frontend/` or `docs/`. Line numbers refer to the reviewed commit.

| Existing owner | What it does well | Where responsibility splits |
| --- | --- | --- |
| [BaseService](../../opencontractserver/shared/services/base.py#L36) and [conventions](../../opencontractserver/shared/services/conventions.py#L72) | Standard list, filtered queryset, opaque lookup, boolean check and service error. Related querysets retain their parent filter. Unsupported inputs to `filter_visible_qs` raise. | READ lookup filters first. Other actions fetch and check, without implicitly requiring READ. `require_permission` returns an empty string on success. `user_has` returns a boolean. Both dispatch independently. |
| [UserCanMixin and instance adapters](../../opencontractserver/shared/user_can_mixin.py#L46) | Normalize actor IDs and route instance checks through the model manager. | A queryset's `user_can` does not enforce its WHERE clause. Some overrides go through a scoped queryset for READ. Many list methods treat `None` as anonymous, while the default object check denies it. A missing requester for a queued job must never become a guest. |
| [PermissionTypes](../../opencontractserver/types/enums.py#L37) and [permissioning helpers](../../opencontractserver/utils/permissioning.py#L40) | Common actions, Guardian writes, grant collection and default object checks. Normal superusers have no blanket data grant. | Writer, checker, metadata services and serializers separately interpret actions. The utility imports `combine` from GraphQL. A second `get_for_user_or_none` at line 526 uses `_default_manager`, READ only, a capability check and different malformed-ID handling. |
| [Grant snapshots](../../opencontractserver/shared/grant_cache.py#L132), [request optimizer](../../opencontractserver/utils/permission_optimizer.py#L69), [prefetches](../../opencontractserver/shared/prefetch_attrs.py#L63) | Reuse grants across checks. Track actors, group changes, held objects, connection/transaction state, rollback and serialization. Admin edits and membership changes participate through `shared/admin.py:13` and `users/signals.py:12`. | The final document/corpus decision has a separate cache. The opt-in boolean cache in `shared/permission_cache.py:79` has no production scope entry in the scan. Enabling it would be a separate change. |
| [GraphQL architecture audit](../../opencontractserver/shared/architecture_audit.py#L26) | CI and Django check `opencontracts.E001` enforce the same ban on `visible_to_user`, `user_can` and `user_has_permission_for_obj` in scanned GraphQL modules. | The check permits Guardian shortcuts, raw permission helpers and inline role/ownership gates. It does not scan WebSockets, REST, MCP, LLM tools or workers. |
| [Relay](../../config/graphql/core/relay.py#L179) and [permission fields](../../config/graphql/core/permissions.py#L101) | Typed node registration, list filters, nullable foreign-key resolution and common permission formatting. | A custom node hook takes precedence over the type queryset. The default can be identity when no hook exists. FK traversal has its own hook precedence at line 585. Field disclosure, node lookup and list membership can be different decisions. |

### How much code bypasses or repeats these paths

An AST inventory covered 696 tracked Python files under `config/` and `opencontractserver/`, omitting test modules/directories, conftest and migrations. It found 44 classes with a base named `BaseService`, 28 definitions named `visible_to_user` (including a protocol, service and forwarding methods) and 10 named `user_can`. Counts below measure migration work. A call can be correct delegation. Matching by final identifier can include unrelated methods and miss dynamic calls or aliases.

| Surface | `visible_to_user` | `user_can` | What to migrate |
| --- | ---: | ---: | --- |
| GraphQL | 0 | 0 | 105 `filter_visible`, 11 `filter_visible_qs` and 82 `get_or_none` calls already follow service conventions. Seven mutation modules also call the older lookup 31 times. Mention search uses Guardian directly three times. |
| Application service paths | 40 | 70 | Keep named operations. Remove the predicates, parent intersections and grant lookups repeated inside them. |
| LLM code | 44 | 5 | Start with `llms/tools/core_tools/extracts_and_analyzers.py` (12 list calls), `documents.py` (7) and vector stores. |
| MCP | 26 | 0 | Tools 16, resources 6, server 4. Preserve per-call corpus checks and explicit document scope. |
| WebSockets | 2 | 0 | Both are agent configuration lookups in the unified consumer. |
| Task paths | 0 | 4 | Document tasks and extract orchestration. Keep execution-time checks. |
| Models, shared code, utilities, admin, other | 44 | 11 | Includes legitimate delegation, discovery views and enrichment. |
| **Total** | **156** | **90** | Review an actual decision once, then migrate its callers together. |

Other consolidation opportunities are measurable independently.

- **29** ORM keyword lookups containing `permission__codename` across **7** files. This undercounts dynamic lookups and filters by permission ID. **91** calls to the main grant writer across **40** files, including **34** in GraphQL. Of the 91, **73** pass `[CRUD]` and **16** pass `[ALL]`. A common argument does not prove common intent. Distinguish initialization from replacement before combining.
- **136** identical two-line login checks in **25** GraphQL modules. These all raise `PermissionDenied()`. The inner mutation functions have a different signature from the existing decorator and preserve rate-limit naming. **102** three-line field methods forward unchanged to the shared resolvers. Custom folder and label resolvers need separate handling.
- **67** loads or literal `getattr` uses of `is_superuser` in **35** Python files, including **30** in GraphQL. This includes helper references. Classify each as administrative authority, data access, presentation or unrelated plumbing before moving it.
- A text scan of frontend source found **71** `PermissionTypes.CAN_*` references in **24** files, including the converter. Some are UI affordances. Never use these counts as a proxy for server enforcement.

## Rule inventory and duplication

### Ordinary grants, lookups and grant changes

1. **Standard READ.** Public, creator, direct READ or group READ appears in [BaseVisibilityManager](../../opencontractserver/shared/Managers.py#L165), [PermissionQuerySet](../../opencontractserver/shared/QuerySets.py#L348), its [DocumentQuerySet subclass](../../opencontractserver/shared/QuerySets.py#L431) and a tree variant at line 196. Document hardcodes what the parent derives from model metadata. The tree path materializes IDs through Guardian, disables global and superuser grants, and falls back to public/creator on an exception. Preserve tree fields, manager selection, missing-table behavior, ordering, distinctness and document prefetch flags as separate concerns.
2. **Object actions.** [Default check](../../opencontractserver/utils/permissioning.py#L301) gives creators all actions and the public READ only. EDIT checks UPDATE, DELETE maps to `remove`, CRUD requires four actions and ALL adds COMMENT, PERMISSION and PUBLISH. Public READ can satisfy the READ component. Grant collection alone does not express those semantics. Its fallback without dedicated Guardian tables returns creator CRUD or public READ. Preserve this distinction for labels.
3. **Writes.** `utils/permissioning.py:85–125` separately expands CRUD and ALL, clears existing grants unless `is_new`, and reassigns. EDIT is absent from the writer map. This is a storage primitive with no authorization of the caller. The actor, beneficiary and target must remain distinct. Preserve the special corpus creator bundle at `corpuses/services/corpus_service.py:430`. Keep admin form writes and invalidation inside the same transaction.
4. **Lookup.** Both helpers hide inaccessible primary keys. `utils/permissioning.py:526` explicitly handles null keys and unsupported managers, catches ValueError and TypeError. `shared/services/conventions.py:72` uses `objects`, also catches OverflowError and supports write checks. Preserve old signatures and errors in adapters. Do not add READ to all write checks.

### Parent access, ownership and purpose

| Business question | Current behavior and relevant code | Shared rule to own it |
| --- | --- | --- |
| Which documents belong to a readable corpus? | [CorpusDocumentService](../../opencontractserver/corpuses/services/corpus_documents.py#L153) checks corpus READ, then active paths by default. Deleted and CAML inclusion are explicit options. Slug/ID helpers use this scope. MCP tools/resources, discovery's within-corpus search and full-source exports use it. | `corpus_contents` owns the membership gate. Keep lifecycle and CAML selection explicit. |
| Which of those documents may this viewer browse individually? | [Same service, line 201](../../opencontractserver/corpuses/services/corpus_documents.py#L201) intersects membership with document visibility. `config/graphql/corpus_types.py:240` and `enrichment/services/enrichment_service.py:67` use this. Group retrieval intersects current M2M membership and readable corpora at `corpuses/services/corpus_groups.py:86`. | `individually_readable_documents` composes the first scope with standard document READ. Never choose the wider scope from a client flag. |
| Who can change a corpus? | [Corpus mutations](../../config/graphql/corpus_mutations.py#L652) first resolve a readable corpus. [CorpusService](../../opencontractserver/corpuses/services/corpus_service.py#L49) restricts description/icon to the creator, visibility to PERMISSION, deletion to DELETE plus personal-corpus and lock guards. Folder and lifecycle operations repeat parent READ, UPDATE or DELETE. Adding a document also requires document READ at `corpuses/services/corpus_documents.py:558`. | Separate `change_visibility`, `edit_branding`, `delete_corpus`, `add_document` and folder actions. A folder inherits its corpus at `corpuses/models.py:2136`. Keep locks, validation and mutation order in app services. |
| May a source contribute a row, or may someone open its details? | [Source visibility](../../opencontractserver/utils/source_visibility.py#L99) tests the source itself. [AnalysisService](../../opencontractserver/analyzer/services/analysis_service.py#L33) and [ExtractService](../../opencontractserver/extracts/services/extract_service.py#L33) also require READ on the attached corpus when present. Each repeats public/creator checks, then builds similar user/group and parent SQL for lists. Extract excludes guests even when public at `extracts/models.py:201`. | `read_source` and `read_source_details`. Use the same action for direct detail and detail list. Keep analysis and extract guest behavior explicit. |
| Which document relationships or references may appear? | [DocumentRelationship](../../opencontractserver/documents/services/relationships.py#L202) needs both documents and any corpus. Its action checker at line 377 tests the requested action on each. [CorpusReferenceService](../../opencontractserver/enrichment/services/corpus_reference_service.py#L92) has source-only and source-plus-target views. | Reuse endpoint checks. Preserve the distinct products, including source-only aggregate views and nullable targets. |

### Annotations and relationships have the most overlapping policy

Consider a non-structural row on a private document in a readable corpus, created by an extract. A single request can encounter four implementations.

1. **Collection.** [AnnotationQuerySet](../../opencontractserver/shared/QuerySets.py#L518) applies the deleted-path exclusion, document or shared structural set, optional corpus and source checks. It reconstructs direct and group grants as correlated SQL. Its guest branch is structural only. [RelationshipManager](../../opencontractserver/shared/Managers.py#L1115) composes subqueries, with a creator alternative and no comparable global structural-set fallback.
2. **Object.** [AnnotationManager](../../opencontractserver/shared/Managers.py#L780) and [RelationshipManager](../../opencontractserver/shared/Managers.py#L1207) repeat anonymous handling, structural protection, source checks and action dispatch. For ordinary supported actions, the annotation author can skip source privacy but still needs parent access. The relationship author can skip both. Other users need the requested action on the source. The database prevents simultaneous analysis and extract sources (`annotations/models.py:354,1380`). The structural exception for superusers applies to non-READ checks. It grants no general READ.
3. **Document context.** Both managers reach up into [AnnotationService._compute_effective_permissions](../../opencontractserver/annotations/services/annotation_service.py#L49). It requires document READ, then evaluates each action on the document and any corpus. Open comments use joint READ for authenticated users. Closed comments require both COMMENT grants. Here ALL means CRUD plus COMMENT. [MetadataService](../../opencontractserver/extracts/services/metadata.py#L39) rebuilds the four-action subset from grants, plus another bulk readable-ID algorithm at line 134. Sharing a primitive must preserve these distinct bundles.
4. **Service response.** [AnnotationService](../../opencontractserver/annotations/services/annotation_service.py#L254) and [RelationshipService](../../opencontractserver/annotations/services/relationship_service.py#L36) rebuild structural-set selection, source privacy, analysis filtering and projected flags. `utils/source_visibility.py:44` expresses privacy as exclusions while the managers build positive filters. Structural rows have specific UPDATE/DELETE projections. Preserve differences in active-version checks, analysis selector defaults, extract filters and structural-only behavior without corpus context. The corpus-wide relationship method at line 275 uses the wider MCP scope. The corpus annotation method at line 656 intersects readable documents.

The fix for duplication is a shared parent action set, source rule and projection helper. Leave filtering by label, analysis selection, sort order, eager loading and pagination with each domain service. Existing tests for annotation SQL require retaining correlated `Exists` and avoiding join fan-out.

### Other rule families

- **Notes and feedback.** `shared/QuerySets.py:786` and `shared/Managers.py:1008` give note authors access, otherwise require parent rights. Guests need a public note and public parents. Feedback inherits annotation READ or can qualify on its own (`shared/QuerySets.py:277`, `shared/Managers.py:422`). Keep the correlated annotation lookup. Group parity needs review.
- **CHAT, THREAD and messages.** [Conversation querysets](../../opencontractserver/conversations/models.py#L136) give authenticated CHAT its own creator/public/grant rule. THREAD can also inherit every supplied parent, requiring both when both are bound. Guests see qualifying THREADs only. Messages inherit conversation access, with additional author, owner and explicit message-grant alternatives. Any message grant currently qualifies, unlike the conversation READ grant. Both manager READ checks already reuse their queryset at lines 603 and 672. Preserve soft-delete selection and moderator-specific views.
- **People and personal data.** `users/models.py:79` is active public profiles plus active self. `users/services/user_service.py:63` adds discovery and corpus contexts. [BadgeService](../../opencontractserver/badges/services/badge_service.py#L100) is a useful pattern. The single-item method reuses the visible list. `notifications/services/notification_service.py:48,72` repeats recipient ownership. `research/models.py:37` is requester-owned. Explicit administrative operations get separate names.
- **Agents and administration.** `agents/models.py:16,277` filters active global or accessible corpus configurations and scopes results through their corpus. Creating a corpus agent requires corpus CRUD, while global creation is administrative (`agents/services/agent_configuration_service.py:183`). [Authority administration](../../opencontractserver/enrichment/services/authority_permissions.py#L29) already has a single named predicate. Use this model for ingestion administration, category management, worker accounts and model administration. Keep Django staff, model permissions and superuser-only operations distinct.

### Transport and execution boundaries

| Boundary | Preserve during migration |
| --- | --- |
| Identity | [GraphQL authentication](../../config/graphql/views.py#L31) prioritizes explicit automation credentials, then a session, then the configured header backend. `config/jwt_utils.py:29` centralizes token resolution for REST, sockets and MCP. Keep transport authentication, token validation, inactive-account handling and error formatting at these boundaries. |
| Automation and uploads | [GraphQL automation](../../config/graphql/automation.py#L151) checks the entire operation, including nested selections, before executing mutations. [Automation credentials](../../opencontractserver/users/services/automation_credentials.py#L334) narrow actions and corpus IDs. REST import has related checks. A worker token is a separate authority tied to one corpus. `worker_uploads/views.py:56` requires the token type and `worker_uploads/tasks.py:240` rechecks validity, target and section capability before processing. |
| WebSockets | `config/websocket/auth_handshake.py:115,264` checks continuing authority. `consumers/thread_updates.py:274` shares conversation lookup between connect and refresh. `consumers/unified_agent_conversation.py:244` repeats checks on bound resources. Keep token expiration, actor identity and stream revocation timing. |
| MCP, discovery and LLM tools | `mcp/server.py:144,1579,2130` separates authenticated entry, corpus validation and actor resolution. `discovery/views.py:890,958` uses different scopes for corpus and global search. `llms/agents/agent_factory.py:32` filters available tools. [Tool execution](../../opencontractserver/llms/tools/pydantic_ai_tools.py#L64) rechecks the current actor and context, then supplied targets at line 199. Preserve confirmation, bound-ID checks and fresh checks on every invocation. Vector retrieval must filter before ranking or pagination. |
| Queue | [Exports](../../opencontractserver/users/services/exports.py#L12) reload the requester, corpus and selected path. `tasks/research_tasks.py:793` rechecks scope and `research/services/research_reports.py:853` checks provenance. Preserve checks on each job, retry, resume and final delivery where present. Distinguish privileged maintenance from user-triggered work. |
| GraphQL and UI | `config/graphql/core/permissions.py:101` chooses precomputed flags, tableless grants or Guardian data plus model publish permission. `isPublished` tests the configured group at line 279. Neither field is a mutation guard. [Frontend conversion](../../frontend/src/utils/transform.tsx#L34) handles legacy strings. [Annotation UI](../../frontend/src/utils/annotationPermissions.ts#L48) deliberately shows edit for either parent, whereas server mutations can require both. Keep read-only snapshots and structural UI gates separate. |

A policy should be written once and evaluated at each point where authority can change. Removing the second check from a queue, socket or tool would undermine the design.

## Decisions that require owner approval

These are code and test findings. Production incidence was not measured. Keep the observed results in the refactor. For each proposed change, first submit the smallest failing or distinguishing fixture, current answer, requested answer, affected callers and existing assertions for review. Hold that change until approved. Other work can proceed.

| Priority and evidence | Decision and distinguishing test |
| --- | --- |
| **1. Publication cascade.** [Corpus.save](../../opencontractserver/corpuses/models.py#L640) excludes documents also in another owner's private corpus. [The worker](../../opencontractserver/utils/sharing.py#L105) saves the corpus and then sets every active document public in a second update. The [model test](../../opencontractserver/tests/test_corpus_public_flip_propagation.py#L113) covers the exclusion. The [mutation test](../../opencontractserver/tests/permissioning/test_corpus_visibility.py#L96) mocks dispatch. | Recommend one eligible-document calculation for both paths, including notifications. Exercise the real task body after commit with a cross-owner shared document and an eligible control. Separately decide whether a later private request or lost PERMISSION should cancel pending work. The job currently carries only a corpus ID and a private request can be a no-op before publication runs. Existing private flips intentionally leave children public. |
| **2. Moderator powers.** [Conversation.can_moderate](../../opencontractserver/conversations/models.py#L930) accepts any nonempty permissions list. Lock and pin call it. [API descriptions](../../config/graphql/moderation_mutations.py#L91) name specific powers and `CorpusModerator.has_permission` exists. Corpus-level moderator listing accepts even an empty assignment (`corpuses/models.py:723`). | Recommend separating access to moderation history from each action. Compare pin-only, lock-only, empty and owner roles across lock, pin, deletion, restore and rollback. Confirm conversation creator, parent owner and admin exceptions before changing checks. |
| **3. Mention discovery.** [Search](../../config/graphql/search_queries.py#L89) disables global permissions but omits `with_superuser=False` at lines 89, 190 and 203. Local Guardian 3.2.0 defaults it to true. Comments say ordinary scope. [Tests](../../opencontractserver/tests/test_mention_permissions.py#L196) explicitly expect all corpora and documents for superusers, including private documents at line 563. | Preserve current results as `mentionable` until the owner chooses an explicit admin exception or scoped search. Compare an ungranted admin and a normal user on a private standalone document. Never replace this rule with generic READ. |
| **4. Revocation and stale derived rights.** Grant replacement catches every removal exception (`utils/permissioning.py:119`). [Grant invalidation](../../opencontractserver/shared/grant_cache.py#L272) does not clear the separate final-result cache at `annotations/services/annotation_service.py:78`. | Test a failed removal and a same-request warm parent decision followed by revocation, group removal or rollback. Recommend atomic failure for unexpected removal errors and deriving rights from validated snapshots if stale decisions reproduce. Do not change exception or caching behavior silently. |
| **5. List versus object scope.** Feedback has a group table (`feedback/models.py:65`), yet its list at `shared/QuerySets.py:330` consults only direct grants. Its scalar fallback includes groups. Orphan exclusion applies in annotation and relationship lists but is absent from the ordinary authenticated parent check. Agent and report list overrides inherit ordinary object checks. | Test group-only feedback without an accessible parent, previously pathed then deleted rows versus never-pathed rows, an accessible global agent without a direct grant, inactive owned agents and a report with a non-owner grant. Decide which discrepancies are deliberate discovery restrictions. Do not automatically widen a list or narrow a check. |
| **6. Parent context and privacy.** A missing supplied corpus gives an authenticated user document-only flags at `annotations/services/annotation_service.py:150`. Anonymous and metadata checks deny. The scalar source recursion receives `include_group_permissions` while parent checks default it back on. The global anonymous annotation list is structural only. A document service with public parents can apply a different filter. | Characterize absent versus nonexistent corpus, explicit group exclusion with parent-only group access, and public non-structural rows across detail, list and document views. Check current paths separately. Recommend denying an invalid supplied context and consistently propagating group selection **only if approved**. |
| **7. Cross-surface content.** The [corpus tests](../../opencontractserver/tests/test_corpus_objs_service.py#L6114) intentionally exercise two scopes. [MCP](../../opencontractserver/mcp/tests/test_mcp.py#L6816) explicitly returns private full text on corpus access alone. `annotations/services/relationship_service.py:319` admits a matching corpus **or** a member document **or** a shared structural set, then applies source privacy. | Keep the tested split. Confirm whether full text, exports, discovery and corpus-wide relationships should retain each scope. Test one document in two corpora with differently scoped rows. Classify this as a product decision, separate from the publication worker defect. |
| **8. Display contracts.** [The sharing resolver](../../config/graphql/core/permissions.py#L239) reads a top-level map that is populated under a model/actor key. [Tests explicitly preserve the resulting KeyError](../../opencontractserver/tests/test_coverage_core_permissions.py#L12). Document relationship flags are creator-based at `documents/services/relationships.py:254`, while the action helper checks both endpoints. Structural projection masks UPDATE/DELETE specifically. | Decide who may see collaborator identities before repairing the map. Compare creator without parent writes and noncreator with parent writes. Preserve legacy `myPermissions`, model publishing and optimistic frontend affordances pending a separate UI contract decision. |

## Proposed shared service

Use one import path, `from opencontractserver.shared.services import authorization`. App services own use cases and persistence. Authorization owns the decisions and scope composition. Keep ordinary Python functions in small modules. No policy language, external server, schema migration or second role store is needed.

| Inside `shared/services/authorization/` | Single responsibility |
| --- | --- |
| `__init__.py`, `access.py` | Export `for_actor`, bind actor, request, group mode and applicable credential restrictions. Dispatch existing model APIs through an explicit model-label map. Unknown model/action combinations fail closed. Use lazy imports to avoid the Django startup cycle. |
| `actions.py`, `grants.py` | Reuse `PermissionTypes`. Own codenames, check aliases, write bundles, direct and group grant lookups, active snapshots and authorized grant updates. Keep storage effects private to authorized operations. |
| `documents.py`, `corpuses.py` | Standard rights, corpus membership, individual browsing, folder and lifecycle actions, both endpoints of a document relationship, corpus administration. |
| `sources.py`, `annotations.py` | Source versus detail, document/corpus action intersection, source privacy, annotations, row relationships, metadata, notes and feedback. |
| `discussions.py`, `people.py`, `administration.py` | CHAT/THREAD, messages, moderation, profiles, mentions, badges, notifications and named administrative powers. Keep agent and research rules in their own small modules as they migrate. |
| `credentials.py`, `presentation.py` | Reuse the existing scope and role predicates. Project legacy field values from the same facts with explicitly documented presentation exceptions. Keep GraphQL AST traversal, serializers and exception types outside the package. |

**Dependency direction.** Transport → app service → authorization → query/grant adapters. Existing managers, instance mixins and utilities become thin compatibility calls into authorization. A policy can filter a supplied queryset or use a base queryset with the correct default-manager filters. It must never re-enter its own manager's permission method. Move `combine` out of GraphQL, remove manager calls to private annotation service methods, and keep transport imports out of the new package. Replace old bodies in the same change that adopts each new rule.

### What a caller and a reviewer should see

Illustrative API for the two corpus scopes and the current GraphQL visibility command, with framework details omitted.

```python
# App service entry points
def browse(user, corpus, request):
    access = authorization.for_actor(user, request=request)
    return access.individually_readable_documents(corpus)

def set_visibility(user, corpus_id, public, request):
    access = authorization.for_actor(user, request=request)
    corpus = access.get_for_visibility_change(corpus_id)
    if corpus is None:
        return ServiceResult.failure(VISIBILITY_DENIED)
    return apply_visibility_change(corpus, public)

# authorization/corpuses.py
def corpus_contents(access, corpus):
    if not access.can(corpus, READ):
        return Document.objects.none()
    return active_documents(corpus)

def individually_readable_documents(access, corpus):
    return access.scope(corpus_contents(access, corpus), action=READ)

def get_for_visibility_change(access, corpus_id):
    corpus = access.get_or_none(Corpus, corpus_id, action=READ)
    if corpus is None or not access.can(corpus, PERMISSION):
        return None
    return corpus
```

The named command contains the readable lookup and the action check in one place. Preserve the existing service entry that accepts a previously resolved instance, including its PERMISSION gate. Do not add a new READ requirement to independent PERMISSION checks. Add separate named operations for history and CAML where callers need them.

**How one rule serves different execution paths**

- **Set-first reads.** Write a named queryset function once. `scope` narrows the supplied rows, preserving existing filters and DB alias. `get_or_none` filters that scope by primary key. A cold object READ can test membership on the same scope if its documented semantics agree. Follow the existing badge and conversation patterns. Lists stay lazy and apply authorization before counts, limits or ranking.
- **Hot reads and grants.** For documents, parent checks and prefetched lists, use a single short Python expression over facts, such as `facts.public | facts.is_creator | facts.granted(READ)`. The SQL adapter supplies Django Q/Exists predicates. The loaded-object adapter supplies booleans from existing snapshots and prefetches. Only adapters know field paths or grant tables. Keep actor normalization outside the expression, use explicit false predicates for missing sources, and preserve query-free public/creator paths through lazy fact evaluation. Do not construct an expression engine. Where a single queryset is fast enough, skip the second adapter.
- **Composed actions.** Represent allowed actions as a typed set. Compute parent rights once, intersect action sets, apply open commenting and creator/structural exceptions in their current order, then check the appropriate required bundle. Use named operations for compound commands. Keep presentation-only differences in a clearly labeled projection. No boolean tuple positional logic outside compatibility wrappers.
- **Writes.** Replace repeated creator initialization with named operations taking actor, target and intended beneficiary. Keep user-driven sharing separate from initialization, grant replacement and administration. Authorize before the side effect, keep grant changes and invalidation atomic, and preserve after-commit dispatch. Do not infer entitlement from having a grant writer available.
- **Lifetime.** Create access for a request or one execution step. Hold no process-wide decision cache. Never serialize access or permission snapshots. Reload authority for delayed work. Retain validated grant caches and current query bounds. Treat any change to final-decision caching as the separate review in item 4.
- **Responses.** Use booleans for `can`, filtered querysets for `scope`, and an opaque missing result for lookups. App adapters retain existing messages, nullability, GraphQL errors, permission strings and `ServiceResult` conventions. UI capability fields may inform display only.

## Migration and deletion budget

The baseline counts nonblank Python lines inside selected function spans, including decorators and signatures, excluding standalone comments and string docstrings. It also counts the two-line login guards outside those functions. The 141 functions occupy 3,601 physical lines and contain 2,011 code lines. The 136 guards add 272 code lines. This sample is intentionally narrower than the entire authorization footprint.

| Migration group | Selected baseline | Code lines | Proposed net reduction |
| --- | --- | ---: | ---: |
| 1. Actions and lookup | Default check, grant setter, both lookup helpers, BaseService boolean and error gates | 230 | 30 |
| 2. Standard scopes | Base, permissioned tree, permission and document queryset visibility | 195 | 55 |
| 3. Sources and metadata | Both source builders, analysis/extract check and list pairs, both metadata permission methods | 354 | 100 |
| 4. Annotations and row relationships | Parent computation, both manager checks, annotation dispatch, both global filters and both source privacy gates | 435 | 90 |
| 5. Discussions, notes and feedback | Four check/list pairs and two moderation predicates | 358 | 40 |
| **Policy subtotal** | **36 functions** | **1,572** | **315 (20%)** |
| 6. Presentation | Three core resolvers and 102 exact field forwards | 439 | 190 |
| 7. GraphQL login | 136 identical guards | 272 | 95 |
| **Total** | **141 functions plus guards** | **2,283** | **600 (26%)** |

These are budgets to test against a prototype. Count **all** replacement code, imports, registration, facades, compatibility shims, adapters and changed callers, including new files outside the sample. Compare whole production-tree deltas against the base commit as well as the selected groups. Count frontend changes separately and include them in the overall net. Report new tests and documentation separately. Exclude unrelated churn and give no credit for relocating code, removing comments, compressing statements or dropping behavior. If the first two slices cannot reduce the combined code after the shared infrastructure is counted, simplify the design before expanding it.

### Delivery order

1. **Characterize first.** Add missing matrix cases and capture current return values, field shapes, exceptions, filtered IDs, ordering, SQL counts and query plans. Freeze a call-site inventory by module and enclosing function. Preserve test imports, patch points and method signatures required by `test_service_layer_phase3.py` through `phase5` and `test_corpus_services_package.py`. Split disputed cases out of the migration.
2. **Pilot ordinary document READ and lookups.** Start by having `DocumentQuerySet` reuse its parent rule, leaving prefetch work in `DocumentManager`. Compare chained, related and direct queries including missing grant tables. Introduce the shared action map, access interface and one lookup implementation with compatibility adapters. Migrate the seven GraphQL mutation modules. Then fold in base and tree variants after verifying the separate fallback and tree behaviors.
3. **Replace repeated SQL.** Use the direct and group grant predicates for analysis, extract, source lists and readable metadata IDs. Keep source and detail distinct. Remove duplicate public/creator disjunctions only after parity for anonymous users, missing parents and direct/group grants. Keep model-specific prefetches.
4. **Migrate inherited access.** Move parent rights below both managers. Migrate annotation and relationship dispatch, source guards and projected flags together. Reuse parent primitives for metadata, notes, feedback and document endpoints. Keep exception ordering and active-path variants. Gate on the SQL and privacy suites.
5. **Migrate named commands and special scopes.** Move corpus/folder operations, creator grants, discussions, moderation, profile, notification, agent, report and administrative rules in small domain changes. Every previous call should name an operation or action. Keep debatable variants explicitly distinct. Retain app services as the public workflow API.
6. **Cut over remaining surfaces.** Replace direct calls in MCP, discovery, vector stores, tool selection/execution, sockets, REST and user-context tasks. Use typed shared Strawberry fields or an inherited field group for exact forwards only. Extract a signature-compatible login guard without changing rate-limit grouping or its order. Compare the generated GraphQL schema and client documents before merging. Preserve custom field implementations.
7. **Enforce and delete.** Extend the existing audit incrementally, beginning with a CI-only inventory of legacy sites that may shrink but never grow. Check imports and aliases of Guardian helpers, direct grant table access and policy calls, plus new inline role/creator decisions in user-facing modules. Manually classify legitimate ownership filters and explicit system jobs. Keep small documented exceptions with tests. Promote clean scopes to enforced checks. Remove obsolete implementations and temporary comparison code. Update the [permission guide](../permissioning/consolidated_permissioning_guide.md) and [query patterns](../architecture/query_permission_patterns.md) to point at the named rules.

Each slice should be independently revertible. Compare old and new answers in tests using the same fixtures and a fresh context, then switch one family and remove the old body. No parallel production decision engines. If results diverge, hold the affected slice, retain the existing behavior and submit the difference for review. Reverting a code change cannot undo a publication or grant change, so parity tests must use isolated data.

## Verification and release gates

**Baseline evidence.** The existing [backend CI job](https://github.com/Open-Source-Legal/OpenContracts/actions/runs/41788219143/job/126436931588) recorded 11,804 passed, 26 skipped and 1,143 passing subtests. The [Redis integration job](https://github.com/Open-Source-Legal/OpenContracts/actions/runs/41788219117/job/126435187026) recorded 15 passed. Both checked out the PR merge `7f3ab05` containing the reviewed head. These historical runs establish context for the plan. Locally, 99 tests in `tests/architecture/test_graphql_service_layer.py` passed in isolation. The live schema registration test was deselected because Strawberry is absent from the local Python environment. The full application and browser suites were not run for this design review.

| Gate | Existing tests to retain and cases to add |
| --- | --- |
| Policy equivalence | Start with `tests/permissioning/test_authorization_invariants.py` and its coverage companion. Its ten model classes are a foundation. Compare scope, scalar READ, lookup, service and node for the same purpose. Include explicit expected answers to catch two implementations agreeing on a wrong result. Test anonymous, null, invalid IDs, inactive requester, owner, unrelated, direct, group-only, group-excluded, revoked, staff and superuser with and without grants. |
| Inheritance and privacy | Run all of `tests/permissioning/`, plus `test_soft_delete_visibility.py`, `test_annotation_visibility_exists.py`, `test_document_relationship_permissions.py`, `test_moderation.py` and `test_mention_permissions.py`. Vary both parents independently, source action, creator exceptions, shared structural sets, public/private, comments, soft deletion/restore, duplicate paths and approval fixtures above. |
| Cache and performance | Preserve `test_permission_optimizer.py` coverage for held instances, rollback, savepoints, connection changes, membership deletion, actor switch, serialization and regrant. `test_permissioned_querysets.py:884` protects prefetched document checks. Require zero extra queries for warm prefetched checks, bounded query counts as page size grows and no new joins or duplicate IDs on annotation browse. Compare cold and warm plans. |
| Transport parity | Retain `test_singular_node_idor.py`, `test_fk_visibility_traversal.py`, `test_coverage_core_permissions.py`, `test_user_privacy.py`, service-layer tests, `test_automation_credentials.py`, `test_worker_uploads.py`, `test_websocket_session_contracts.py`, `tests/websocket/test_agent_permission_escalation.py` and `mcp/tests/test_mcp.py`. Exercise nested aliases, mixed operations, guest access, malformed IDs, identical denied/missing responses and scope loss during a session. |
| Delayed work and UI | Preserve `test_export_tasks_typing_fixes.py:78`, `tests/research/test_research_report_service.py:95` and citation rechecks. Test grant changes between scheduling and execution. Run permission conversion and annotation UI unit tests and collected component tests. `frontend/tests/DocumentPermissionFlow.spec.tsx` does not match the current Vitest, component or E2E patterns. Verify collection before counting its cases. |

Run focused suites on each slice and the existing full CI matrix before acceptance. Representative commands from the repository root follow.

```sh
docker compose -f test.yml run --rm django pytest opencontractserver/tests/permissioning opencontractserver/tests/architecture
docker compose -f test.yml run --rm django pytest --cov --cov-report=xml -n auto --dist loadscope --timeout=600 --timeout-method=signal
(cd frontend && yarn test:unit --run)
(cd frontend && yarn test:ct)
```

**Done means** every migrated question has one named owner, both lookup entry points share an implementation, all unapproved decisions match the baseline, no existing tests are weakened or newly skipped, and the net deletion and query targets are met. Require zero new ad hoc authorization in migrated consumers, zero direct Guardian decisions in transport code and no new ownerless special cases. Measure these separately from total call counts, since repeated enforcement at distinct times remains essential.
