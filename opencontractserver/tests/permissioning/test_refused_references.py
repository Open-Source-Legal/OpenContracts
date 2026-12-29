"""What a write names without being able to see it, whether it fails or leaves it out."""

from typing import Any, ClassVar

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers
from walls.models import AuditEvent

from opencontractserver.analyzer.models import Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.constants.permissioning import (
    MAX_REFUSALS_AT_ONCE,
    WRITE_REFUSED,
)
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import (
    Artifact,
    Corpus,
    CorpusAction,
    CorpusFolder,
)
from opencontractserver.document_imports.services import import_document_for_user
from opencontractserver.documents.models import Document, DocumentRelationship
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.shared.refusals import Refusals
from opencontractserver.shared.services.authorization import log_denial, log_unseen
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning import test_refused_writes
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

LINK = """mutation ($corpus: String!, $ids: [String]!) {
    linkDocumentsToCorpus(corpusId: $corpus, documentIds: $ids) { ok message }
}"""
REMOVE = """mutation ($corpus: String!, $ids: [String]!) {
    removeDocumentsFromCorpus(corpusId: $corpus, documentIdsToRemove: $ids) {
        ok message
    }
}"""
MOVE = """mutation ($corpus: ID!, $ids: [ID]!, $folder: ID) {
    moveDocumentsToFolder(corpusId: $corpus, documentIds: $ids, folderId: $folder) {
        ok message
    }
}"""
ADD_TO_EXTRACT = """mutation ($extract: ID!, $ids: [ID]!) {
    addDocsToExtract(extractId: $extract, documentIds: $ids) { ok message }
}"""
REMOVE_FROM_EXTRACT = """mutation ($extract: ID!, $ids: [ID]!) {
    removeDocsFromExtract(extractId: $extract, documentIdsToRemove: $ids) {
        ok message
    }
}"""
CREATE_GROUP = """mutation ($ids: [ID]!) {
    createCorpusGroup(title: "G", corpusIds: $ids) { ok message }
}"""
UPDATE_ARTIFACT = """mutation ($slug: String!) {
    updateArtifact(slug: $slug, title: "Mine") { ok message }
}"""
SUMMARIZE = """mutation ($corpus: ID!, $document: ID!) {
    updateDocumentSummary(
        corpusId: $corpus, documentId: $document, newContent: "x"
    ) { ok message }
}"""


