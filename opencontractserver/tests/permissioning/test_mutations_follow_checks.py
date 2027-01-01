"""A mutation does what ``user_can`` says, through the real GraphQL schema.

A service can have a rule of its own: the author, a moderator, the owner of the workspace.
So each mutation is run here as somebody who may make the change, and again without one of
the rights to it.

- ``CHANGES``: changes or deletes one row. It goes through while the check for that row
  says yes, and not while it says no.
- ``CALLS``: takes the listed rights on the rows that it names or belongs to, and no others.
- ``RESERVED``: is for administrators, or for the person that the row belongs to.
- ``TESTED_IN``: needs more around it. The module that has that is named.

Every mutation of the schema is in one of them.
"""

import base64
import re
from pathlib import Path
from string import Formatter
from typing import Any, NamedTuple

from django.db import connection, transaction
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from config.graphql.schema import schema
from opencontractserver.analyzer.models import Analysis
from opencontractserver.annotations.models import (
    AnnotationLabel,
    AuthorityFrontier,
    AuthorityKeyEquivalence,
    AuthorityNamespace,
    LabelSet,
)
from opencontractserver.conversations.models import Conversation, ConversationVote
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
    CorpusCategory,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.enrichment.constants import DISCOVERY_STATE_PENDING_APPROVAL
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.research.models import ResearchReport
from opencontractserver.shared.services.authorization.actions import VERBS
from opencontractserver.shared.services.authorization.policies import can
from opencontractserver.tests.helpers import answer_as
from opencontractserver.tests.permissioning.test_policies import PolicyCase
from opencontractserver.tests.permissioning.test_row_walls import permission, stored
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount


class Change(NamedTuple):
    # The row that changes, by the label of its model in ``build_rows``, or "standalone"
    # for a document that is in no corpus.
    label: str
    action: P
    # ``{id}`` is the global ID of the row, or of ``names``.
    call: str
    names: str = ""


CHANGES = (
    Change(
        "agents.agentconfiguration",
        P.UPDATE,
        'updateAgentConfiguration(agentId: "{id}", name: "New")',
    ),
    Change(
        "agents.agentconfiguration",
        P.DELETE,
        'deleteAgentConfiguration(agentId: "{id}")',
    ),
    Change("analyzer.analysis", P.DELETE, 'deleteAnalysis(id: "{id}")'),
    Change(
        "annotations.annotation", P.DELETE, 'removeAnnotation(annotationId: "{id}")'
    ),
    Change(
        "annotations.annotation",
        P.UPDATE,
        'updateAnnotation(id: "{id}", rawText: "New")',
    ),
    Change(
        "annotations.annotationlabel",
        P.UPDATE,
        'updateAnnotationLabel(id: "{id}", text: "New")',
    ),
    Change(
        "annotations.annotationlabel", P.DELETE, 'deleteAnnotationLabel(id: "{id}")'
    ),
    Change(
        "annotations.labelset", P.UPDATE, 'updateLabelset(id: "{id}", title: "New")'
    ),
    Change("annotations.labelset", P.DELETE, 'deleteLabelset(id: "{id}")'),
    Change("annotations.note", P.UPDATE, 'updateNote(noteId: "{id}", newContent: "x")'),
    Change("annotations.note", P.DELETE, 'deleteNote(id: "{id}")'),
    Change(
        "annotations.relationship",
        P.DELETE,
        'removeRelationship(relationshipId: "{id}")',
    ),
    Change(
        "annotations.relationship",
        P.DELETE,
        'removeRelationships(relationshipIds: ["{id}"])',
    ),
    Change(
        "annotations.annotation",
        P.DELETE,
        'removeDocTypeAnnotation(annotationId: "{id}")',
    ),
    Change("badges.badge", P.UPDATE, 'updateBadge(badgeId: "{id}", name: "New")'),
    Change("badges.badge", P.DELETE, 'deleteBadge(badgeId: "{id}")'),
    Change(
        "conversations.chatmessage",
        P.UPDATE,
        'updateMessage(messageId: "{id}", content: "New")',
    ),
    Change("conversations.chatmessage", P.DELETE, 'deleteMessage(messageId: "{id}")'),
    Change(
        "conversations.conversation",
        P.DELETE,
        'deleteConversation(conversationId: "{id}")',
    ),
    Change(
        "conversations.conversation", P.DELETE, 'deleteThread(conversationId: "{id}")'
    ),
    Change(
        "conversations.conversation", P.UPDATE, 'lockThread(conversationId: "{id}")'
    ),
    Change("conversations.conversation", P.UPDATE, 'pinThread(conversationId: "{id}")'),
    Change("corpuses.corpus", P.UPDATE, 'updateCorpus(id: "{id}", title: "New")'),
    Change("corpuses.corpus", P.DELETE, 'deleteCorpus(id: "{id}")'),
    Change(
        "corpuses.corpusaction", P.UPDATE, 'updateCorpusAction(id: "{id}", name: "New")'
    ),
    Change("corpuses.corpusaction", P.DELETE, 'deleteCorpusAction(id: "{id}")'),
    Change(
        "corpuses.corpusfolder",
        P.UPDATE,
        'updateCorpusFolder(folderId: "{id}", name: "New")',
    ),
    Change("corpuses.corpusfolder", P.DELETE, 'deleteCorpusFolder(folderId: "{id}")'),
    Change(
        "corpuses.corpusgroup",
        P.UPDATE,
        'updateCorpusGroup(corpusGroupId: "{id}", title: "New")',
    ),
    Change(
        "corpuses.corpusgroup", P.DELETE, 'deleteCorpusGroup(corpusGroupId: "{id}")'
    ),
    Change("documents.document", P.UPDATE, 'updateDocument(id: "{id}", title: "New")'),
    Change("standalone", P.DELETE, 'deleteDocument(id: "{id}")'),
    Change(
        "standalone",
        P.DELETE,
        'deleteMultipleDocuments(documentIdsToDelete: ["{id}"])',
    ),
    Change(
        "documents.ingestionsource",
        P.UPDATE,
        'updateIngestionSource(id: "{id}", name: "New")',
    ),
    Change("documents.ingestionsource", P.DELETE, 'deleteIngestionSource(id: "{id}")'),
    Change("extracts.column", P.UPDATE, 'updateColumn(id: "{id}", name: "New")'),
    Change("extracts.column", P.DELETE, 'deleteColumn(id: "{id}")'),
    Change(
        "metadata field",
        P.UPDATE,
        'updateMetadataColumn(columnId: "{id}", name: "New")',
    ),
    Change("metadata field", P.DELETE, 'deleteMetadataColumn(columnId: "{id}")'),
    Change("extracts.datacell", P.UPDATE, 'approveDatacell(datacellId: "{id}")'),
    Change("extracts.datacell", P.UPDATE, 'rejectDatacell(datacellId: "{id}")'),
    Change(
        "extracts.datacell",
        P.UPDATE,
        'editDatacell(datacellId: "{id}", editedData: "New")',
    ),
    Change("extracts.extract", P.UPDATE, 'updateExtract(id: "{id}", title: "New")'),
    Change("extracts.extract", P.DELETE, 'deleteExtract(id: "{id}")'),
    Change("extracts.fieldset", P.UPDATE, 'updateFieldset(id: "{id}", name: "New")'),
    Change(
        "feedback.userfeedback",
        P.UPDATE,
        'approveAnnotation(annotationId: "{id}", comment: "New")',
        names="annotations.annotation",
    ),
    Change(
        "feedback.userfeedback",
        P.UPDATE,
        'rejectAnnotation(annotationId: "{id}", comment: "New")',
        names="annotations.annotation",
    ),
    Change("users.userexport", P.DELETE, 'deleteExport(id: "{id}")'),
)

