# Architecture Invariants

OpenContracts enforces a small number of cross-cutting rules at the
codebase level — they're the "this MUST stay true" claims that hold the
permissioning, service-layer, and security model together. Each
invariant is enforced by a pytest test (CI) and, where the scan is cheap
enough to run at `manage.py` startup, **also** by a Django system check
pointing at the same scanner, so a violation cannot slip through one and
reach `main`.

This page is the index. Per-invariant detail (recipes, rationale, full
service catalogue) lives in the doc each invariant links to.

## Currently enforced

### Service-layer access in `config/graphql/` (`opencontracts.E001`)

**Rule.** GraphQL resolvers / mutations / types in `config/graphql/`
must reach models through `opencontractserver/<app>/services/` —
never inline `visible_to_user` or `user_can`.

**Scope.** The system check and its pytest twin scan `config/graphql/`, including
subpackages. `opencontractserver/tests/architecture/test_authorization_consumers.py`
applies the same rule to the sockets and to everything in `opencontractserver/`, services
included. Left out are `shared/`, where the answer comes from, the models, the admin site
and management commands. Those of them that name a permission primitive are listed in
`HOLDS_PRIMITIVES`, so a new one is noticed. A service writes `cls.filter_visible(Model, user)`,
not `Model.objects.visible_to_user(user)`.