class RefusedReferencesTests(test_refused_writes.RefusalCase):
    own: ClassVar[Corpus]
    private: ClassVar[Corpus]
    mine: ClassVar[Document]
    hidden: ClassVar[Document]
    folder: ClassVar[CorpusFolder]
    extract: ClassVar[Extract]
    artifact: ClassVar[Artifact]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.own = Corpus.objects.create(title="Own", creator=cls.reader)
        cls.private = Corpus.objects.create(title="Private", creator=cls.owner)
        cls.mine = cls.file(cls.own, cls.reader)
        cls.hidden = cls.file(cls.private, cls.owner)
        cls.folder = CorpusFolder.objects.create(
            name="F", corpus=cls.private, creator=cls.owner
        )
        cls.extract = Extract.objects.create(
            name="E",
            corpus=cls.own,
            fieldset=Fieldset.objects.create(name="S", creator=cls.reader),
            creator=cls.reader,
        )
        cls.artifact = Artifact.objects.create(
            corpus=cls.private, template="spending-beeswarm", creator=cls.owner
        )

    @staticmethod
    def file(corpus, user):
        document = Document.objects.create(title="D", creator=user)
        return corpus.add_document(document=document, user=user)[0]

    def outcome(self, query, **variables) -> tuple[Any, list[tuple[str, str]], int]:
        """The answer, (permission, object) of each entry, and the cost of the answer."""
        AuditEvent.objects.filter(action=WRITE_REFUSED).delete()
        refusals = Refusals()
        with refusals.collecting(), CaptureQueriesContext(connection) as queries:
            (answer,) = execute_as(self.reader, query, **variables).values()
        refusals.store()
        return answer, [(row[1], row[3]) for row in self.refusals()], len(queries)

    def ids(self, *documents):
        return [to_global_id("DocumentType", pk) for pk in documents]

    def test_a_hidden_row_is_recorded_and_answered_like_a_missing_one(self):
        """The answer names the ID that was sent, and differs in nothing else."""
        corpus = to_global_id("CorpusType", self.own.pk)
        extract = to_global_id("ExtractType", self.extract.pk)
        self.extract.documents.add(self.hidden)
        document = ("read_document", str(self.hidden.pk))

        def documents(name, query, **variables):
            return (
                name,
                query,
                lambda pk: {**variables, "ids": self.ids(pk)},
                self.hidden.pk,
                document,
            )

        for name, query, variables, key, entry in (
            documents("link", LINK, corpus=corpus),
            documents("remove", REMOVE, corpus=corpus),
            documents("move", MOVE, corpus=corpus),
            documents("add to extract", ADD_TO_EXTRACT, extract=extract),
            documents("remove from extract", REMOVE_FROM_EXTRACT, extract=extract),
            (
                "group",
                CREATE_GROUP,
                lambda pk: {"ids": [to_global_id("CorpusType", pk)]},
                self.private.pk,
                ("read_corpus", str(self.private.pk)),
            ),
            (
                "move to folder",
                MOVE,
                lambda pk: {
                    "corpus": corpus,
                    "ids": self.ids(self.mine.pk),
                    "folder": to_global_id("CorpusFolderType", pk),
                },
                self.folder.pk,
                ("read_corpusfolder", str(self.folder.pk)),
            ),
            (
                "artifact",
                UPDATE_ARTIFACT,
                lambda slug: {"slug": slug},
                self.artifact.slug,
                ("update_artifact", str(self.artifact.pk)),
            ),
            (
                "summary",
                SUMMARIZE,
                lambda pk: {"corpus": corpus, "document": self.ids(pk)[0]},
                self.hidden.pk,
                document,
            ),
        ):
            with self.subTest(name):
                missing = "nothing" if isinstance(key, str) else 999_999
                self.outcome(query, **variables(missing))  # Fills caches.
                answer, recorded, cost = self.outcome(query, **variables(key))
                other, nothing, same_cost = self.outcome(query, **variables(missing))
                self.assertEqual(recorded, [entry])
                self.assertEqual(nothing, [])
                self.assertEqual(answer["ok"], other["ok"])
                self.assertEqual(
                    answer["message"].replace(str(key), "#"),
                    other["message"].replace(str(missing), "#"),
                )
                self.assertEqual(cost, same_cost)

    def test_other_writes_that_name_a_hidden_row(self):
        """Most of them look for it in a way of their own."""
        by_owner = {"creator": self.owner}
        label = AnnotationLabel.objects.create(text="L", **by_owner)
        labels = LabelSet.objects.create(title="S", creator=self.reader)
        annotation = Annotation.objects.create(
            document=self.hidden, corpus=self.private, **by_owner
        )
        analyzer = Analyzer.objects.create(
            id="hidden.analyzer", task_name="hidden", **by_owner
        )
        link = DocumentRelationship.objects.create(
            source_document=self.hidden,
            target_document=self.file(self.private, self.owner),
            corpus=self.private,
            relationship_type="NOTES",
            **by_owner,
        )
        schema = Fieldset.objects.create(name="H", **by_owner)
        extract = Extract.objects.create(
            name="H", corpus=self.private, fieldset=schema, **by_owner
        )
        message = ChatMessage.objects.create(
            conversation=Conversation.objects.create(title="T", **by_owner),
            msg_type="HUMAN",
            content="x",
            **by_owner,
        )
        own = to_global_id("CorpusType", self.own.pk)
        mine = self.ids(self.mine.pk)[0]
        annotate = """mutation ($corpus: String!, $document: String!, $label: String!) {
            addDocTypeAnnotation(
                corpusId: $corpus, documentId: $document, annotationLabelId: $label
            ) { ok }
        }"""
        label_id = to_global_id("AnnotationLabelType", label.pk)
        for name, query, variables, row in (
            (
                "annotate a hidden document",
                annotate,
                {"corpus": own, "document": self.ids(self.hidden.pk)[0]},
                self.hidden,
            ),
            (
                "annotate in a hidden corpus",
                annotate,
                {
                    "corpus": to_global_id("CorpusType", self.private.pk),
                    "document": mine,
                },
                self.private,
            ),
            (
                "annotate with a hidden label",
                annotate,
                {"corpus": own, "document": mine},
                label,
            ),
            (
                "relate hidden annotations",
                """mutation ($corpus: String!, $document: String!, $label: String!,
                             $ids: [String]!) {
                    addRelationship(
                        corpusId: $corpus, documentId: $document, sourceIds: $ids,
                        targetIds: $ids, relationshipLabelId: $label
                    ) { ok }
                }""",
                {
                    "corpus": own,
                    "document": mine,
                    "label": to_global_id(
                        "AnnotationLabelType",
                        AnnotationLabel.objects.create(
                            text="R", creator=self.reader
                        ).pk,
                    ),
                    "ids": [to_global_id("AnnotationType", annotation.pk)],
                },
                annotation,
            ),
            (
                "artifact of a hidden corpus",
                """mutation ($id: ID!) {
                    createArtifact(corpusId: $id, template: "spending-beeswarm") { ok }
                }""",
                {"id": to_global_id("CorpusType", self.private.pk)},
                self.private,
            ),
            (
                "extract with a hidden schema",
                """mutation ($id: ID!) {
                    createExtract(name: "E", fieldsetId: $id) { ok }
                }""",
                {"id": to_global_id("FieldsetType", schema.pk)},
                schema,
            ),
            (
                "iterate a hidden extract",
                """mutation ($id: ID!) {
                    createExtractIteration(sourceExtractId: $id, axis: "MODEL") { ok }
                }""",
                {"id": to_global_id("ExtractType", extract.pk)},
                extract,
            ),
            (
                "run a hidden analyzer",
                """mutation ($corpus: ID!, $id: ID!) {
                    startAnalysisOnDoc(corpusId: $corpus, analyzerId: $id) { ok }
                }""",
                {"corpus": own, "id": to_global_id("AnalyzerType", analyzer.pk)},
                analyzer,
            ),
            (
                "save a hidden message",
                """mutation ($id: ID!) {
                    saveMessageToWorkspace(messageId: $id, title: "T") { ok }
                }""",
                {"id": to_global_id("MessageType", message.pk)},
                message,
            ),
            (
                "delete hidden links",
                """mutation ($ids: [String]!) {
                    deleteDocumentRelationships(documentRelationshipIds: $ids) { ok }
                }""",
                {"ids": [to_global_id("DocumentRelationshipType", link.pk)]},
                link,
            ),
            (
                "delete a hidden document that is filed",
                """mutation ($ids: [String]!) {
                    deleteMultipleDocuments(documentIdsToDelete: $ids) { ok }
                }""",
                {"ids": self.ids(self.hidden.pk)},
                self.hidden,
            ),
            (
                "take a hidden label out of a set",
                """mutation ($set: String!, $ids: [String]!) {
                    removeAnnotationLabelsFromLabelset(
                        labelsetId: $set, labelIds: $ids
                    ) { ok }
                }""",
                {"set": to_global_id("LabelSetType", labels.pk), "ids": [label_id]},
                label,
            ),
        ):
            if query is annotate:
                variables = {"label": label_id, **variables}
            with self.subTest(name):
                AuditEvent.objects.filter(action=WRITE_REFUSED).delete()
                self.attempt(query, **variables)
                kind = row._meta.model_name
                self.assertEqual(
                    [entry[1:] for entry in self.refusals()],
                    [(f"read_{kind}", kind, str(row.pk))],
                )

    def test_an_upload_into_a_hidden_folder(self):
        refusals = Refusals()
        with refusals.collecting():
            result = import_document_for_user(
                user=self.reader,
                file_bytes=b"text",
                filename="a.txt",
                title="A",
                description="",
                add_to_corpus_id=str(self.own.pk),
                add_to_folder_id=str(self.folder.pk),
            )
        refusals.store()
        self.assertEqual(result.error, "Folder not found in the specified corpus")
        self.assertEqual(
            [row[1:] for row in self.refusals()],
            [("read_corpusfolder", "corpusfolder", str(self.folder.pk))],
        )

    def test_a_script_looks_them_up_together(self):
        """Nothing collects for it, so they are stored at once."""
        costs = []
        for number in (1, 20):
            with CaptureQueriesContext(connection) as queries:
                log_unseen(self.reader, Document, range(500_000, 500_000 + number))
            costs.append(len(queries))
        self.assertEqual(*costs)

    def test_the_rest_of_a_batch_is_carried_out(self):
        loose = Document.objects.create(title="Loose", creator=self.reader)
        corpus = to_global_id("CorpusType", self.own.pk)
        answer, recorded, _ = self.outcome(
            LINK, corpus=corpus, ids=self.ids(loose.pk, self.hidden.pk, 999_999)
        )
        self.assertEqual(answer["message"], "Successfully added 1 document(s)")
        self.assertEqual(recorded, [("read_document", str(self.hidden.pk))])

    def test_a_document_of_their_own_in_the_wrong_place_was_not_refused(self):
        loose = Document.objects.create(title="Loose", creator=self.reader)
        corpus = to_global_id("CorpusType", self.own.pk)
        extract = to_global_id("ExtractType", self.extract.pk)
        for query, variables in (
            (REMOVE, {"corpus": corpus}),
            (MOVE, {"corpus": corpus}),
            (ADD_TO_EXTRACT, {"extract": extract}),
            (REMOVE_FROM_EXTRACT, {"extract": extract}),
        ):
            with self.subTest(query.split("(")[2].split()[-1]):
                recorded = self.outcome(query, ids=self.ids(loose.pk), **variables)[1]
                self.assertEqual(recorded, [])

    def test_a_summary_in_a_hidden_corpus_names_the_corpus(self):
        _, recorded, _ = self.outcome(
            SUMMARIZE,
            corpus=to_global_id("CorpusType", self.private.pk),
            document=self.ids(self.mine.pk)[0],
        )
        self.assertEqual(recorded, [("read_corpus", str(self.private.pk))])

    def test_a_group_gets_no_hidden_member_by_a_change_either(self):
        created = execute_as(
            self.reader,
            CREATE_GROUP.replace("{ ok message }", "{ corpusGroup { id } }"),
            ids=[],
        )
        change = """mutation ($group: ID!, $ids: [ID]!) {
            updateCorpusGroup(corpusGroupId: $group, corpusIds: $ids) { ok message }
        }"""
        answer, recorded, _ = self.outcome(
            change,
            group=created["createCorpusGroup"]["corpusGroup"]["id"],
            ids=[to_global_id("CorpusType", self.private.pk)],
        )
        self.assertFalse(answer["ok"])
        self.assertEqual(recorded, [("read_corpus", str(self.private.pk))])

    def test_an_artifact_that_they_can_see_but_not_change(self):
        set_permissions_for_obj_to_user(self.reader, self.private, [P.READ])
        _, recorded, _ = self.outcome(UPDATE_ARTIFACT, slug=self.artifact.slug)
        self.assertEqual(recorded, [("update_artifact", str(self.artifact.pk))])