_CRUD = (P.CREATE, P.UPDATE, P.DELETE)


# The rights on each row, by its name in ``NamedRows.rows_by_name``.
Rights = dict[str, tuple[P, ...]]


class Call(NamedTuple):
    # ``{name}`` is the global ID of a row of ``NamedRows.rows_by_name``, and
    # ``{name_pk}`` its primary key.
    call: str
    # The rights that it takes besides READ on each row that it names. Also on rows that it
    # does not name, if those decide. No other right matters, and the test says so.
    takes: Rights = {}
    # Rows that it leaves out if they are hidden.
    left_out: tuple[str, ...] = ()
    fields: str = "ok"


_PLACE = 'documentId: "{document}", corpusId: "{corpus}"'
_MARK = f"{_PLACE}, annotationType: TOKEN_LABEL, json: {{{{}}}}, page: 1"
_TEXT = base64.b64encode(b"Rent").decode()
_FILE = (
    f'base64FileString: "{_TEXT}", filename: "a.txt", title: "A", description: "", '
    "makePublic: false"
)
_ZIP = base64.b64encode(b"PK\x05\x06" + b"\0" * 18).decode()  # An empty one.
_MAY_WRITE: Rights = {"corpus": (P.CREATE,)}
_MAY_CHANGE: Rights = {"corpus": (P.UPDATE,)}
_MAY_DELETE: Rights = {"corpus": (P.DELETE,)}
_RUNS_IT: Rights = {"corpus": _CRUD}

