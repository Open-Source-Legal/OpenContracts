"""A mutation does what ``user_can`` says, through the real GraphQL schema.

A service can have a rule of its own: the author, a moderator, the owner of the workspace.
Each mutation here is tried twice as somebody who may make the change, once as it is and
once while something keeps the row as it is. Then the check says no, and so must the
mutation.
"""

import re
from typing import Any, NamedTuple

from django.db import transaction
from django.test import override_settings
from walls import barriers

from config.graphql.schema import schema
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Fieldset
from opencontractserver.shared.services.authorization.policies import can
from opencontractserver.tests.helpers import answer_as
from opencontractserver.tests.permissioning.test_policies import PolicyCase
from opencontractserver.tests.permissioning.test_row_walls import permission, stored
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id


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

_ADMINS = "Administrators only. No row has rights of its own."
_ONES_OWN = "Somebody's own row, that is about nothing."
_ELSEWHERE = "Has a test of its own below, or in the module that is named."
_ALIKE = "Goes the way of a mutation in the table, or takes the same rule."
# Mutations that change or remove something and are not in the table, and why.
NOT_IN_THE_TABLE = {
    **dict.fromkeys(
        (
            "approveAuthorityFrontier",
            "deleteAuthorityFrontier",
            "updateAuthorityKeyEquivalence",
            "deleteAuthorityKeyEquivalence",
            "updateAuthorityNamespace",
            "setAuthorityNamespaceAliases",
            "deleteAuthorityNamespace",
            "updateCorpusCategory",
            "deleteCorpusCategory",
            "updatePipelineSettings",
            "updateComponentSecrets",
            "deleteComponentSecrets",
            "updateToolSecrets",
            "deleteToolSecrets",
        ),
        _ADMINS,
    ),
    **dict.fromkeys(
        (
            "revokeAutomationCredential",
            "revokeCorpusAccessToken",
            "deleteNotification",
            "updateMe",
            "removeVote",
            "removeConversationVote",
            "removeCorpusVote",
        ),
        _ONES_OWN,
    ),
    **dict.fromkeys(
        (
            "updateCorpusMemory",
            "setMetadataValue",
            "deleteMetadataValue",
            "restoreThread",
            # test_legal_holds.py
            "removeModerator",
            "updateModeratorPermissions",
            "updateCorpusDescription",
            # test_document_summaries.py
            "updateDocumentSummary",
            # test_lifecycle and test_document_replacement.py
            "restoreDeletedDocument",
            "restoreDocumentToVersion",
            "emptyTrash",
            "emptyCorpus",
        ),
        _ELSEWHERE,
    ),
    **dict.fromkeys(
        (
            "removeDocTypeAnnotation",
            "updateRelationship",
            "updateRelationships",
            "deleteMultipleAnnotationLabels",
            "removeAnnotationLabelsFromLabelset",
            "unlockThread",
            "unpinThread",
            "moveCorpusFolder",
            "moveDocumentToFolder",
            "moveDocumentsToFolder",
            "removeDocumentsFromCorpus",
            "removeDocsFromExtract",
            "toggleCorpusMemory",
        ),
        _ALIKE,
    ),
    "revokeBadge": "An award is revoked by whoever runs the badge.",
    "setCorpusVisibility": "Publishing takes PERMISSION.",
    # No permission exists that a wall could name.
    "updateArtifact": "Whoever made it.",
    "setArtifactImage": "Whoever made it.",
    "updateDocumentRelationship": "test_policies.py, by its documents and corpus.",
    "deleteDocumentRelationship": "test_policies.py, by its documents and corpus.",
    "deleteDocumentRelationships": "test_policies.py, by its documents and corpus.",
}
_CHANGES_SOMETHING = re.compile(
    "^(remove|update|delete|edit|approve|reject|set[A-Z]|lock|unlock|pin|unpin|restore"
    "|move|revoke|toggle|empty)"
)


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

    def test_the_table_is_complete(self):
        """A new mutation goes into the table, or says why it does not."""
        fields = schema._schema.mutation_type.fields  # type: ignore[union-attr]
        here = {name for name in fields if _CHANGES_SOMETHING.match(name)}
        tested = {change.call.partition("(")[0] for change in CHANGES}
        self.assertEqual(here - tested, set(NOT_IN_THE_TABLE))
