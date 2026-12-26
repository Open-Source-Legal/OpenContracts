"""Asking who may read documents does not decide what is loaded with them."""

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.tests.helpers import execute_as
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id


class DocumentLoadingTests(TestCase):
    owner: User
    corpus: Corpus

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner")
        cls.corpus = Corpus.objects.create(title="Leases", creator=cls.owner)
        kinds = {
            kind: AnnotationLabel.objects.create(
                text=text, label_type=kind, creator=cls.owner
            )
            for kind, text in ((DOC_TYPE_LABEL, "Lease"), (TOKEN_LABEL, "Clause"))
        }
        for title in ("Office", "Warehouse", "Shop"):
            document, _, _ = cls.corpus.add_document(
                Document.objects.create(title=title, creator=cls.owner), user=cls.owner
            )
            for kind, label in kinds.items():
                Annotation.objects.create(
                    document=document,
                    corpus=cls.corpus,
                    annotation_label=label,
                    raw_text=f"{title} {kind}",
                    creator=cls.owner,
                )

    def listed(self, fields, lists="documents"):
        """The documents of the corpus, from the page of all documents or its own."""
        corpus = to_global_id("CorpusType", self.corpus.pk)
        documents = f"edges {{ node {{ title {fields} }} }}"
        if lists == "documents":
            query = f'{{ documents(inCorpusWithId: "{corpus}") {{ {documents} }} }}'
            data = execute_as(self.owner, query)
        else:
            query = f'{{ corpus(id: "{corpus}") {{ documents {{ {documents} }} }} }}'
            data = execute_as(self.owner, query)["corpus"]
        return [edge["node"] for edge in data["documents"]["edges"]]

    def test_badges_do_not_hide_the_other_annotations(self):
        fields = (
            "docTypeLabels { text } "
            "docAnnotations(first: 5) { edges { node { rawText } } }"
        )
        for lists in ("documents", "corpus"):
            with self.subTest(lists=lists):
                rows = self.listed(fields, lists)
                self.assertEqual(len(rows), 3)
                for row in rows:
                    self.assertEqual(row["docTypeLabels"], [{"text": "Lease"}])
                    self.assertEqual(
                        [e["node"]["rawText"] for e in row["docAnnotations"]["edges"]],
                        [f"{row['title']} {k}" for k in (DOC_TYPE_LABEL, TOKEN_LABEL)],
                    )

    def test_a_list_of_titles_loads_no_annotations(self):
        for lists in ("documents", "corpus"):
            with self.subTest(lists=lists):
                with CaptureQueriesContext(connection) as asked:
                    self.assertEqual(len(self.listed("", lists)), 3)
                tables = " ".join(q["sql"] for q in asked)
                for table in ("annotations_annotation", "annotations_note"):
                    self.assertNotIn(f'FROM "{table}"', tables)

    def test_badges_take_one_query_for_all_documents(self):
        for lists in ("documents", "corpus"):
            with self.subTest(lists=lists):
                with CaptureQueriesContext(connection) as asked:
                    rows = self.listed("docTypeLabels { text }", lists)
                self.assertEqual(
                    {r["docTypeLabels"][0]["text"] for r in rows}, {"Lease"}
                )
                self.assertEqual(
                    sum('FROM "annotations_annotation"' in q["sql"] for q in asked), 1
                )