CALLS = (
    # Annotations, notes and links
    Call(
        f'addAnnotation({_MARK}, rawText: "x", annotationLabelId: "{{token_label}}")',
        _MAY_WRITE,
    ),
    Call(
        f'addUrlAnnotation({_MARK}, rawText: "x", linkUrl: "https://example.com")',
        _MAY_WRITE,
    ),
    Call(f'addCountryAnnotation({_MARK}, rawText: "France")', _MAY_WRITE),
    Call(f'addStateAnnotation({_MARK}, rawText: "Texas")', _MAY_WRITE),
    Call(f'addCityAnnotation({_MARK}, rawText: "Paris")', _MAY_WRITE),
    Call(
        f'addDocTypeAnnotation({_PLACE}, annotationLabelId: "{{doc_type_label}}")',
        _MAY_WRITE,
    ),
    Call(
        f'addRelationship({_PLACE}, relationshipLabelId: "{{relationship_label}}", '
        'sourceIds: ["{annotation}"], targetIds: ["{annotation}"])',
        _MAY_WRITE,
    ),
    Call(
        'updateRelationship(relationshipId: "{relationship}", '
        'addSourceIds: ["{annotation}"])',
        {
            "relationship": (P.UPDATE,),
            "corpus": (P.READ, P.UPDATE),
            "document": (P.READ, P.UPDATE),
        },
    ),
    Call(
        'updateRelationships(relationships: [{{id: "{relationship}", '
        'sourceIds: ["{annotation}"], targetIds: ["{annotation}"], '
        f'relationshipLabelId: "{{relationship_label}}", {_PLACE}}}}}])',
        {
            "relationship": (P.UPDATE,),
            "corpus": (P.UPDATE,),
            "document": (P.UPDATE,),
        },
    ),
    Call(
        f'createNote({_PLACE}, parentId: "{{note}}", title: "N", content: "x")',
        _MAY_WRITE,
    ),
    Call(
        'createDocumentRelationship(corpusId: "{corpus}", '
        'relationshipType: "RELATIONSHIP", annotationLabelId: "{relationship_label}", '
        'sourceDocumentId: "{document}", targetDocumentId: "{other_document}")',
        {
            "corpus": (P.CREATE,),
            "document": (P.CREATE,),
            "other_document": (P.CREATE,),
        },
    ),
    Call(
        'updateDocumentRelationship(documentRelationshipId: "{link}", '
        'relationshipType: "RELATIONSHIP", annotationLabelId: "{relationship_label}")',
        {
            "corpus": (P.READ, P.UPDATE),
            "document": (P.READ, P.UPDATE),
            "other_document": (P.READ, P.UPDATE),
        },
    ),
    Call(
        'deleteDocumentRelationship(documentRelationshipId: "{link}")',
        {
            "corpus": (P.READ, P.DELETE),
            "document": (P.READ, P.DELETE),
            "other_document": (P.READ, P.DELETE),
        },
    ),
    Call(
        'deleteDocumentRelationships(documentRelationshipIds: ["{link}"])',
        {
            "corpus": (P.READ, P.DELETE),
            "document": (P.READ, P.DELETE),
            "other_document": (P.READ, P.DELETE),
        },
    ),
    # Labels
    Call(
        'createAnnotationLabelForLabelset(labelsetId: "{label_set}", text: "New", '
        'labelType: "TOKEN_LABEL")',
        {"label_set": (P.UPDATE,)},
    ),
    Call(
        'removeAnnotationLabelsFromLabelset(labelsetId: "{label_set}", '
        'labelIds: ["{token_label}"])',
        {"label_set": (P.UPDATE,)},
        left_out=("token_label",),
    ),
    Call(
        "deleteMultipleAnnotationLabels("
        'annotationLabelIdsToDelete: ["{relationship_label}"])',
        {"relationship_label": (P.UPDATE, P.DELETE)},
    ),
    Call('smartLabelList(corpusId: "{corpus}")'),
    Call(
        'smartLabelSearchOrCreate(corpusId: "{corpus}", searchTerm: "New", '
        'labelType: "TOKEN_LABEL", createIfNotFound: true)',
        _MAY_CHANGE,
    ),
    # Discussions
    Call(
        'createThread(corpusId: "{corpus}", documentId: "{document}", title: "T", '
        'initialMessage: "x")'
    ),
    Call('createThreadMessage(conversationId: "{thread}", content: "x")'),
    Call('replyToMessage(parentMessageId: "{message}", content: "x")'),
    Call('unlockThread(conversationId: "{thread}")', {"thread": (P.UPDATE,)}),
    Call('unpinThread(conversationId: "{thread}")', {"thread": (P.UPDATE,)}),
    Call(
        'restoreThread(conversationId: "{deleted_thread}")',
        {"deleted_thread": (P.UPDATE,)},
    ),
    Call('voteConversation(conversationId: "{their_thread}", voteType: "upvote")'),
    Call('voteMessage(messageId: "{their_message}", voteType: "upvote")'),
    Call('voteCorpus(corpusId: "{their_corpus}", voteType: "upvote")'),
    Call('removeConversationVote(conversationId: "{thread}")'),
    Call('removeVote(messageId: "{message}")'),
    Call('removeCorpusVote(corpusId: "{corpus}")'),
    Call('saveMessageToWorkspace(messageId: "{message}")'),
    # A corpus, its folders and its documents
    Call('createCorpus(title: "C", labelSet: "{label_set}")'),
    Call('forkCorpus(corpusId: "{corpus}")'),
    Call('exportCorpus(corpusId: "{corpus}", exportFormat: OPEN_CONTRACTS)'),
    Call(
        'createCorpusGroup(title: "G", corpusIds: ["{corpus}"], '
        'defaultAgentId: "{agent}")'
    ),
    Call(
        'setCorpusVisibility(corpusId: "{corpus}", isPublic: true)',
        {"corpus": (P.PERMISSION,)},
    ),
    Call('updateCorpusDescription(corpusId: "{corpus}", newContent: "x")', _MAY_CHANGE),
    Call('toggleCorpusMemory(corpusId: "{corpus}", enabled: true)', _RUNS_IT),
    Call(
        'reEmbedCorpus(corpusId: "{corpus}", newEmbedder: '
        '"opencontractserver.pipeline.embedders.test_embedder.TestEmbedder")',
        _MAY_CHANGE,
    ),
    Call('setupCorpusIntelligence(corpusId: "{corpus}")', _RUNS_IT),
    Call('runCorpusEnrichment(corpusId: "{corpus}")', _MAY_CHANGE),
    Call('emptyCorpus(corpusId: "{corpus}")', _MAY_DELETE),
    Call('emptyTrash(corpusId: "{corpus}")', _MAY_DELETE),
    Call(
        'createCorpusFolder(corpusId: "{corpus}", parentId: "{folder}", name: "F")',
        _MAY_CHANGE,
    ),
    Call(
        'moveCorpusFolder(folderId: "{folder}", newParentId: "{other_folder}")',
        {"folder": (P.UPDATE,), "corpus": (P.READ, P.UPDATE)},
    ),
    Call(
        'moveDocumentToFolder(corpusId: "{corpus}", documentId: "{document}", '
        'folderId: "{folder}")',
        _MAY_CHANGE,
    ),
    Call(
        'moveDocumentsToFolder(corpusId: "{corpus}", documentIds: ["{document}"], '
        'folderId: "{folder}")',
        _MAY_CHANGE,
    ),
    Call(
        'linkDocumentsToCorpus(corpusId: "{corpus}", documentIds: ["{loose_document}"])',
        _MAY_CHANGE,
        left_out=("loose_document",),
    ),
    Call(
        'removeDocumentsFromCorpus(corpusId: "{corpus}", '
        'documentIdsToRemove: ["{document}"])',
        _MAY_DELETE,
        left_out=("document",),
    ),
    Call(
        'restoreDeletedDocument(corpusId: "{corpus}", documentId: "{trashed}")',
        _MAY_CHANGE,
    ),
    Call(
        'permanentlyDeleteDocument(corpusId: "{corpus}", documentId: "{trashed}")',
        {"corpus": (P.DELETE,), "trashed": (P.DELETE,)},
    ),
    Call(
        f'uploadDocument(addToCorpusId: "{{corpus}}", addToFolderId: "{{folder}}", '
        f"{_FILE})",
        _MAY_CHANGE,
    ),
    Call(
        f'uploadDocumentsZip(addToCorpusId: "{{corpus}}", base64FileString: "{_ZIP}", '
        "makePublic: false)",
        _MAY_CHANGE,
    ),
    Call(
        f'updateDocumentSummary({_PLACE}, newContent: "x")',
        {"corpus": (P.UPDATE,), "document": (P.UPDATE,)},
    ),
    Call(
        'createArtifact(corpusId: "{corpus}", template: "spending-beeswarm")',
    ),
    # People
    Call(
        'createBadge(corpusId: "{corpus}", badgeType: "CORPUS", name: "B", '
        'description: "d", icon: "Trophy")',
        _MAY_CHANGE,
    ),
    Call(
        'awardBadge(badgeId: "{badge}", corpusId: "{corpus}", userId: "{person}")',
        _RUNS_IT,
    ),
    Call(
        'addModerator(corpusId: "{corpus}", userId: "{person}", '
        'permissions: ["lock_threads"])',
        {"corpus": (P.UPDATE, P.PERMISSION)},
    ),
    Call(
        'updateModeratorPermissions(corpusId: "{corpus}", userId: "{moderator}", '
        'permissions: ["pin_threads"])',
        {"corpus": (P.UPDATE, P.PERMISSION)},
    ),
    Call(
        'removeModerator(corpusId: "{corpus}", userId: "{moderator}")',
        {"corpus": (P.UPDATE, P.PERMISSION)},
    ),
    Call(
        "createCorpusAccessToken(corpusId: {corpus_pk}, workerAccountId: {worker_pk})",
        {"corpus": (P.UPDATE, P.PERMISSION)},
    ),
    # What runs by itself
    Call(
        'createAgentConfiguration(corpusId: "{corpus}", scope: "CORPUS", name: "A", '
        'description: "d", systemInstructions: "s")',
        _RUNS_IT,
    ),
    Call(
        'createCorpusAction(corpusId: "{corpus}", fieldsetId: "{schema}", name: "A", '
        'trigger: "add_document")',
        _RUNS_IT,
    ),
    Call(
        'createCorpusAction(corpusId: "{corpus}", analyzerId: "{analyzer}", name: "A", '
        'trigger: "add_document")',
        _RUNS_IT,
    ),
    Call(
        'createCorpusAction(corpusId: "{corpus}", agentConfigId: "{agent}", '
        'taskInstructions: "x", name: "A", trigger: "add_document")',
        _RUNS_IT,
    ),
    Call(
        'addTemplateToCorpus(corpusId: "{corpus}", templateId: "{template}")', _RUNS_IT
    ),
    Call(
        'startCorpusActionBatchRun(corpusActionId: "{agent_action}")',
        {"corpus": (P.READ, P.UPDATE)},
    ),
    Call(
        'startAnalysisOnDoc(analyzerId: "{analyzer}", corpusId: "{corpus}", '
        'documentId: "{document}")',
        _MAY_CHANGE,
    ),
    Call('startResearchReport(corpusId: "{corpus}", prompt: "x")'),
    # Extracts and metadata
    Call(
        'createExtract(corpusId: "{corpus}", fieldsetId: "{schema}", name: "E")',
        _MAY_CHANGE,
        fields="ok message: msg",
    ),
    Call(
        'createExtractIteration(sourceExtractId: "{extract}", axis: "MODEL")',
        {"corpus": (P.READ, P.UPDATE)},
    ),
    Call(
        'createColumn(fieldsetId: "{schema}", name: "C", outputType: "str", query: "q")',
        {"schema": (P.UPDATE,)},
    ),
    Call(
        'addDocsToExtract(extractId: "{extract}", documentIds: ["{other_document}"])',
        {"extract": (P.UPDATE,)},
        left_out=("other_document",),
    ),
    Call(
        'removeDocsFromExtract(extractId: "{extract}", '
        'documentIdsToRemove: ["{document}"])',
        {"extract": (P.UPDATE,)},
        left_out=("document",),
    ),
    Call(
        'startExtract(extractId: "{extract}")',
        {"extract": (P.UPDATE,), "corpus": (P.READ, P.UPDATE)},
    ),
    Call(
        'startExtractForDoc(corpusId: "{corpus}", documentId: "{document}", '
        'fieldsetId: "{schema}")',
        _MAY_CHANGE,
    ),
    Call(
        'createMetadataColumn(corpusId: "{corpus}", name: "M", dataType: "STRING")',
        _MAY_CHANGE,
    ),
    Call(
        f'setMetadataValue({_PLACE}, columnId: "{{field}}", value: "x")',
        {"corpus": (P.UPDATE,), "document": (P.UPDATE,)},
    ),
    Call(
        'deleteMetadataValue(corpusId: "{corpus}", documentId: "{other_document}", '
        'columnId: "{field}")',
        {"corpus": (P.DELETE,), "other_document": (P.DELETE,)},
    ),
)

