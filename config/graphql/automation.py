"""Fail-closed automation operation policy, checked before ANY resolver runs.

Root fields are explicit capabilities. Selections may read scalar payloads and
the listed DTO/connection edges, never arbitrary ORM relationships. Checking
the selected operation's entire AST prevents mixed mutations from partially
executing before a later denied field is encountered. Aliases, fragments,
directives and coerced variables use graphql-core's execution helpers.
"""

from graphql import (
    ExecutionResult,
    GraphQLError,
    get_named_type,
    get_operation_ast,
)
from graphql.execution.collect_fields import (
    FragmentDetails,
    collect_fields,
    collect_subfields,
)
from graphql.execution.values import (
    get_argument_values,
    get_variable_values,
)
from graphql.language import FragmentDefinitionNode, OperationType
from rest_framework.exceptions import PermissionDenied
from strawberry.extensions import SchemaExtension

from opencontractserver.enrichment.services.authority_permissions import (
    is_authority_admin,
)
from opencontractserver.shared.services.authorization.roles import site_admin
from opencontractserver.users.services.automation_credentials import (
    DENIED,
    Scope,
    log_out_of_scope,
    require_scope,
)

# (scope, corpus argument). None means system-wide/unbound and therefore
# requires explicit all-corpus authorization. Existing service checks still run.
OPERATIONS = {
    "Query": {
        "corpus": (Scope.CORPUS_READ, "id"),
        "corpuses": (Scope.CORPUS_READ, "id"),
        "adminDocumentIngestion": (Scope.INGESTION_READ, None),
        "adminWorkerUploads": (Scope.INGESTION_READ, None),
        "adminCorpusImports": (Scope.INGESTION_READ, None),
        "adminBulkImportSessions": (Scope.INGESTION_READ, None),
        "authorityPacks": (Scope.AUTHORITY_ADMIN, None),
        "authorityPackPreflight": (Scope.AUTHORITY_ADMIN, None),
        "authorityNamespaces": (Scope.AUTHORITY_ADMIN, None),
        "authorityKeyEquivalences": (Scope.AUTHORITY_ADMIN, None),
        "authorityFrontier": (Scope.AUTHORITY_ADMIN, None),
        "pipelineSettings": (Scope.PIPELINE_READ, None),
        "pipelineComponents": (Scope.PIPELINE_READ, None),
        "supportedMimeTypes": (Scope.PIPELINE_READ, None),
        "convertibleExtensions": (Scope.PIPELINE_READ, None),
    },
    "Mutation": {
        "createCorpus": (Scope.CORPUS_CREATE, None),
        "updateCorpus": (Scope.CORPUS_CONFIGURE, "id"),
        "updateCorpusDescription": (Scope.CORPUS_CONFIGURE, "corpusId"),
        "setCorpusVisibility": (Scope.CORPUS_PUBLISH, "corpusId"),
        "reEmbedCorpus": (Scope.INGESTION_REPAIR, "corpusId"),
        # Document retry affects the document globally, so it requires an
        # unrestricted corpus boundary as well as the resolver's document EDIT.
        "retryDocumentProcessing": (Scope.INGESTION_REPAIR, None),
        "installAuthorityPack": (Scope.AUTHORITY_ADMIN, None),
        "createAuthorityNamespace": (Scope.AUTHORITY_ADMIN, None),
        "updateAuthorityNamespace": (Scope.AUTHORITY_ADMIN, None),
        "setAuthorityNamespaceAliases": (Scope.AUTHORITY_ADMIN, None),
        "deleteAuthorityNamespace": (Scope.AUTHORITY_ADMIN, None),
        "createAuthorityKeyEquivalence": (Scope.AUTHORITY_ADMIN, None),
        "updateAuthorityKeyEquivalence": (Scope.AUTHORITY_ADMIN, None),
        "deleteAuthorityKeyEquivalence": (Scope.AUTHORITY_ADMIN, None),
        "requeueAuthorityFrontier": (Scope.AUTHORITY_ADMIN, None),
        "resetAuthorityFrontier": (Scope.AUTHORITY_ADMIN, None),
        "rerouteAuthorityFrontier": (Scope.AUTHORITY_ADMIN, None),
        "approveAuthorityFrontier": (Scope.AUTHORITY_ADMIN, None),
        "deleteAuthorityFrontier": (Scope.AUTHORITY_ADMIN, None),
        "runAuthorityDiscovery": (Scope.AUTHORITY_ADMIN, None),
        "updatePipelineSettings": (Scope.PIPELINE_CONFIGURE, None),
    },
}

# Corpus fields can contain implicit relations even when their return type is
# scalar (e.g. aggregate counts). Limit reads to this metadata contract.
CORPUS_FIELDS = frozenset(
    {
        "id",
        "title",
        "slug",
        "description",
        "created",
        "modified",
        "isPublic",
        "backendLock",
        "preferredEmbedder",
        "preferredLlm",
        "license",
        "licenseLink",
        "corpusAgentInstructions",
        "documentAgentInstructions",
        "myPermissions",
    }
)