class ReadThroughACorpusTests(test_refused_writes.RefusalCase):
    """READ on a corpus covers its documents. Changing one takes a grant of its own."""

    document: ClassVar[Document]
    own: ClassVar[Corpus]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.document = RefusedReferencesTests.file(cls.corpus, cls.owner)
        cls.own = Corpus.objects.create(title="Own", creator=cls.reader)

    def mutations(self):
        """(query, variables, the verb that it takes on the document)"""
        corpus = to_global_id("CorpusType", self.corpus.pk)
        document = to_global_id("DocumentType", self.document.pk)
        both = {"corpus": corpus, "document": document}
        fieldset = Fieldset.objects.create(name="S", creator=self.reader)
        return (
            (
                'mutation ($id: String!) { updateDocument(id: $id, title: "x") { ok } }',
                {"id": document},
                "update",
            ),
            (
                "mutation ($id: String!) { deleteDocument(id: $id) { ok } }",
                {"id": document},
                "remove",
            ),
            (
                """mutation ($corpus: String!, $document: String!) {
                    createThread(
                        corpusId: $corpus, documentId: $document, title: "T",
                        initialMessage: "x"
                    ) { ok }
                }""",
                both,
                "comment",
            ),
            (
                """mutation ($id: String!) {
                    retryDocumentProcessing(documentId: $id) { ok }
                }""",
                {"id": document},
                "update",
            ),
            (
                """mutation ($corpus: String!, $document: String!) {
                    restoreDeletedDocument(
                        corpusId: $corpus, documentId: $document
                    ) { ok }
                }""",
                both,
                "update",
            ),
            (
                """mutation ($corpus: String!, $document: String!) {
                    permanentlyDeleteDocument(
                        corpusId: $corpus, documentId: $document
                    ) { ok }
                }""",
                both,
                "remove",
            ),
            (
                """mutation ($id: ID!, $fieldset: ID!) {
                    startExtractForDoc(documentId: $id, fieldsetId: $fieldset) { ok }
                }""",
                {"id": document, "fieldset": to_global_id("FieldsetType", fieldset.pk)},
                "create",
            ),
        )

    def test_the_record_says_what_they_were_refused(self):
        pk = str(self.document.pk)
        for query, variables, verb in self.mutations():
            with self.subTest(query.split("{")[1].split("(")[0].strip()):
                self.assertEqual(
                    self.refused(query, **variables),
                    [(f"{verb}_document", "document", pk)],
                )

    def test_behind_a_wall_they_cannot_even_read_it(self):
        barriers.screen("Conflict", parties=[self.reader], objects=[self.document])
        entry = ("read_document", "document", str(self.document.pk))
        with override_settings(WALLS_ENFORCE_WALLS=True):
            for query, variables, _ in self.mutations():
                with self.subTest(query.split("{")[1].split("(")[0].strip()):
                    self.assertEqual(self.refused(query, **variables), [entry])

    def test_an_editor_of_the_corpus_starts_an_action_they_only_see(self):
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.CRUD])
        action = CorpusAction.objects.create(
            name="A",
            corpus=self.corpus,
            fieldset=Fieldset.objects.create(name="S", creator=self.owner),
            trigger="add_document",
            creator=self.owner,
        )
        recorded = self.refused(
            """mutation ($id: ID!) {
                startCorpusActionBatchRun(corpusActionId: $id) { ok }
            }""",
            id=to_global_id("CorpusActionType", action.pk),
        )
        self.assertEqual(
            recorded, [("update_corpusaction", "corpusaction", str(action.pk))]
        )

    def test_who_may_change_the_corpus_and_restores_a_version(self):
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ, P.UPDATE])
        query = """mutation ($corpus: String!, $document: String!) {
            restoreDocumentToVersion(corpusId: $corpus, documentId: $document) { ok }
        }"""
        recorded = self.refused(
            query,
            corpus=to_global_id("CorpusType", self.corpus.pk),
            document=to_global_id("DocumentType", self.document.pk),
        )
        self.assertEqual(
            recorded, [("update_document", "document", str(self.document.pk))]
        )

    def test_nor_once_it_has_left_the_corpus(self):
        self.corpus.remove_document(document=self.document, user=self.owner)
        query, variables, _ = self.mutations()[0]
        self.assertEqual(
            self.refused(query, **variables),
            [("read_document", "document", str(self.document.pk))],
        )

    def test_what_a_batch_leaves_out(self):
        """A copy, and the results of an extract, take READ on the document itself."""
        extract = Extract.objects.create(
            name="E",
            corpus=self.corpus,
            fieldset=Fieldset.objects.create(name="S", creator=self.reader),
            creator=self.reader,
        )
        extract.documents.add(self.document)
        empty = Extract.objects.create(
            name="E", corpus=self.corpus, fieldset=extract.fieldset, creator=self.reader
        )
        ids = [to_global_id("DocumentType", self.document.pk)]
        entry = ("create_document", "document", str(self.document.pk))
        for query, variables, expected in (
            (LINK, {"corpus": to_global_id("CorpusType", self.own.pk)}, [entry]),
            (
                ADD_TO_EXTRACT,
                {"extract": to_global_id("ExtractType", extract.pk)},
                [entry],
            ),
            (
                REMOVE_FROM_EXTRACT,
                {"extract": to_global_id("ExtractType", extract.pk)},
                [("update_document", "document", str(self.document.pk))],
            ),
            # It is not there to be removed, whoever asks.
            (
                REMOVE_FROM_EXTRACT,
                {"extract": to_global_id("ExtractType", empty.pk)},
                [],
            ),
            (REMOVE, {"corpus": to_global_id("CorpusType", self.own.pk)}, []),
        ):
            with self.subTest(query.split("{")[1].split("(")[0].strip()):
                AuditEvent.objects.filter(action=WRITE_REFUSED).delete()
                self.assertTrue(self.attempt(query, ids=ids, **variables))
                self.assertEqual([row[1:] for row in self.refusals()], expected)

    def test_a_query_leaves_nothing(self):
        refusals = Refusals()
        query = "query ($id: ID!) { document(id: $id) { title } }"
        with refusals.collecting():
            execute_as(
                self.reader, query, id=to_global_id("DocumentType", self.document.pk)
            )
        refusals.store()
        self.assertEqual(self.refusals(), [])