_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()
_COMPONENT = (
    'componentPath: "opencontractserver.pipeline.embedders.openai_embedder'
    '.OpenAIEmbedder"'
)
_TOOL = 'toolKey: "tool:web_search"'

# Who each of these is for, and somebody else for whom it does nothing. Administrators are
# tried against the owner of a corpus, who is none.
RESERVED = {
    ("owner", "colleague"): (
        'cancelResearchReport(id: "{report}")',
        'deleteNotification(notificationId: "{notification}")',
        'markNotificationRead(notificationId: "{notification}")',
        'markNotificationUnread(notificationId: "{notification}")',
        'revokeBadge(userBadgeId: "{award}")',
        "revokeCorpusAccessToken(tokenId: {token_pk})",
        'rollbackModerationAction(actionId: "{moderation}")',
        f'setArtifactImage(slug: "{{poster_slug}}", base64Png: "{_PNG}")',
        'updateArtifact(slug: "{poster_slug}", title: "New")',
    ),
    ("superuser", "owner"): (
        'approveAuthorityFrontier(id: "{waiting_frontier}")',
        'deleteAuthorityFrontier(ids: ["{frontier}"])',
        'requeueAuthorityFrontier(id: "{frontier}")',
        'rerouteAuthorityFrontier(id: "{frontier}", provider: "USCodeAuthoritySourceProvider")',
        'resetAuthorityFrontier(id: "{frontier}")',
        'runAuthorityDiscovery(frontierIds: ["{frontier}"])',
        'createAuthorityKeyEquivalence(fromKey: "a:2", toKey: "b:2")',
        'updateAuthorityKeyEquivalence(id: "{mapping}", note: "x")',
        'deleteAuthorityKeyEquivalence(id: "{mapping}")',
        'createAuthorityNamespace(prefix: "newcode", displayName: "New")',
        'updateAuthorityNamespace(id: "{namespace}", displayName: "New")',
        'setAuthorityNamespaceAliases(id: "{namespace}", aliases: ["nc"])',
        'deleteAuthorityNamespace(id: "{namespace}")',
        'createCorpusCategory(name: "New")',
        'makeAnalysisPublic(analysisId: "{site_analysis}")',
        'updateCorpusCategory(id: "{category}", name: "New")',
        'deleteCorpusCategory(id: "{category}")',
        "resetPipelineSettings",
        'updatePipelineSettings(defaultLlm: "openai:gpt-4o")',
        f'updateComponentSecrets({_COMPONENT}, secrets: {{{{openai_api_key: "x"}}}})',
        f"deleteComponentSecrets({_COMPONENT})",
        f'updateToolSecrets({_TOOL}, secrets: {{{{api_key: "x"}}}})',
        f"deleteToolSecrets({_TOOL})",
        'createWorkerAccount(name: "another")',
        "deactivateWorkerAccount(workerAccountId: {worker_pk})",
        "reactivateWorkerAccount(workerAccountId: {worker_pk})",
    ),
}

