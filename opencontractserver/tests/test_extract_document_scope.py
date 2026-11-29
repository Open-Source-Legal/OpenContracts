"""Every path that adds documents to an extract admits only what a cell accepts.

The cell worker (``extracts/services/cell_document.py::authorized_corpus``)
refuses a document its creator cannot read, or one outside the extract's
corpus. These tests pin that the write paths apply the same scope through
``ExtractService.filter_documents_in_scope`` instead of storing rows that
can only fail.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.files import base_64_encode_bytes
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class _Context:
    def __init__(self, user):
        self.user = user


def _gid(type_name, obj):
    return to_global_id(type_name, obj.pk)


class ExtractDocumentScopeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="scope-owner")
        colleague = User.objects.create_user(username="scope-colleague")
        self.graphql = Client(schema, context_value=_Context(self.owner))
        self.corpus = Corpus.objects.create(title="Scoped corpus", creator=self.owner)
        self.readable, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Readable", creator=self.owner),
            user=self.owner,
        )
        # In the corpus, so corpus-as-gate would admit it, but private to its
        # creator: the cell worker refuses it for the owner.
        self.private, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Private", creator=colleague),
            user=colleague,
        )
        self.outside = Document.objects.create(title="Outside", creator=self.owner)
        self.fieldset = Fieldset.objects.create(name="Scope", creator=self.owner)
        Column.objects.create(
            name="Party",
            query="Who signs?",
            output_type="str",
            fieldset=self.fieldset,
            creator=self.owner,
        )
        set_permissions_for_obj_to_user(
            self.owner, self.fieldset, [PermissionTypes.CRUD]
        )
        self.assertTrue(self.corpus.user_can(self.owner, PermissionTypes.READ))
        self.assertFalse(self.private.user_can(self.owner, PermissionTypes.READ))

    def corpus_extract(self, **kwargs):
        extract = Extract.objects.create(
            name="Scoped",
            corpus=self.corpus,
            fieldset=self.fieldset,
            creator=self.owner,
            **kwargs,
        )
        set_permissions_for_obj_to_user(self.owner, extract, [PermissionTypes.CRUD])
        return extract

    def execute(self, query, **variables):
        result = self.graphql.execute(query, variables=variables)
        self.assertIsNone(result.get("errors"), result.get("errors"))
        return result["data"]

    def test_service_admits_readable_corpus_members_only(self):
        documents = Document.objects.filter(
            pk__in=[self.readable.pk, self.private.pk, self.outside.pk]
        )
        self.assertEqual(
            set(
                ExtractService.filter_documents_in_scope(
                    self.owner, self.corpus, documents
                )
            ),
            {self.readable},
        )
        self.assertEqual(
            set(ExtractService.filter_documents_in_scope(self.owner, None, documents)),
            {self.readable, self.outside},
        )

    def test_create_extract_skips_documents_the_creator_cannot_read(self):
        data = self.execute(
            """mutation($corpus: ID!, $fieldset: ID!) {
                createExtract(name: "Scoped", corpusId: $corpus, fieldsetId: $fieldset) {
                    ok obj { id }
                }
            }""",
            corpus=_gid("CorpusType", self.corpus),
            fieldset=_gid("FieldsetType", self.fieldset),
        )
        self.assertTrue(data["createExtract"]["ok"])
        extract = Extract.objects.get(name="Scoped")
        self.assertEqual(set(extract.documents.all()), {self.readable})

    def test_add_documents_skips_out_of_scope_documents_and_says_so(self):
        extract = self.corpus_extract()
        data = self.execute(
            """mutation($extract: ID!, $docs: [ID]!) {
                addDocsToExtract(extractId: $extract, documentIds: $docs) {
                    ok message objs { id }
                }
            }""",
            extract=_gid("ExtractType", extract),
            docs=[
                _gid("DocumentType", self.readable),
                _gid("DocumentType", self.outside),
            ],
        )["addDocsToExtract"]
        self.assertTrue(data["ok"])
        self.assertIn("skipped 1", data["message"])
        self.assertEqual(
            [obj["id"] for obj in data["objs"]], [_gid("DocumentType", self.readable)]
        )
        self.assertEqual(set(extract.documents.all()), {self.readable})

    def test_start_extract_for_doc_rejects_document_outside_corpus(self):
        before = Extract.objects.count()
        with patch("config.graphql.extract_mutations.run_extract"):
            data = self.execute(
                """mutation($doc: ID!, $fieldset: ID!, $corpus: ID) {
                    startExtractForDoc(documentId: $doc, fieldsetId: $fieldset, corpusId: $corpus) {
                        ok message
                    }
                }""",
                doc=_gid("DocumentType", self.outside),
                fieldset=_gid("FieldsetType", self.fieldset),
                corpus=_gid("CorpusType", self.corpus),
            )["startExtractForDoc"]
        self.assertFalse(data["ok"])
        self.assertEqual(data["message"], "Resource not found")
        self.assertEqual(Extract.objects.count(), before)

    def test_upload_cannot_join_an_extract_on_another_corpus(self):
        extract = self.corpus_extract()
        with self.captureOnCommitCallbacks(execute=True):
            data = self.execute(
                """mutation($file: String!, $extract: ID) {
                    uploadDocument(
                        base64FileString: $file, filename: "new.txt", title: "New",
                        description: "", customMeta: {}, makePublic: false,
                        addToExtractId: $extract
                    ) { ok message }
                }""",
                file=base_64_encode_bytes(b"Uploaded outside the corpus."),
                extract=_gid("ExtractType", extract),
            )["uploadDocument"]
        self.assertTrue(data["ok"])
        self.assertIn("not in the extract's corpus", data["message"])
        self.assertFalse(extract.documents.exists())

    def test_update_extract_refuses_a_corpus_its_documents_are_not_in(self):
        extract = Extract.objects.create(
            name="Corpus-less", fieldset=self.fieldset, creator=self.owner
        )
        set_permissions_for_obj_to_user(self.owner, extract, [PermissionTypes.CRUD])
        extract.documents.add(self.readable, self.outside)
        data = self.execute(
            """mutation($id: ID!, $corpus: ID) {
                updateExtract(id: $id, corpusId: $corpus) { ok message }
            }""",
            id=_gid("ExtractType", extract),
            corpus=_gid("CorpusType", self.corpus),
        )["updateExtract"]
        self.assertFalse(data["ok"])
        extract.refresh_from_db()
        self.assertIsNone(extract.corpus_id)

    def test_iteration_keeps_only_documents_in_scope(self):
        source = self.corpus_extract()
        # As the pre-fix corpus-as-gate CreateExtract would have stored them.
        source.documents.add(self.readable, self.private)
        data = self.execute(
            """mutation($source: ID!) {
                createExtractIteration(sourceExtractId: $source, axis: "MODEL") {
                    ok message obj { id }
                }
            }""",
            source=_gid("ExtractType", source),
        )["createExtractIteration"]
        self.assertTrue(data["ok"], data["message"])
        iteration = Extract.objects.get(parent_extract=source)
        self.assertEqual(set(iteration.documents.all()), {self.readable})

    def test_agent_start_extract_skips_documents_the_user_cannot_read(self):
        from opencontractserver.llms.tools.core_tools.extracts_and_analyzers import (
            start_extract,
        )

        set_permissions_for_obj_to_user(self.owner, self.corpus, [PermissionTypes.CRUD])
        with patch(
            "opencontractserver.llms.tools.core_tools.extracts_and_analyzers."
            "run_extract"
        ):
            result = start_extract(
                corpus_id=self.corpus.pk,
                fieldset_id=self.fieldset.pk,
                user_id=self.owner.pk,
            )
        extract = Extract.objects.get(pk=result["extract_id"])
        self.assertEqual(set(extract.documents.all()), {self.readable})
