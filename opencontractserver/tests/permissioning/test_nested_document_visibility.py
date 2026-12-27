"""Exercise the nested GraphQL surface with corpus READ and no document grant."""

from types import SimpleNamespace

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from config.graphql.schema import schema
from opencontractserver.agents.models import AgentActionResult
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus, CorpusAction, CorpusActionTrigger
from opencontractserver.documents.models import (
    Document,
    DocumentAnalysisRow,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.feedback.models import UserFeedback
from opencontractserver.research.models import ResearchReport
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import Assignment, User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class NestedDocumentVisibilityTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="nested-owner")
        self.reader = User.objects.create_user(username="nested-reader")
        self.corpus = Corpus.objects.create(title="Shared", creator=self.owner)
        self.doc = self.add_document("current")
        self.other = self.add_document("other")
        self.c = to_global_id("CorpusType", self.corpus.pk)
        self.d = to_global_id("DocumentType", self.doc.pk)
        self.grant(self.corpus)
        self.label = AnnotationLabel.objects.create(
            creator=self.owner, text="Public badge", label_type=DOC_TYPE_LABEL
        )

    def add_document(self, title):
        doc = Document.objects.create(creator=self.owner, title=title)
        DocumentPath.objects.create(
            document=doc,
            corpus=self.corpus,
            creator=self.owner,
            path=f"/{title}",
            version_number=1,
        )
        return doc

    def grant(self, obj, *actions):
        set_permissions_for_obj_to_user(self.reader, obj, [P.READ, *actions])

    def query(self, query, **variables):
        result = schema.execute_sync(
            query,
            variable_values=variables,
            context_value=SimpleNamespace(user=self.reader),
        )
        self.assertIsNone(result.errors)
        return result.data

    def document(self, fields):
        return self.query(
            "query($d: ID!, $c: ID!) { document(id:$d, corpusId:$c) { "
            + fields
            + " } }",
            d=self.d,
            c=self.c,
        )["document"]

    def sources(self):
        analyzer = Analyzer.objects.create(
            id="nested", creator=self.owner, task_name="test.task"
        )
        analysis = Analysis.objects.create(
            creator=self.owner, analyzer=analyzer, analyzed_corpus=self.corpus
        )
        analysis.analyzed_documents.add(self.doc)
        extract = Extract.objects.create(
            creator=self.owner,
            corpus=self.corpus,
            name="Private",
            fieldset=Fieldset.objects.create(name="Fields", creator=self.owner),
        )
        extract.documents.add(self.doc)
        return analysis, extract

    def test_nested_sources_rows_cells_and_full_source_list(self):
        analysis, extract = self.sources()
        row = DocumentAnalysisRow.objects.create(
            document=self.doc, analysis=analysis, creator=self.owner
        )
        cell = Datacell.objects.create(
            creator=self.owner,
            document=self.doc,
            extract=extract,
            column=Column.objects.create(
                creator=self.owner,
                fieldset=extract.fieldset,
                query="field",
                output_type="str",
            ),
            data_definition="str",
        )
        cell.sources.add(
            Annotation.objects.create(
                document=self.doc,
                corpus=self.corpus,
                annotation_label=self.label,
                creator=self.owner,
                created_by_analysis=analysis,
            )
        )
        fields = """
            includedInAnalyses { totalCount }
            extracts { totalCount }
            rows { totalCount edges { node { id } } }
            extractedDatacells { totalCount edges { node { fullSourceList { id } } } }
        """
        for field in self.document(fields).values():
            self.assertEqual(field["totalCount"], 0)

        self.grant(self.doc)
        self.grant(cell)
        self.grant(row)
        self.assertEqual(self.document(fields)["extractedDatacells"]["totalCount"], 0)
        self.assertEqual(self.document(fields)["rows"]["totalCount"], 0)
        self.grant(extract)
        doc = self.document(fields)
        self.assertEqual(doc["extracts"]["totalCount"], 1)
        self.assertEqual(
            doc["extractedDatacells"]["edges"][0]["node"]["fullSourceList"], []
        )
        self.grant(analysis)
        doc = self.document(fields)
        for field in doc.values():
            self.assertEqual(field["totalCount"], 1)
        self.assertEqual(
            len(doc["extractedDatacells"]["edges"][0]["node"]["fullSourceList"]), 1
        )

    def test_action_result_does_not_disclose_private_configuration(self):
        action = CorpusAction.objects.create(
            creator=self.owner,
            corpus=self.corpus,
            name="Private",
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            task_instructions="Private instructions",
        )
        AgentActionResult.objects.create(
            creator=self.owner, document=self.doc, corpus_action=action
        )
        fields = "agentActionResults { edges { node { corpusAction { name } } } }"
        result = self.document(fields)["agentActionResults"]["edges"]
        self.assertEqual(result, [{"node": {"corpusAction": None}}])
        self.grant(action)
        result = self.document(fields)["agentActionResults"]["edges"]
        self.assertEqual(result[0]["node"]["corpusAction"]["name"], "Private")

    def test_action_rows_require_document_and_source_access(self):
        analysis, _ = self.sources()
        row = DocumentAnalysisRow.objects.create(
            creator=self.owner, document=self.doc, analysis=analysis
        )
        self.grant(analysis)
        query = """query($d:ID!, $c:ID!) {
            documentCorpusActions(documentId:$d, corpusId:$c) { analysisRows { id } }
        }"""
        data = self.query(query, d=self.d, c=self.c)
        self.assertEqual(data["documentCorpusActions"]["analysisRows"], [])
        self.grant(self.doc)
        data = self.query(query, d=self.d, c=self.c)
        self.assertEqual(
            data["documentCorpusActions"]["analysisRows"],
            [{"id": to_global_id("DocumentAnalysisRowType", row.pk)}],
        )

    def test_private_chats_relationships_reports_and_assignments(self):
        analysis, _ = self.sources()
        for source in (analysis, None):
            Relationship.objects.create(
                document=self.doc,
                corpus=self.corpus,
                relationship_label=self.label,
                creator=self.owner,
                created_by_analysis=source,
            )
        for creator, document in (
            (self.owner, self.doc),
            (self.reader, self.doc),
            (self.reader, self.other),
        ):
            conversation = Conversation.objects.create(
                creator=creator,
                chat_with_document=document,
                conversation_type=ConversationTypeChoices.CHAT,
            )
            ChatMessage.objects.create(
                creator=creator,
                conversation=conversation,
                source_document=document,
                msg_type="HUMAN",
                content=creator.username,
            )
            Assignment.objects.create(assignor=creator, document=document)
            report = ResearchReport.objects.create(
                creator=creator, corpus=self.corpus, prompt="Report"
            )
            report.source_documents.add(document)

        doc = self.document("""
            chatMessages(first:1) { totalCount edges { node { content } } }
            relationships(first:1) { totalCount edges { node { createdByAnalysis { id } } } }
            assignmentSet { totalCount edges { node { document { id } } } }
            citedInResearchReports { totalCount }
        """)
        for name, field in doc.items():
            self.assertEqual(field["totalCount"], 1, name)
        self.assertEqual(
            doc["chatMessages"]["edges"][0]["node"]["content"], self.reader.username
        )

        self.assertIsNone(doc["assignmentSet"]["edges"][0]["node"]["document"])

    def test_corpus_membership_does_not_disclose_document_grants(self):
        self.assertEqual(self.document("objectSharedWith")["objectSharedWith"], [])
        self.grant(self.doc, P.PERMISSION)
        grants = self.document("objectSharedWith")["objectSharedWith"]
        self.assertEqual(grants[0]["id"], self.reader.pk)
        self.assertIn("permission_document", grants[0]["permissions"])

    def test_message_grant_cannot_disclose_private_conversation(self):
        chat = Conversation.objects.create(
            creator=self.owner,
            chat_with_document=self.doc,
            conversation_type=ConversationTypeChoices.CHAT,
        )
        message = ChatMessage.objects.create(
            creator=self.owner,
            conversation=chat,
            source_document=self.doc,
            msg_type="HUMAN",
            content="one message",
        )
        fields = "chatMessages { edges { node { content conversation { id } } } }"
        set_permissions_for_obj_to_user(self.reader, message, [P.UPDATE])
        self.assertEqual(self.document(fields)["chatMessages"]["edges"], [])
        self.grant(message)
        self.assertEqual(
            self.document(fields)["chatMessages"]["edges"],
            [{"node": {"content": "one message", "conversation": None}}],
        )
        self.grant(chat)
        self.assertIsNotNone(
            self.document(fields)["chatMessages"]["edges"][0]["node"]["conversation"]
        )

    def test_relationship_batch_rejects_cross_document_endpoints_and_moves(self):
        self.grant(self.doc, P.UPDATE)
        self.grant(self.other, P.UPDATE)
        self.grant(self.corpus, P.UPDATE)
        relationship = Relationship.objects.create(
            creator=self.owner,
            document=self.doc,
            corpus=self.corpus,
            relationship_label=self.label,
        )
        first, second = (
            Annotation.objects.create(
                creator=self.owner,
                document=doc,
                corpus=self.corpus,
                annotation_label=self.label,
            )
            for doc in (self.doc, self.other)
        )
        valid = {
            "id": to_global_id("RelationshipType", relationship.pk),
            "documentId": self.d,
            "corpusId": self.c,
            "relationshipLabelId": to_global_id("AnnotationLabelType", self.label.pk),
            "sourceIds": [to_global_id("AnnotationType", first.pk)],
            "targetIds": [],
        }
        mutation = """mutation($rows:[RelationInputType]) {
            updateRelationships(relationships:$rows) { ok }
        }"""
        for change in (
            {"documentId": to_global_id("DocumentType", self.other.pk)},
            {"targetIds": [to_global_id("AnnotationType", second.pk)]},
        ):
            result = self.query(mutation, rows=[valid, {**valid, **change}])
            self.assertFalse(result["updateRelationships"]["ok"])
            self.assertFalse(relationship.source_annotations.exists())
        self.assertTrue(self.query(mutation, rows=[valid])["updateRelationships"]["ok"])
        self.assertTrue(relationship.source_annotations.filter(pk=first.pk).exists())

    def test_document_relationships_keep_direction_and_parent(self):
        for source, target in [(self.doc, self.other), (self.other, self.doc)]:
            DocumentRelationship.objects.create(
                creator=self.owner,
                corpus=self.corpus,
                source_document=source,
                target_document=target,
                relationship_type="NOTES",
            )
        doc = self.document(
            "sourceRelationships { totalCount } targetRelationships { totalCount }"
        )
        for field in doc.values():
            self.assertEqual(field["totalCount"], 1)

    def test_badges_filters_summaries_and_counts_agree(self):
        analysis, extract = self.sources()
        hidden = AnnotationLabel.objects.create(
            creator=self.owner, text="Hidden badge", label_type=DOC_TYPE_LABEL
        )
        span = AnnotationLabel.objects.create(
            creator=self.owner, text="Span", label_type="SPAN_LABEL"
        )
        for label, source in [
            (self.label, {}),
            (span, {}),
            (hidden, {"created_by_analysis": analysis}),
            (hidden, {"created_by_extract": extract}),
        ]:
            annotation = Annotation.objects.create(
                creator=self.owner,
                corpus=self.corpus,
                document=self.doc,
                annotation_label=label,
                **source,
            )
            UserFeedback.objects.create(
                creator=self.owner, commented_annotation=annotation
            )
        result = self.query(
            """
            query($c: ID!, $scope: String!, $label: String!, $a: String!) {
                corpus(id:$c) {
                    annotationCount allAnnotationSummaries { id } appliedAnalyzerIds
                    documents { edges { node { docTypeLabels { text } } } }
                }
                corpusStats(corpusId:$c) { totalAnnotations totalComments }
                documents(inCorpusWithId:$scope) { edges { node { docTypeLabels { text } } } }
                byLabel: documents(inCorpusWithId:$scope, hasLabelWithId:$label) { totalCount }
                byId: corpusDocumentIds(inCorpusWithId:$scope, hasAnnotationsWithIds:$a)
                documentStats(inCorpusWithId:$scope, hasLabelWithId:$label) { totalDocs }
            }
        """,
            c=self.c,
            scope=self.c,
            label=to_global_id("AnnotationLabelType", hidden.pk),
            a=to_global_id("AnnotationType", annotation.pk),
        )
        corpus = result["corpus"]
        for docs in (corpus["documents"], result["documents"]):
            labels = [
                label["text"]
                for edge in docs["edges"]
                for label in edge["node"]["docTypeLabels"]
            ]
            self.assertEqual(labels, ["Public badge"])
        self.assertEqual(corpus["annotationCount"], 2)
        self.assertEqual(len(corpus["allAnnotationSummaries"]), 2)
        self.assertEqual(corpus["appliedAnalyzerIds"], [])
        self.assertEqual(
            result["corpusStats"], {"totalAnnotations": 2, "totalComments": 2}
        )
        self.assertEqual(result["byLabel"]["totalCount"], 0)
        self.assertEqual(result["byId"], [])
        self.assertEqual(result["documentStats"]["totalDocs"], 0)

    def test_structural_cards_only_in_authorized_corpus_scope(self):
        structure = StructuralAnnotationSet.objects.create(creator=self.owner)
        Document.objects.filter(pk=self.doc.pk).update(
            structural_annotation_set=structure
        )
        private = Corpus.objects.create(title="Private", creator=self.owner)
        for corpus in (None, private):
            Annotation.objects.create(
                structural_set=structure,
                structural=True,
                corpus=corpus,
                annotation_label=self.label,
                creator=self.owner,
            )
        result = self.query(
            """
            query($c:ID!) {
                scoped: annotations(corpusId:$c, structural:true) {
                    totalCount edges { node { document { id } } }
                }
                global: annotations(structural:true) { totalCount }
            }
        """,
            c=self.c,
        )
        self.assertEqual(result["scoped"]["totalCount"], 1)
        self.assertEqual(result["scoped"]["edges"][0]["node"]["document"]["id"], self.d)
        # Without a scope too: a row of the parser has the rights of its corpus.
        self.assertEqual(result["global"]["totalCount"], 1)

    def test_path_events_require_independent_access_to_each_version(self):
        previous = Document.objects.create(
            creator=self.owner,
            title="Previous",
            version_tree_id=self.doc.version_tree_id,
            is_current=False,
        )
        old = DocumentPath.objects.create(
            creator=self.owner,
            corpus=self.corpus,
            document=previous,
            path="/old",
            version_number=1,
            is_current=False,
        )
        DocumentPath.objects.filter(document=self.doc).update(
            parent=old, version_number=2
        )
        Document.objects.filter(pk=self.doc.pk).update(parent=previous)
        fields = "hasVersionHistory pathHistory(corpusId:$c) { events { path } originalPath moveCount }"
        self.assertEqual(self.document(fields)["pathHistory"]["events"], [])
        self.grant(self.doc)
        history = self.document(fields)["pathHistory"]
        self.assertEqual(history["events"], [{"path": "/current"}])
        self.assertEqual(history["originalPath"], "/current")
        self.assertEqual(history["moveCount"], 0)
        self.assertFalse(self.document(fields)["hasVersionHistory"])
        self.grant(previous)
        self.assertTrue(self.document(fields)["hasVersionHistory"])
        self.assertEqual(len(self.document(fields)["pathHistory"]["events"]), 2)

    def test_creation_is_projected_once_per_page_and_corpus(self):
        self.grant(self.corpus, P.CREATE)
        self.grant(self.doc)
        private = Corpus.objects.create(title="Private", creator=self.reader)

        def page(size):
            with CaptureQueriesContext(connection) as queries:
                result = self.query(
                    """
                    query($scope:String!, $c:ID!, $other:ID!, $first:Int!) {
                        documents(inCorpusWithId:$scope, first:$first) {
                            edges { node { id ...Capabilities } }
                        }
                    }
                    fragment Capabilities on DocumentType {
                        hasVersionHistory
                        can: canCreateAnnotations(corpusId:$c)
                        unrelated: canCreateAnnotations(corpusId:$other)
                    }
                """,
                    scope=self.c,
                    c=self.c,
                    other=to_global_id("CorpusType", private.pk),
                    first=size,
                )
            return [edge["node"] for edge in result["documents"]["edges"]], len(queries)

        page(1)
        _, small = page(1)
        docs, large = page(2)
        self.assertEqual(len(docs), 2)
        self.assertEqual(large, small)
        for doc in docs:
            self.assertEqual(doc["can"], doc["id"] == self.d)
            self.assertFalse(doc["unrelated"])