# These modules run their mutations as somebody who may and as somebody who may not.
TESTED_IN = {
    "permissioning/test_mutation_reference_permissions.py": "importAnnotatedDocToCorpus",
    "test_annotation_version_review.py": "carryForwardAnnotation dropStaleAnnotation",
    "test_authority_pack_api.py": "installAuthorityPack",
    "test_corpus_memory_api.py": "updateCorpusMemory",
    "test_coverage_document_mutations.py": "retryDocumentProcessing",
    "test_document_versioning_graphql.py": "restoreDocumentToVersion",
    "test_run_corpus_action.py": "runCorpusAction",
}
# These name no row. Everybody with an account may use them, and only for themselves.
OF_THE_CALLER = {
    "permissioning/test_mutations_follow_checks.py": "createLabelset",
    "test_account_preferences.py": "acceptCookieConsent dismissGettingStarted",
    "test_automation_credential_admin.py": (
        "mintAutomationCredential revokeAutomationCredential rotateAutomationCredential"
    ),
    "test_extract_mutations.py": "createFieldset",
    "test_ingestion_source.py": "createIngestionSource",
    "test_jwt_auth_contract.py": "refreshToken tokenAuth verifyToken",
    "test_label_mutations.py": "createAnnotationLabel",
    "test_notification_graphql.py": "markAllNotificationsRead",
    "test_user_profile.py": "updateMe",
}