class ManyRefusalsTests(test_refused_writes.RefusalCase):
    def test_harmless_refusals_do_not_crowd_out_what_is_hidden(self):
        """However it was refused: at hand, by a lookup for a change, or by READ."""
        private = Corpus.objects.create(title="Private", creator=self.owner)
        hidden = [RefusedReferencesTests.file(private, self.owner) for _ in range(2)]
        shared = Corpus.objects.bulk_create(
            Corpus(
                title=f"C{number}",
                slug=f"c{number}",
                creator=self.owner,
                is_public=True,
            )
            for number in range(MAX_REFUSALS_AT_ONCE)
        )
        refusals = Refusals()
        with refusals.collecting():
            for corpus in shared:
                BaseService.require_permission(corpus, self.reader, P.UPDATE)
            log_denial(self.reader, Corpus, P.CREATE)
            BaseService.require_permission(private, self.reader, P.UPDATE)
            BaseService.get_or_none(Document, hidden[0].pk, self.reader, P.DELETE)
            log_unseen(self.reader, Document, [hidden[1].pk])
        with self.assertLogs(test_refused_writes.LOGGER, "WARNING") as logs:
            refusals.store()
        self.assertIn("4 more", logs.output[0])
        stored = [row[1:] for row in self.refusals()]
        self.assertEqual(len(stored), MAX_REFUSALS_AT_ONCE)
        self.assertEqual(
            stored[:3],
            [
                ("update_corpus", "corpus", str(private.pk)),
                ("remove_document", "document", str(hidden[0].pk)),
                ("read_document", "document", str(hidden[1].pk)),
            ],
        )
        # The others stay in the order in which they came.
        self.assertEqual(
            [row[2] for row in stored[3:]],
            [str(corpus.pk) for corpus in shared[: MAX_REFUSALS_AT_ONCE - 3]],
        )
