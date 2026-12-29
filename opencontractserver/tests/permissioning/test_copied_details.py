"""Details of a row that are out of reach must not come out through a copy of them.

A rule says who may read a row. These cases are about what repeats something from it: an
export, the log of a run, the filter of another list, a label that is offered by number.
"""

import json
from unittest.mock import Mock, patch

from django.contrib.auth.models import AnonymousUser

from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.annotations.models import (
    SPAN_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.annotations.services.version_review import (
    AnnotationVersionReviewService,
)
from opencontractserver.constants.annotations import MANUAL_ANNOTATION_SENTINEL
from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
)
from opencontractserver.documents.versioning import import_document
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.export_v2 import package_action_trail
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

INSTRUCTIONS = "Flag every clause below our walk-away price"


class ActionSetupTests(NamesTestCase):
    """Instructions and tools of an action take READ on the action itself."""

    def setUp(self):
        self.agent = AgentConfiguration.objects.create(
            name="Price reviewer",
            scope="CORPUS",
            corpus=self.corpus,
            creator=self.owner,
            system_instructions="Review",
        )
        self.action = CorpusAction.objects.create(
            name="Review",
            corpus=self.corpus,
            creator=self.owner,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            task_instructions=INSTRUCTIONS,
            pre_authorized_tools=["update_document_summary"],
        )

    def test_an_export_leaves_out_what_an_editor_may_only_delete(self):
        grant(self.colleague, self.corpus, [P.READ, P.UPDATE])
        listed = """query ($corpus: ID) {
            corpusActions(corpusId: $corpus) { edges { node { name taskInstructions } } }
        }"""

        def shown(user):
            data = execute_as(user, listed, corpus=self.gid(self.corpus))
            return [edge["node"] for edge in data["corpusActions"]["edges"]]

        def exported(user):
            trail = package_action_trail(self.corpus, user=user)
            return [action["task_instructions"] for action in trail["actions"]]

        self.assertEqual(
            shown(self.colleague), [{"name": "Review", "taskInstructions": ""}]
        )
        self.assertEqual(exported(self.colleague), [])
        self.assertEqual(exported(self.owner), [INSTRUCTIONS])
        grant(self.colleague, self.action, [P.READ])
        self.assertEqual(exported(self.colleague), [INSTRUCTIONS])

    def test_the_result_of_a_run_does_not_repeat_the_setup(self):
        self.corpus.is_public = True
        self.corpus.save()
        AgentActionResult.objects.create(
            corpus_action=self.action,
            document=self.document,
            creator=self.owner,
            agent_response="Nothing found",
            tools_executed=[{"name": "update_document_summary"}],
            execution_metadata={
                "tools_available": ["update_document_summary"],
                "agent_config_name": self.agent.name,
            },
        )
        query = """query ($document: ID!) { document(id: $document) {
            agentActionResults { edges { node {
                agentResponse toolsExecuted executionMetadata
            } } }
        } }"""

        def result(user):
            data = execute_as(user, query, document=self.gid(self.document))
            (edge,) = data["document"]["agentActionResults"]["edges"]
            return edge["node"]

        for user in (AnonymousUser(), self.colleague):
            with self.subTest(user=str(user)):
                shown = result(user)
                self.assertEqual(shown["agentResponse"], "Nothing found")
                self.assertEqual(shown["toolsExecuted"], [])
                self.assertEqual(json.loads(shown["executionMetadata"]), {})
        grant(self.colleague, self.action, [P.READ])
        for user in (self.owner, self.colleague):
            shown = result(user)
            self.assertEqual(len(shown["toolsExecuted"]), 1)
            self.assertIn("Price reviewer", shown["executionMetadata"])

    def test_the_action_behind_a_result_is_not_confirmed(self):
        AgentActionResult.objects.create(
            corpus_action=self.action, document=self.document, creator=self.owner
        )
        grant(self.colleague, self.corpus, [P.READ])
        grant(self.colleague, self.document, [P.READ])
        query = """query ($document: ID!, $corpus: ID!, $action: ID, $about: ID) {
            document(id: $document, corpusId: $corpus) {
                byAction: agentActionResults(corpusAction_Id: $action) { totalCount }
                byDocument: agentActionResults(document_Id: $about) { totalCount }
            }
        }"""

        def found(user):
            data = execute_as(
                user,
                query,
                document=self.gid(self.document),
                corpus=self.gid(self.corpus),
                action=self.gid(self.action),
                about=self.gid(self.document),
            )["document"]
            bare = execute_as(
                user,
                query,
                document=self.gid(self.document),
                corpus=self.gid(self.corpus),
                action=self.action.pk,
                about=self.document.pk,
            )["document"]
            self.assertEqual(bare, data)
            return data["byAction"]["totalCount"], data["byDocument"]["totalCount"]

        self.assertEqual(found(self.owner), (1, 1))
        self.assertEqual(found(self.colleague), (0, 1))
        grant(self.colleague, self.action, [P.READ])
        self.assertEqual(found(self.colleague), (1, 1))