@override_settings(WALLS_ENFORCE_WALLS=True)
class MutationsFollowChecksTests(PolicyCase):
    def run_mutation(self, call: str) -> bool:
        """Whether it went through. An error is a refusal too. What was written before it
        stays, so that the caller sees it."""
        name = call.partition("(")[0]
        answer = answer_as(self.owner, f"mutation {{ {call} {{ ok message }} }}")
        return not answer.get("errors") and bool(answer["data"][name]["ok"])

    @staticmethod
    def values(row) -> Any:
        return type(row)._base_manager.filter(pk=row.pk).values().first()

    def test_each_mutation(self):
        # One that is filed leaves through the trash of its corpus.
        loose = Document.objects.create(title="Standalone", creator=self.owner)
        schema, _ = Fieldset.objects.get_or_create(
            corpus=self.corpus, defaults={"name": "Fields", "creator": self.owner}
        )
        field = Column.objects.create(
            name="Term",
            fieldset=schema,
            output_type="string",
            data_type="STRING",
            is_manual_entry=True,
            creator=self.owner,
        )
        rows = {**self.rows, "standalone": loose, "metadata field": field}
        for change in CHANGES:
            row = rows[change.label]
            named = rows[change.names or change.label]
            kind = type(named).__name__.removesuffix("s")
            call = change.call.format(id=to_global_id(f"{kind}Type", named.pk))
            permitted = permission(row, change.action)
            assert permitted, change
            with self.subTest(call=change.call):
                before = self.values(row)
                with transaction.atomic():
                    self.assertTrue(can(self.owner, stored(row), change.action))
                    self.assertTrue(self.run_mutation(call))
                    self.assertNotEqual(self.values(row), before)
                    transaction.set_rollback(True)
                with transaction.atomic():
                    barriers.hold("Kept", [row], [permitted])
                    self.assertFalse(can(self.owner, stored(row), change.action))
                    self.assertFalse(self.run_mutation(call))
                    self.assertEqual(self.values(row), before)
                    transaction.set_rollback(True)