# Explicit object-valued edges that stay inside the authorized result. All
# other nested objects/relationships are denied, including Node traversal.
# The root capability authorizes scalar payload fields on these DTOs/global
# admin types. Adding a sensitive scalar there must include an access review;
# unlike CorpusType, they do not have a per-scalar metadata allowlist.
OBJECT_FIELDS = {
    "CorpusTypeConnection": {"edges", "pageInfo"},
    "CorpusTypeEdge": {"node"},
    "UpdateCorpusDescription": {"obj"},
    "AuthorityPack": {"corpora"},
    "InstallAuthorityPackMutation": {"pack"},
    "AuthorityNamespaceNodeConnection": {"edges", "pageInfo"},
    "AuthorityNamespaceNodeEdge": {"node"},
    "AuthorityKeyEquivalenceNodeConnection": {"edges", "pageInfo"},
    "AuthorityKeyEquivalenceNodeEdge": {"node"},
    "AuthorityFrontierNodeConnection": {"edges", "pageInfo"},
    "AuthorityFrontierNodeEdge": {"node"},
    "CreateAuthorityNamespaceMutation": {"obj"},
    "UpdateAuthorityNamespaceMutation": {"obj"},
    "SetAuthorityNamespaceAliasesMutation": {"obj"},
    "CreateAuthorityKeyEquivalenceMutation": {"obj"},
    "UpdateAuthorityKeyEquivalenceMutation": {"obj"},
    "AdminDocumentIngestionPageType": {"items"},
    "AdminWorkerUploadPageType": {"items"},
    "AdminCorpusImportPageType": {"items"},
    "AdminBulkImportSessionPageType": {"items"},
    "PipelineComponentsType": {
        "parsers",
        "embedders",
        "thumbnailers",
        "postProcessors",
        "rerankers",
        "enrichers",
        "llmProviders",
        "fileConverters",
    },
    "PipelineComponentType": {"settingsSchema"},
    "SupportedMimeTypeType": {"stageCoverage"},
    "UpdatePipelineSettingsMutation": {"pipelineSettings"},
    # PipelineSettingsType.modifiedBy is deliberately not an allowed edge.
    # Reset and component/tool secret mutations require a future separate scope.
}


def _check(
    user, schema, operation, parent, fields, fragments, variables, *, root=False
):
    # ``fields`` comes from execution's collector: it handles directives/type
    # conditions and visits each named fragment once, avoiding exponential
    # fragment expansion. Fields under ``@defer`` are collected too.
    for details in fields.values():
        # Validation guarantees merged fields have the same name/arguments.
        node = details[0].node
        name = node.name.value
        if name == "__typename":
            continue
        field = parent.fields.get(name)
        if field is None:
            raise PermissionDenied(DENIED)
        if root:
            policy = OPERATIONS.get(parent.name, {}).get(name)
            if policy is None:
                raise PermissionDenied(DENIED)
            scope, corpus_arg = policy
            args = get_argument_values(
                field, node, variables, details[0].fragment_variable_values
            )
            require_scope(user, scope, args.get(corpus_arg) if corpus_arg else None)
            if scope == Scope.AUTHORITY_ADMIN and not is_authority_admin(user):
                raise PermissionDenied(DENIED)
            # Interactive readers retain their existing resolver permissions.
            # Automation pipeline administration is explicitly superuser-only,
            # including otherwise-public registry metadata.
            if scope in (
                Scope.PIPELINE_READ,
                Scope.PIPELINE_CONFIGURE,
            ) and not site_admin(user):
                raise PermissionDenied(DENIED)
            if name == "installAuthorityPack":
                require_scope(user, Scope.CORPUS_CREATE)
                require_scope(user, Scope.CORPUS_CONFIGURE)
                if args.get("publish"):
                    require_scope(user, Scope.CORPUS_PUBLISH)
        elif parent.name == "CorpusType" and name not in CORPUS_FIELDS:
            raise PermissionDenied(DENIED)
        if any(selected.node.selection_set for selected in details):
            if not root and name not in OBJECT_FIELDS.get(parent.name, set()):
                raise PermissionDenied(DENIED)
            child_type = get_named_type(field.type)
            _check(
                user,
                schema,
                operation,
                child_type,
                collect_subfields(
                    schema, fragments, variables, operation, child_type, details
                ).grouped_field_set,
                fragments,
                variables,
            )


def _check_operation(user, schema, document, operation, variables):
    """Check the whole selected operation; raise PermissionDenied on denial."""
    fragments = {
        node.name.value: FragmentDetails(node)
        for node in document.definitions
        if isinstance(node, FragmentDefinitionNode)
    }
    # Fragment variables are experimental syntax; their values are not
    # coerced here, so deny rather than check arguments against the wrong
    # variables.
    if any(details.definition.variable_definitions for details in fragments.values()):
        raise PermissionDenied(DENIED)
    parent = schema.get_root_type(operation.operation)
    if parent is None:
        raise PermissionDenied(DENIED)
    _check(
        user,
        schema,
        operation,
        parent,
        collect_fields(
            schema, fragments, variables, parent, operation
        ).grouped_field_set,
        fragments,
        variables,
        root=True,
    )


class AutomationScopeExtension(SchemaExtension):
    def on_execute(self):
        context = self.execution_context
        user = getattr(context.context, "user", None)
        if getattr(user, "automation_credential", None) is not None:
            document = context.graphql_document
            # Strawberry only enters execution after parsing and validation.
            assert document is not None
            schema = context.schema._schema
            operation = get_operation_ast(document, context.operation_name)
            if operation is None:
                context.result = ExecutionResult(
                    data=None, errors=[GraphQLError(DENIED)]
                )
            else:
                variables = get_variable_values(
                    schema,
                    operation.variable_definitions or (),
                    context.variables or {},
                )
                if isinstance(variables, list):
                    context.result = ExecutionResult(data=None, errors=variables)
                else:
                    try:
                        _check_operation(user, schema, document, operation, variables)
                    except PermissionDenied:
                        if operation.operation == OperationType.MUTATION:
                            log_out_of_scope(user)
                        context.result = ExecutionResult(
                            data=None, errors=[GraphQLError(DENIED)]
                        )
        yield