class CarriedLabelTests(NamesTestCase):
    """Whoever carries an annotation to a new version picks from the corpus's set."""

    CARRY = """mutation ($annotation: ID!, $document: ID!, $label: ID) {
        carryForwardAnnotation(
            annotationId: $annotation, targetDocumentId: $document,
            annotationLabelId: $label
        ) { successor { annotationLabel { text } } }
    }"""

    def setUp(self):
        self.mine = self.make_corpus("Mine", self.colleague)
        self.used = self.mine.ensure_label_and_labelset(
            label_text="Term", label_type=SPAN_LABEL, creator_id=self.colleague.pk
        )
        self.old = self.upload("Pay promptly.")
        self.annotation = Annotation.objects.create(
            document=self.old,
            corpus=self.mine,
            creator=self.colleague,
            annotation_label=self.used,
            annotation_type=SPAN_LABEL,
            raw_text="Pay promptly.",
            json={"start": 0, "end": 13, "text": "Pay promptly."},
        )
        self.new = self.upload("Pay promptly. Or else.")
        AnnotationVersionReviewService.carry_version(self.new)
        self.secret = AnnotationLabel.objects.create(
            text="Project Falcon", label_type=SPAN_LABEL, creator=self.owner
        )

    def upload(self, text):
        return import_document(
            corpus=self.mine,
            path="/contract.txt",
            content=text.encode(),
            user=self.colleague,
            file_type="text/plain",
            title="Contract",
        )[0]

    def carry(self, label):
        data = execute_as(
            self.colleague,
            self.CARRY,
            annotation=self.gid(self.annotation),
            document=self.gid(self.new),
            label=self.gid(label),
        )
        return data["carryForwardAnnotation"]["successor"]["annotationLabel"]["text"]

    def test_a_corpus_without_a_set_offers_no_label(self):
        """``included_in_labelset=None`` once matched every label that is in no set."""
        execute_as(
            self.colleague,
            """mutation ($corpus: String!) {
                updateCorpus(id: $corpus, labelSet: null) { ok }
            }""",
            corpus=self.gid(self.mine),
        )
        self.assertIsNone(Corpus.objects.get(pk=self.mine.pk).label_set)
        with self.assertRaisesRegex(AssertionError, "compatible label"):
            self.carry(self.secret)

    def test_the_set_of_the_corpus_is_offered(self):
        with self.assertRaisesRegex(AssertionError, "compatible label"):
            self.carry(self.secret)
        other = self.mine.ensure_label_and_labelset(
            label_text="Deadline", label_type=SPAN_LABEL, creator_id=self.colleague.pk
        )
        self.assertEqual(self.carry(other), "Deadline")