class NamedRows(PolicyCase):
    """The rows that ``CALLS`` and ``RESERVED`` name."""

    def rows_by_name(self) -> dict[str, Any]:
        mine = {"creator": self.owner}
        labels = {
            name: AnnotationLabel.objects.create(
                text=name, label_type=name.upper(), **mine
            )
            for name in ("token_label", "doc_type_label", "relationship_label")
        }
        label_set = self.rows["annotations.labelset"]
        label_set.annotation_labels.add(*labels.values())
        User.objects.filter(pk=self.colleague.pk).update(is_profile_public=True)
        loose, trashed = (
            Document.objects.create(title=title, **mine) for title in ("L", "T")
        )
        DocumentPath.objects.create(
            document=trashed,
            corpus=self.corpus,
            path="/t",
            version_number=1,
            is_current=True,
            is_deleted=True,
            **mine,
        )
        schema, _ = Fieldset.objects.get_or_create(
            corpus=self.corpus, defaults={"name": "Fields", **mine}
        )
        field = Column.objects.create(
            name="Term",
            fieldset=schema,
            output_type="string",
            data_type="STRING",
            is_manual_entry=True,
            **mine,
        )
        Datacell.objects.create(
            column=field,
            document=self.documents[1],
            data_definition="STRING",
            data={"value": "x"},
            **mine,
        )
        deleted_thread = Conversation.objects.create(
            title="D", chat_with_corpus=self.corpus, conversation_type="thread", **mine
        )
        deleted_thread.soft_delete_thread(self.owner)
        agent = self.rows["agents.agentconfiguration"]
        worker = WorkerAccount.create_with_user(name="bot", creator=self.superuser)
        ResearchReport.objects.update(status="COMPLETED")
        return {
            **labels,
            "corpus": self.corpus,
            "document": self.documents[0],
            "other_document": self.documents[1],
            "loose_document": loose,
            "trashed": trashed,
            "folder": self.rows["corpuses.corpusfolder"],
            "other_folder": self.former_rows["corpuses.corpusfolder"],
            "link": self.rows["documents.documentrelationship"],
            "label_set": label_set,
            "annotation": self.rows["annotations.annotation"],
            "relationship": self.rows["annotations.relationship"],
            "note": self.rows["annotations.note"],
            "badge": self.rows["badges.badge"],
            "award": self.rows["badges.userbadge"],
            "extract": self.rows["extracts.extract"],
            "schema": self.rows["extracts.fieldset"],
            "field": field,
            "thread": self.rows["conversations.conversation"],
            "deleted_thread": deleted_thread,
            "message": self.rows["conversations.chatmessage"],
            "moderation": self.rows["conversations.moderationaction"],
            "notification": self.rows["notifications.notification"],
            "analyzer": self.rows["analyzer.analyzer"],
            "site_analysis": Analysis.objects.create(
                analyzer=self.rows["analyzer.analyzer"], creator=self.superuser
            ),
            "template": self.rows["corpuses.corpusactiontemplate"],
            "agent": agent,
            "agent_action": CorpusAction.objects.create(
                name="Agent",
                corpus=self.corpus,
                agent_config=agent,
                task_instructions="x",
                trigger=CorpusActionTrigger.ADD_DOCUMENT,
                **mine,
            ),
            "report": ResearchReport.objects.create(
                corpus=Corpus.objects.create(title="Other", **mine), prompt="x", **mine
            ),
            "their_thread": self.former_rows["conversations.conversation"],
            "their_message": self.former_rows["conversations.chatmessage"],
            "their_corpus": Corpus.objects.create(
                title="Theirs", creator=self.colleague, is_public=True
            ),
            "person": self.colleague,
            "moderator": self.rows["conversations.corpusmoderator"].user,
            "frontier": self.rows["annotations.authorityfrontier"],
            "waiting_frontier": AuthorityFrontier.objects.create(
                canonical_key="a:1",
                provider="a",
                discovery_state=DISCOVERY_STATE_PENDING_APPROVAL,
                candidate_sources=[
                    {
                        "provider": "a",
                        "outcome": DISCOVERY_STATE_PENDING_APPROVAL,
                        "approval_fingerprint": "0" * 64,
                    }
                ],
            ),
            "mapping": AuthorityKeyEquivalence.objects.create(
                from_key="a:1", to_key="b:1", source="manual"
            ),
            "namespace": AuthorityNamespace.objects.create(
                prefix="free", display_name="Free"
            ),
            "category": CorpusCategory.objects.create(
                name="Category", creator=self.superuser
            ),
            "worker": worker,
            "token": CorpusAccessToken.create_token(
                worker_account=worker, corpus=self.corpus
            )[0],
        }

    def setUp(self):
        User.objects.filter(pk=self.owner.pk).update(is_usage_capped=False)
        self.owner.refresh_from_db()
        self.named = self.rows_by_name()
        types = {
            "AuthorityFrontier": "AuthorityFrontierNode",
            "AuthorityKeyEquivalence": "AuthorityKeyEquivalenceNode",
            "AuthorityNamespace": "AuthorityNamespaceNode",
            "ChatMessage": "MessageType",
        }
        self.values: dict[str, Any] = {
            "poster_slug": self.rows["corpuses.artifact"].slug
        }
        for name, row in self.named.items():
            model = type(row).__name__
            self.values[name] = to_global_id(types.get(model, f"{model}Type"), row.pk)
            self.values[f"{name}_pk"] = row.pk

    def attempt(self, user, call: str, fields: str = "ok") -> tuple[bool, list[str]]:
        """Whether it went through, and what it wrote. Then everything is undone."""
        query = f"mutation {{ {call.format(**self.values)} {{ {fields} }} }}"
        name = re.split(r"\W", call)[0]
        with CaptureQueriesContext(connection) as queries:
            answer = answer_as(user, query)
        done = not answer.get("errors") and bool(answer["data"][name]["ok"])
        # A refusal is written down in the audit trail of the walls.
        written = [
            sql
            for sql in (each["sql"] for each in queries)
            if sql.startswith(("INSERT", "UPDATE", "DELETE")) and '"walls_' not in sql
        ]
        transaction.set_rollback(True)
        return done, written