**Why.** Phase 6 of the Service Layer Centralization initiative (issue
#1720). The forbidden identifiers are Tier-0 authorization primitives;
the public entry point for any user-context caller is the service
layer. Inline use bypasses the request-scoped permission cache, scatters
permission logic across hundreds of resolvers, and silently re-implements
IDOR-prevention semantics that the service layer already encodes.

**Where it fires.**
- **Django system check** —
  `opencontractserver/shared/checks.py::check_graphql_service_layer`,
  registered from `opencontractserver/users/apps.py::UsersConfig.ready`.
  Emits `Error` with id `opencontracts.E001`. Blocks every
  `manage.py` command (`runserver`, `migrate`, `shell`, `test`,
  `check --deploy`) with a non-zero exit code.
- **Pytest invariant** —
  `opencontractserver/tests/architecture/test_graphql_service_layer.py`.
  Fires in CI on every push.

**Source of truth.**
`opencontractserver/shared/architecture_audit.py` holds the AST scanner,
the `ALLOWED_FILES` allowlist, and `format_violation` which builds the
failure messages. Both enforcement surfaces call into this module so
the rule has one definition.

**How to fix a violation.** The error message itself prints a
copy-pasteable recipe for each forbidden identifier; you don't need
to leave the failure output for the 95% case. The same recipes (with
extra context and the full per-app service catalogue) live in
[`docs/architecture/query_permission_patterns.md`](../architecture/query_permission_patterns.md),
section "Migration Recipes".

**How to extend the allowlist.** The allowlist
(`opencontractserver.shared.architecture_audit.ALLOWED_FILES`) is a
last-resort escape hatch, not Phase-6-leftover debt. Each entry MUST
have a comment explaining why the file can't migrate. As of this
writing the allowlist is empty: every `config/graphql/` module is
scanned, and `filters.py` no longer needs an entry because its only
remaining references to forbidden identifiers are inside comments
(which the AST scanner already ignores). If you think you need a new
entry, write the justification in the comment and expect reviewer
pushback asking whether a per-app service method would suffice instead.

### No raw kwargs / settings mappings in log calls (tests only)

**Rule.** A log call may not render a kwargs or settings mapping — a
name, attribute or call ending in `kwargs`/`settings` — as the message, a
`%`-style argument or a keyword argument, nor through an f-string,
`str.format`, the `%` operator, `+` concatenation, a dict/tuple literal or a
transparent wrapper (`str`, `repr`, `dict(**…)`, `vars`, `asdict`,
`pformat`, `json.dumps`) — except via
`opencontractserver/utils/logging.py::redact_sensitive_kwargs`, which
accepts dicts and `Settings` dataclasses. Component kwargs are merged from
`PipelineSettings` and carry decrypted secrets; the same mappings flow into
tasks, LLM tooling and MCP code.

**Scope.** Every module under `opencontractserver/` and `config/`, tests
included. A lossless, case-insensitive text pre-filter keeps the parse to
~200 files.

**Where it fires.** `opencontractserver/tests/architecture/test_log_redaction.py`
(`SimpleTestCase`, so pytest and `manage.py test` both collect it). There is
no Django system check: the scan takes about a second, too much for every
`manage.py` start.

**Source of truth.** `opencontractserver/shared/log_redaction_audit.py` —
scanner, pre-filter, `audit_log_calls`, `format_violation`, and a docstring
listing what is caught and the deliberate limits (name-based detection;
transformed expressions such as `.get(...)`, `len(...)`, `sorted(...)`
ignored; key-name redaction). Pure Python, so a pre-commit hook or
management command can call it.

**How to fix a violation.** Wrap the mapping —
`redact_sensitive_kwargs(all_kwargs)` or `redact_sensitive_kwargs(self.settings)`
— or log the scalar you need (`all_kwargs.get("height")`) or the key list.
A helper that returns an already-safe view is accepted with a trailing
`# log-redaction: safe — <why>` on the log call; treat the marker like an
allowlist entry (greppable, needs a reason, never on a raw mapping).

**Related guarantee.** `SECRET` settings are dropped from every component and
tool `Settings` repr at class-definition time
(`opencontractserver/pipeline/base/settings_schema.py::hide_secret_settings_from_repr`,
called from `PipelineComponentBase.__init_subclass__` and
`BaseTool.__init_subclass__`), so `f"{self.settings}"` cannot write a key even
where the scanner is blind. `AgentConfig.api_key` is `repr=False` for the same
reason.

### A split-out package is imported only at its seam (tests only)

**Rule.** Each package split out of OpenContracts has a *seam*: the modules
that may import it. Everything else uses those modules, so an upgrade is
checked in one place and the rest of the code depends on OpenContracts' own
types, errors and settings.

| Package | Import | Seam |
|---|---|---|
| Doc Chipper | `doc_chipper` | every module under `opencontractserver/pipeline/`, plus `scripts/remote_ingest/parsers.py` |
| Tabula Razer | `oc_extract` | nine listed modules: the extraction task and its two helpers, and one re-exporting module for each helper the server shares with the engine |
| Contract Data Model | `contract_data_model` | `opencontractserver/types/dicts.py` and `opencontractserver/types/enums.py`, which re-export it |

**Scope.** Every module under `opencontractserver/`, `config/` and `scripts/`
except `opencontractserver/tests/`. Function-local imports count.

**Where it fires.**
`opencontractserver/tests/architecture/test_package_boundaries.py`
(`SimpleTestCase`). No Django system check: the scan reads the whole tree.

**Source of truth.** `opencontractserver/shared/package_boundary_audit.py` —
`PackageBoundary`, the `DOC_CHIPPER`, `OC_EXTRACT` and `CONTRACT_DATA_MODEL`
boundaries with a reason for each listed module, `audit_imports`,
`format_violation`.

**How to fix a violation.** Import from the seam: the pipeline adapter for Doc
Chipper, the re-exporting server module for a Tabula Razer helper
(`docs/extract_and_retrieval/standalone_extraction.md` lists them),
`opencontractserver.types.dicts` or `opencontractserver.types.enums` for a
Contract Data Model type. If a module really must name the package, add it to
that boundary's `seam_files` with the reason. The test also fails on a listed
module that no longer imports the package, and, for Tabula Razer and Contract
Data Model, on any importer that is not listed.

### Every access rule is a policy (tests only)

**Rule.** `visible_to_user` and `user_can` hold no rules. They ask
`opencontractserver/shared/services/authorization/policies.py`, which has one entry for
each model that answers for access. A model without an entry is refused. Only the shared
base classes may define the two methods.

**Why.** A list and a check that are written separately drift apart: a folder was
listed for its creator after they lost the corpus, and an agent was offered to people
the check then refused.

**Where it fires.** `opencontractserver/tests/architecture/test_policy_ownership.py`.
`opencontractserver/tests/permissioning/test_policies.py` compares list and check for
every policy and every kind of user, and fails for a policy without a test row.

**How to fix a violation.** Add an entry to `POLICIES` and a row to `build_rows`.

### Vector stores hold no permission rules (tests only)

**Rule.** Modules under `opencontractserver/llms/vector_stores/` rank rows.
They do not decide who may see them. A store starts from
`BaseService.filter_retrievable` (through `BaseVectorStore._retrievable`), or
from `BaseService.filter_visible` for conversations and messages, and only
narrows it.

**What the scan rejects.** A direct manager on a scoped model
(`Annotation.objects`, `Relationship.objects`, `Document.objects`,
`Corpus.objects`, `Note.objects`, `Conversation.objects`,
`ChatMessage.objects`), and any filter on `is_public`, `creator` or
`creator_id`.

**Why.** The package once held four hand-written copies of the rule (scoped
search, global search, relationship search, block context). They drifted: one
returned results of private analyses to visitors, and another never found the
blocks built from parser output. The message store kept a fifth, narrower
copy of the discussion rule.

**Where it fires.**
`opencontractserver/tests/architecture/test_retrieval_scope.py`.

**Source of truth.**
`opencontractserver/shared/architecture_audit.py::inline_retrieval_rules`.
The rules are `retrieval.py` and `discussions.py` in
`opencontractserver/shared/services/authorization/`.

**How to fix a violation.** Change the rule there if the rule is wrong. Otherwise filter the queryset the store already has.

### Nobody fetches a row by its creator, id or slug alone (tests only)

`Model.objects.get(pk=pk, creator=user)` skips UPDATE grants and ethical walls.
`Model.objects.get(pk=pk)` leaves the check to whoever edits the function next.

**Scope.** Everything in `config/graphql/`, `config/websocket/`, MCP and REST views. In
tasks, agent tools and `utils/`, the functions that take a user (`user`, `user_id`,
`creator_id`, …), because ids that jobs hand to each other are nobody's request.
Everything else on the server follows the rule for tasks: services, the pipeline, models
and commands.

Use `BaseService.get_or_none`, `roles.py::owned_rows` for what stays with the
author, or a named policy. `CHECKED_AFTER_LOOKUP` and `CHECKED_FOR_THE_USER`
(`opencontractserver/tests/architecture/test_authorization_consumers.py`) name the
functions whose lookups are checked elsewhere, and say where. Those lists only shrink.
Checking a row is the work of a service, so `CHECKED_BY_THE_SERVICE` may grow: put a new
lookup under the heading that says why it is safe.

The scan is `architecture_audit.py::lookups_without_policy`. These pass, so look at them
in review:

- an id next to another filter, as in `get(pk=pk, corpus=corpus)`,
- a variable, as in `rows = Model.objects.all(); rows.get(pk=pk)`,
- a queryset handed to a function, which may be the one that checks it,
- `filter(creator__in=users)`,
- an agent tool that forgets to take a user. `_check_target_permissions` asks for its
  ids by parameter name, and
  `opencontractserver/tests/permissioning/test_tool_target_ids.py` lists the parameters
  it does not know.

### A write says what it leaves out (tests only)

Some code works just as well when a question about access was forgotten.
`opencontractserver/tests/architecture/test_access_writes.py` lists each place where it is
left out on purpose, with the reason. It covers all of `config/` and `opencontractserver/`.

| Found | Do this instead |
|---|---|
| `require_update` or `whoever_wrote_it` with a value that may waive the check in `corpuses.py::can_replace_document` | Leave the argument out |
| `is_public` set by hand: an assignment, `create`, `update`, `get_or_create`, `bulk_update`, a constructor | `access_events.py::set_public`. Where that does not fit: `record_publication` after the write and in its transaction. The write then goes into `SETS_THE_FLAG` with who may do it |
| A `Datacell` query that does not mention `extract` | Filter on the extract, or on `extract__isnull=True` for metadata |

The scanners are in `opencontractserver/shared/access_write_audit.py`. They read one
expression at a time, so look at these in review: a dictionary put together beforehand, an
attribute whose name is a variable, and a filter added in a later statement.

### A delete or a copy asks about the other rows too (tests only)

The check of a row says nothing about the rows that the database deletes along with it, or
about those that a copy repeats to somebody else.
`opencontractserver/tests/architecture/test_rows_that_go_along.py` fails for

| Found | Do this |
|---|---|
| `delete()` in a function that does not call `BaseService.require_deletable` | Call it. If nothing goes along with the row, list its model in `ALONE`, which is checked. If something else asks, say what in `ASKED_ELSEWHERE` |
| A new foreign key with `CASCADE` between models with access rules | Say in `GOES_ALONG` why whoever deletes the one may delete the other. If they may not, use `SET_NULL` or ask about it |
| A row that is made out of another one | Start from `BaseService.filter_visible`, or say in `COPIES` who asks for READ on the original |

It finds copies by the fields they share with one variable. One that goes through a file or a
dictionary, such as an export, is for review.

### One function says who administers the installation (tests only)

Code that decides about access asks
`opencontractserver/shared/services/authorization/roles.py::site_admin`. It does not read
`is_superuser`, on a user or in a query, so that the role can later be held in another way.
`READS_THE_FLAG` in `opencontractserver/tests/architecture/test_authorization_consumers.py`
lists the modules that hand out the role or pick an account for seeds.

### A mutation only translates (tests only)

A GraphQL mutation reads its arguments, calls a method of a service and words the answer.
The method looks the rows up, asks whether the user may do it and does it, so MCP, agents and
tasks get the same answer. Most return a `ServiceResult`. `drf_mutation` and `drf_deletion` go
through `opencontractserver/shared/services/records.py::RecordService`, which raises. The
settings of the pipeline are validated and saved in `pipeline_settings_mutations.py`, on the
row that `PipelineSettingsService.for_change` hands to administrators.

`opencontractserver/tests/architecture/test_mutations_only_translate.py` fails for a
mutation that asks by itself. The scan is `architecture_audit.py::access_decisions`. It goes
by what such questions are called, and `ANSWERED_ELSEWHERE` in the test lists what only looks
like one.

### Also enforced (tests only)

Each of these files in `opencontractserver/tests/architecture/` explains its rule:

- `test_authorization_imports.py`: the modules in `shared/services/authorization/` import
  at the top of the file, and each of them can be the first that is imported. No model
  imports them, so there is no cycle to hide.
- `test_celery_task_registration.py`: every Celery task registers on a fresh worker.
- `test_doc_graphql_examples.py`: every GraphQL example in the docs of the collaboration
  system is valid. This one and `test_permission_docs.py` also run when a pull request only
  changes docs (`.github/workflows/docs.yml`).
- `test_first_party_pins.py`: first-party packages are pinned to one release.
- `test_frontend_graphql_documents.py`: every GraphQL query of the frontend is valid.
- `test_graphql_dependencies.py`: the old GraphQL libraries do not come back.
- `test_live_paths.py`: which documents are in a corpus now is defined once, in
  `opencontractserver/shared/QuerySets.py::is_live`.
- `test_permission_docs.py`: links and code pointers lead somewhere in the docs listed there
  (permissioning, collaboration system, LLM framework).
- `test_request_memos.py`: what access checks remember for a request is kept in
  `opencontractserver/shared/request_memo.py`, which finds the request by itself, so no
  service takes one. Every GraphQL mutation forgets it.

### No table has the same index twice (tests only)

Django already indexes foreign keys, `db_index` fields and unique constraints,
so listing the same columns in `Meta.indexes` only slows down writes.
`opencontractserver/tests/architecture/test_duplicate_indexes.py` reads the
migrated schema and names both copies. Fix a failure by removing the
`Meta.indexes` entry. An index with another order, condition or further columns
is not a copy.

## Adding a new architecture invariant

The Phase-6 invariant is the pattern. To add another:

1. **Write the scanner** in `opencontractserver/shared/`
   (`architecture_audit.py`, `access_write_audit.py`, `log_redaction_audit.py`,
   `package_boundary_audit.py` and `first_party_pins_audit.py` today). Pure Python — no Django imports — so it can run from
   `AppConfig.ready()`, a pre-commit hook or a management command, and the
   test module only *runs* it.
2. **Add a `format_violation`-style helper** so the failure message
   carries the copy-paste fix. Devs hitting your check for the first
   time shouldn't need to chase a doc link to know what to type.
3. **Pick the enforcement surfaces by scan cost.** A scan that is
   negligible at startup (the `config/graphql/` scan is fast enough)
   also gets a Django system check: register it in
   `opencontractserver/shared/checks.py` with `@register("architecture")`
   and a fresh `opencontracts.EXXX` id, wire it into
   `opencontractserver/users/apps.py::UsersConfig.ready`, and pin the
   registered state in the test. A tree-wide scan (the log-redaction scan
   parses ~200 files, about a second) stays test-only — say so in its
   docstring and on this page.
4. **Add the test** under `opencontractserver/tests/architecture/`,
   reusing the same scanner. Prefer `SimpleTestCase` so `manage.py test`
   collects it as well as pytest.
5. **Document the rule here.** Section name = invariant name. Link the
   detail doc with recipes and rationale.

Running a cheap check in TWO places (pytest + Django startup) gets devs the
failure on their **first** `manage.py` invocation, not when CI runs hours
later. A check too slow for startup still has one source of truth in
`shared/` that a hook can call.