class ConfirmingFilterTests(NamesTestCase):
    """A filter that names a hidden row answers as if there were no such row."""

    def edges(self, user, query, **variables):
        ((_, found),) = execute_as(user, query, **variables).items()
        return len(found["edges"])

    def test_annotations_by_label_set_and_analysis(self):
        labels = LabelSet.objects.create(title="Private", creator=self.owner)
        label = AnnotationLabel.objects.create(
            text="Risk", label_type=TOKEN_LABEL, creator=self.owner
        )
        labels.annotation_labels.add(label)
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="falcon", description="Falcon", task_name="t", creator=self.owner
            ),
            analyzed_corpus=self.corpus,
            creator=self.owner,
        )
        for made_by in (analysis, None):
            Annotation.objects.create(
                document=self.document,
                corpus=self.corpus,
                creator=self.owner,
                annotation_label=label,
                analysis=made_by,
                raw_text="Rent",
                page=0,
                json={},
            )
        for row in (self.corpus, self.document):
            grant(self.colleague, row, [P.READ])
        corpus, by_analysis = self.gid(self.corpus), self.gid(analysis)
        in_corpus = "query ($corpus: ID, $set: ID, $made: String) "
        nested = """query (
            $document: ID!, $corpus: ID!, $set: String, $made: String
        ) { document(id: $document, corpusId: $corpus) { docAnnotations(
            usesLabelFromLabelsetId: $set, createdByAnalysisIds: $made
        ) { edges { node { id } } } } }"""

        def listed(user, **variables):
            found = self.edges(
                user,
                in_corpus + """{ annotations(
                    corpusId: $corpus, usesLabelFromLabelsetId: $set,
                    createdByAnalysisIds: $made
                ) { edges { node { id } } } }""",
                corpus=corpus,
                **variables,
            )
            data = execute_as(
                user,
                nested,
                document=self.gid(self.document),
                corpus=corpus,
                **variables,
            )
            if variables:  # Without a filter it is a list of its own.
                shown = data["document"]["docAnnotations"]["edges"]
                self.assertEqual(len(shown), found)
            return found

        def others(user):
            data = execute_as(
                user,
                """query ($corpus: ID!, $document: ID!, $made: String!, $one: ID) {
                    bulkDocAnnotationsInCorpus(
                        corpusId: $corpus, forAnalysisIds: $made
                    ) { id }
                    pageAnnotations(
                        corpusId: $corpus, documentId: $document, currentPage: 1,
                        forAnalysisIds: $made
                    ) { pageAnnotations { id } }
                    corpus(id: $corpus) { allAnnotationSummaries(analysisId: $one) { id } }
                }""",
                corpus=corpus,
                document=self.gid(self.document),
                made=by_analysis,
                one=by_analysis,
            )
            return (
                len(data["bulkDocAnnotationsInCorpus"]),
                len(data["pageAnnotations"]["pageAnnotations"]),
                len(data["corpus"]["allAnnotationSummaries"]),
            )

        both = f"{by_analysis},{MANUAL_ANNOTATION_SENTINEL}"
        self.assertEqual(listed(self.owner, set=self.gid(labels)), 2)
        self.assertEqual(listed(self.owner, made=by_analysis), 1)
        self.assertEqual(listed(self.owner, made=both), 2)
        self.assertEqual(others(self.owner), (1, 1, 1))

        self.assertEqual(listed(self.colleague), 2)
        self.assertEqual(listed(self.colleague, set=self.gid(labels)), 0)
        self.assertEqual(listed(self.colleague, made=by_analysis), 0)
        self.assertEqual(listed(self.colleague, made=both), 1)
        self.assertEqual(others(self.colleague), (0, 0, 0))

        grant(self.colleague, labels, [P.READ])
        grant(self.colleague, analysis, [P.READ])
        self.assertEqual(listed(self.colleague, set=self.gid(labels)), 2)
        self.assertEqual(others(self.colleague), (1, 1, 1))

    def test_threads_by_what_they_are_about(self):
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            chat_with_document=self.document,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        grant(self.colleague, thread, [P.READ])
        query = """query (
            $corpus: String, $document: String, $filed: Boolean, $about: Boolean
        ) { conversations(
            corpusId: $corpus, documentId: $document, hasCorpus: $filed,
            hasDocument: $about
        ) { edges { node { title } } } }"""
        cases = (
            {"corpus": self.gid(self.corpus)},
            {"document": self.gid(self.document)},
            {"filed": True},
            {"about": True},
        )

        def found(user):
            return [self.edges(user, query, **case) for case in cases]

        self.assertEqual(self.edges(self.colleague, query), 1)
        self.assertEqual(found(self.owner), [1, 1, 1, 1])
        self.assertEqual(found(self.colleague), [0, 0, 0, 0])
        self.assertEqual(self.edges(self.colleague, query, filed=False), 1)
        grant(self.colleague, self.document, [P.READ])
        self.assertEqual(found(self.colleague), [0, 1, 0, 1])
        self.assertEqual(self.edges(self.owner, query, filed=False), 0)

    def test_analyzers_by_their_engine(self):
        engine = GremlinEngine.objects.create(url="http://hidden", creator=self.owner)
        Analyzer.objects.create(
            id="shared",
            description="Shared",
            host_gremlin=engine,
            creator=self.owner,
            is_public=True,
        )
        query = """query ($engine: String) { analyzers(
            hostedByGremlinEngineId: $engine
        ) { edges { node { id } } } }"""
        name = self.gid(engine)
        self.assertEqual(self.edges(self.owner, query, engine=name), 1)
        self.assertEqual(self.edges(self.colleague, query, engine=name), 0)

    def test_a_message_search_does_not_load_the_embedder_of_a_hidden_corpus(self):
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        query = """query ($corpus: ID, $thread: ID) { searchMessages(
            query: "x", corpusId: $corpus, conversationId: $thread
        ) { id } }"""
        store = (
            "opencontractserver.llms.vector_stores.core_conversation_vector_stores"
            ".CoreChatMessageVectorStore"
        )

        def searches(user: User, **scope) -> int:
            with patch(store, return_value=Mock(search=Mock(return_value=[]))) as made:
                self.assertEqual(
                    execute_as(user, query, **scope), {"searchMessages": []}
                )
            return made.call_count

        for scope in (
            {"corpus": self.gid(self.corpus)},
            {"thread": self.gid(thread)},
        ):
            self.assertEqual(searches(self.owner, **scope), 1)
            self.assertEqual(searches(self.colleague, **scope), 0)