@override_settings(WALLS_ENFORCE_WALLS=True)
class CallsTests(NamedRows):
    def without(self, call: Call, row, *actions: P) -> tuple[bool, list[str]]:
        """Try it while a legal hold keeps everybody from ``actions`` on ``row``."""
        names = [name for action in actions if (name := permission(row, action))]
        with transaction.atomic():
            if names:
                barriers.hold("Kept", [row], names)
            return self.attempt(self.owner, call.call, call.fields)

    def test_each_call_takes_the_listed_rights_and_no_others(self):
        for call in CALLS:
            rights = {name: set(actions) for name, actions in call.takes.items()}
            for _, field, _, _ in Formatter().parse(call.call):
                name = (field or "").removesuffix("_pk")
                if name in self.named and name not in call.left_out:
                    rights.setdefault(name, set()).add(P.READ)
            for name, actions in rights.items():
                row = self.named[name]
                others = set(VERBS) - actions
                with self.subTest(call=call.call, row=name, without=others):
                    self.assertTrue(self.without(call, row, *others)[0])
                for action in actions:
                    if action == P.READ and not permission(row, action):
                        continue  # People, links and accounts have no such right.
                    with self.subTest(call=call.call, row=name, without=action):
                        self.assertEqual(self.without(call, row, action), (False, []))
            for name in call.left_out:
                with self.subTest(call=call.call, left_out=name):
                    _, written = self.without(call, self.named[name], P.READ)
                    self.assertEqual(written, [])


class ReservedTests(NamedRows):
    def test_only_the_right_person_goes_through(self):
        for (who, other), calls in RESERVED.items():
            for call in calls:
                with self.subTest(call=call, user=other), transaction.atomic():
                    attempt = self.attempt(getattr(self, other), call)
                    self.assertEqual(attempt, (False, []))
                with self.subTest(call=call, user=who), transaction.atomic():
                    self.assertTrue(self.attempt(getattr(self, who), call)[0])


class EveryMutationTests(SimpleTestCase):
    def test_every_mutation_is_in_one_place(self):
        """A new one goes into a table, or the module that tests it is named."""
        mutations = schema._schema.mutation_type
        assert mutations is not None
        reserved = [call for calls in RESERVED.values() for call in calls]
        calls = [*(entry.call for entry in (*CHANGES, *CALLS)), *reserved]
        in_tables = {re.split(r"\W", call)[0] for call in calls}
        listed = []
        for module, names in (*TESTED_IN.items(), *OF_THE_CALLER.items()):
            text = (Path(__file__).parents[1] / module).read_text(encoding="utf-8")
            for name in names.split():
                listed.append(name)
                with self.subTest(mutation=name, module=module):
                    self.assertRegex(text, rf"\b{name}\s*[({{]")
        self.assertEqual(sorted({*in_tables, *listed}), sorted(mutations.fields))
        self.assertEqual(len(listed), len(set(listed)), "in the lists twice")
        self.assertEqual(in_tables & set(listed), set())


class OwnRowTests(PolicyCase):
    """Who a new label set belongs to, and whose vote is taken back."""

    def run_as(self, user, call: str) -> dict[str, Any]:
        answer = answer_as(user, f"mutation {{ {call} }}")
        self.assertIsNone(answer.get("errors"))
        (found,) = answer["data"].values()
        return found

    def test_a_label_set_belongs_to_whoever_makes_it(self):
        made = self.run_as(
            self.stranger,
            'createLabelset(title: "Mine", description: "d") { ok obj { id } }',
        )
        self.assertTrue(made["ok"])
        mine = LabelSet.objects.get(title="Mine")
        self.assertEqual(mine.creator, self.stranger)
        self.assertTrue(can(self.stranger, mine, P.DELETE))
        self.assertFalse(can(self.colleague, mine, P.READ))

    def test_a_vote_is_taken_back_by_whoever_gave_it(self):
        thread = self.former_rows["conversations.conversation"]
        gid = to_global_id("ConversationType", thread.pk)
        vote = f'voteConversation(conversationId: "{gid}", voteType: "upvote") {{ ok }}'
        remove = f'removeConversationVote(conversationId: "{gid}") {{ ok }}'
        self.assertTrue(self.run_as(self.owner, vote)["ok"])
        votes = ConversationVote.objects.filter(conversation=thread, creator=self.owner)
        self.run_as(self.colleague, remove)
        self.assertTrue(votes.exists())
        self.assertTrue(self.run_as(self.owner, remove)["ok"])
        self.assertFalse(votes.exists())
