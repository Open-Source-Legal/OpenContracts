"""The JSON types come from ``contract-data-model``, and the server writes them.

``opencontractserver/types/`` re-exports the package (its seam, see
``opencontractserver/shared/package_boundary_audit.py``). The first class pins
that re-export, and the second that Doc Chipper, which produces the parsed
documents the server stores, takes its types from the same package. The others
run the server's own writers (a parser, a document export, a corpus export
archive) and check what they produce against the package's JSON Schema, so a
writer and the shared types cannot drift apart.
"""

from __future__ import annotations

import json
import zipfile
from typing import Any

import contract_data_model
from contract_data_model.schema import exported_types
from contract_data_model.validation import validate_archive, violations
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
from typing_extensions import is_typeddict

from opencontractserver.analyzer.models import Analyzer, GremlinEngine
from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    RELATIONSHIP_LABEL,
    SPAN_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import Document
from opencontractserver.pipeline.parsers.oc_text_parser import TxtParser
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tests.fixtures import (
    SAMPLE_PAWLS_FILE_ONE_PATH,
    SAMPLE_PDF_FILE_ONE_PATH,
    SAMPLE_TXT_FILE_ONE_PATH,
)
from opencontractserver.types import dicts, enums
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.analyzer import install_labels_for_analyzer
from opencontractserver.utils.etl import build_document_export, build_label_lookups
from opencontractserver.utils.import_v2 import import_conversations
from opencontractserver.utils.packaging import (
    unpack_corpus_from_export,
    unpack_label_set_from_export,
)
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

SERVER_ENUMS = (
    "AnnotationFilterMode",
    "ExportType",
    "JobStatus",
    "OpenContractsEnum",
    "PermissionTypes",
)


def _describe(found: list[Any]) -> str:
    return "\n" + "\n".join(str(violation) for violation in found[:20])


class ReExportTests(SimpleTestCase):
    def test_every_shared_typeddict_is_reexported_as_the_same_object(self) -> None:
        shared = {
            name: value
            for name, value in exported_types().items()
            if is_typeddict(value)
        }

        self.assertEqual(set(dicts.__all__), set(shared))
        for name, value in shared.items():
            with self.subTest(type=name):
                self.assertIs(getattr(dicts, name), value)

    def test_the_wire_enums_are_the_package_enums(self) -> None:
        self.assertIs(enums.LabelType, contract_data_model.LabelType)
        self.assertIs(enums.ContentModality, contract_data_model.ContentModality)

    def test_the_server_enums_are_still_declared_by_the_server(self) -> None:
        for name in SERVER_ENUMS:
            with self.subTest(enum=name):
                self.assertEqual(getattr(enums, name).__module__, enums.__name__)
                self.assertFalse(hasattr(contract_data_model, name))

    def test_enums_all_lists_both_kinds(self) -> None:
        self.assertEqual(
            set(enums.__all__), {*SERVER_ENUMS, "LabelType", "ContentModality"}
        )

    def test_a_label_type_from_the_package_matches_the_model_constants(self) -> None:
        """Model code compares the stored string with these members."""
        self.assertEqual(enums.LabelType.TOKEN_LABEL, TOKEN_LABEL)
        self.assertEqual(enums.LabelType.SPAN_LABEL, SPAN_LABEL)
        self.assertEqual(enums.LabelType.DOC_TYPE_LABEL, DOC_TYPE_LABEL)
        self.assertEqual(enums.LabelType.RELATIONSHIP_LABEL, RELATIONSHIP_LABEL)


class DocChipperSharedTypeTests(SimpleTestCase):
    """The pinned Doc Chipper describes a parsed document with these types.

    Until 0.4.0 it declared a copy of its own, which a parity test compared
    key by key. A pin that went back to a copy would fail here.
    """

    def test_doc_chipper_reexports_the_same_typeddicts(self) -> None:
        from doc_chipper.types import dicts as chipper_dicts

        chipper_types = {
            name: value
            for name, value in vars(chipper_dicts).items()
            if is_typeddict(value)
        }

        self.assertIn("OpenContractDocExport", chipper_types)
        self.assertLessEqual(set(chipper_types), set(dicts.__all__))
        for name, value in chipper_types.items():
            with self.subTest(type=name):
                self.assertIs(value, getattr(dicts, name))

    def test_doc_chipper_reexports_the_same_wire_enums(self) -> None:
        from doc_chipper.types import enums as chipper_enums

        self.assertIs(chipper_enums.LabelType, enums.LabelType)
        self.assertIs(chipper_enums.ContentModality, enums.ContentModality)


class ParserOutputTests(TestCase):
    def test_the_text_parser_writes_a_document_export(self) -> None:
        user = User.objects.create_user(username="parser-user", password="12345678")
        document = Document.objects.create(
            creator=user,
            title="Sample text",
            description="Sample text file",
            custom_meta={},
            txt_extract_file=ContentFile(
                SAMPLE_TXT_FILE_ONE_PATH.read_bytes(), name="sample.txt"
            ),
            file_type="text/plain",
            backend_lock=True,
        )
        set_permissions_for_obj_to_user(user, document, [PermissionTypes.CRUD])

        export = TxtParser().parse_document(
            user_id=user.id, doc_id=document.id, chunkers=[{"name": "paragraph"}]
        )

        assert export is not None
        self.assertGreater(len(export["labelled_text"]), 0)
        found = violations(json.loads(json.dumps(export)), "OpenContractDocExport")
        self.assertEqual(found, [], _describe(found))


class ExportTests(TestCase):
    """A corpus holding a PDF with token annotations and a text file with spans."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="exporter", password="12345678")
        self.label_set = LabelSet.objects.create(
            title="Agreement labels", description="Labels", creator=self.user
        )
        self.token_label = AnnotationLabel.objects.create(
            text="Party",
            description="A party to the agreement",
            label_type=TOKEN_LABEL,
            creator=self.user,
        )
        self.span_label = AnnotationLabel.objects.create(
            text="Clause", label_type=SPAN_LABEL, creator=self.user
        )
        self.doc_label = AnnotationLabel.objects.create(
            text="Contract", label_type=DOC_TYPE_LABEL, creator=self.user
        )
        self.relationship_label = AnnotationLabel.objects.create(
            text="Refers to", label_type=RELATIONSHIP_LABEL, creator=self.user
        )
        self.label_set.annotation_labels.add(
            self.token_label, self.span_label, self.doc_label, self.relationship_label
        )
        self.corpus = Corpus.objects.create(
            title="Supplier agreements",
            description="Agreements with suppliers",
            label_set=self.label_set,
            creator=self.user,
            document_agent_instructions="Answer from the document only.",
            allow_comments=True,
        )
        set_permissions_for_obj_to_user(self.user, self.corpus, [PermissionTypes.ALL])
        folder = CorpusFolder.objects.create(
            name="Signed", corpus=self.corpus, creator=self.user
        )

        pdf = Document.objects.create(
            title="Development agreement",
            description="A development agreement",
            creator=self.user,
            file_type="application/pdf",
            page_count=1,
            pdf_file=ContentFile(
                SAMPLE_PDF_FILE_ONE_PATH.read_bytes(), name="agreement.pdf"
            ),
            txt_extract_file=ContentFile(
                SAMPLE_TXT_FILE_ONE_PATH.read_bytes(), name="agreement.txt"
            ),
            pawls_parse_file=ContentFile(
                SAMPLE_PAWLS_FILE_ONE_PATH.read_bytes(), name="agreement.pawls"
            ),
        )
        self.pdf, _, _ = self.corpus.add_document(
            document=pdf, user=self.user, folder=folder
        )
        text = Document.objects.create(
            title="Side letter",
            description="A side letter",
            creator=self.user,
            file_type="text/plain",
            page_count=1,
            txt_extract_file=ContentFile(
                b"Side letter.\n\nThe Term is extended.", name="letter.txt"
            ),
        )
        self.text, _, _ = self.corpus.add_document(document=text, user=self.user)

        first_page = json.loads(SAMPLE_PAWLS_FILE_ONE_PATH.read_text())[0]
        tokens = first_page["tokens"][:3]
        party = Annotation.objects.create(
            document=self.pdf,
            corpus=self.corpus,
            annotation_label=self.token_label,
            annotation_type=TOKEN_LABEL,
            raw_text=" ".join(token["text"] for token in tokens),
            page=0,
            json={
                "0": {
                    "bounds": {
                        "top": min(t["y"] for t in tokens),
                        "bottom": max(t["y"] + t["height"] for t in tokens),
                        "left": min(t["x"] for t in tokens),
                        "right": max(t["x"] + t["width"] for t in tokens),
                    },
                    "tokensJsons": [
                        {"pageIndex": 0, "tokenIndex": index} for index in range(3)
                    ],
                    "rawText": " ".join(token["text"] for token in tokens),
                }
            },
            creator=self.user,
        )
        Annotation.objects.create(
            document=self.pdf,
            corpus=self.corpus,
            annotation_label=self.doc_label,
            annotation_type=DOC_TYPE_LABEL,
            raw_text="",
            page=0,
            json={},
            creator=self.user,
        )
        clause = Annotation.objects.create(
            document=self.text,
            corpus=self.corpus,
            annotation_label=self.span_label,
            annotation_type=SPAN_LABEL,
            raw_text="The Term is extended.",
            page=1,
            json={"start": 14, "end": 35, "text": "The Term is extended."},
            link_url="https://example.com/term",
            creator=self.user,
        )
        relationship = Relationship.objects.create(
            relationship_label=self.relationship_label,
            corpus=self.corpus,
            document=self.text,
            creator=self.user,
        )
        relationship.source_annotations.add(clause)
        relationship.target_annotations.add(party)

    def _document_export(self, document: Document) -> dict[str, Any]:
        _name, _file, export, _text_labels, _doc_labels = build_document_export(
            user=self.user,
            label_lookups=build_label_lookups(user=self.user, corpus_id=self.corpus.id),
            doc_id=document.id,
            corpus_id=self.corpus.id,
        )
        assert export is not None
        return json.loads(json.dumps(export))

    def test_a_pdf_document_export_matches_the_shared_type(self) -> None:
        export = self._document_export(self.pdf)

        self.assertEqual(export["doc_labels"], ["Contract"])
        self.assertEqual(len(export["labelled_text"]), 1)
        self.assertGreater(len(export["pawls_file_content"][0]["tokens"]), 0)
        found = violations(export, "OpenContractDocExport")
        self.assertEqual(found, [], _describe(found))

    def test_a_text_document_export_matches_the_shared_type(self) -> None:
        export = self._document_export(self.text)

        (clause,) = export["labelled_text"]
        self.assertEqual(clause["annotation_json"]["start"], 14)
        self.assertEqual(clause["link_url"], "https://example.com/term")
        found = violations(export, "OpenContractDocExport")
        self.assertEqual(found, [], _describe(found))

    def _archive(self) -> dict[str, Any]:
        with build_corpus_v2_zip(
            corpus_pk=self.corpus.id,
            user_for_visibility=self.user,
            include_conversations=True,
            include_action_trail=True,
        ) as archive:
            with zipfile.ZipFile(archive) as zipped:
                data: dict[str, Any] = json.loads(zipped.read("data.json"))
        return data

    def test_a_corpus_archive_matches_the_shared_v3_type(self) -> None:
        data = self._archive()

        self.assertEqual(data["version"], "3.0")
        self.assertEqual(len(data["annotated_docs"]), 2)
        self.assertEqual([folder["name"] for folder in data["folders"]], ["Signed"])
        self.assertEqual(len(data["relationships"]), 1)
        validate_archive(data, expected_version="3.0", check_relationships=True)
        self.assertEqual(data["relationships"][0]["relationshipLabel"], "Refers to")
        refs = {
            row["annotationLabel"]
            for doc in data["annotated_docs"].values()
            for row in doc["labelled_text"]
        }
        self.assertEqual(refs, {str(self.token_label.pk), str(self.span_label.pk)})
        self.assertEqual(
            {data["text_labels"][ref]["text"] for ref in refs}, {"Party", "Clause"}
        )

    def test_thread_round_trip_preserves_document_and_reply_links(self) -> None:
        self.pdf.update_pdf_hash()
        self.assertTrue(self.pdf.pdf_file_hash)
        thread = Conversation.objects.create(
            title="Question",
            creator=self.user,
            chat_with_document=self.pdf,
            conversation_type="thread",
            chat_with_corpus=self.corpus,
        )
        question = ChatMessage.objects.create(
            conversation=thread,
            creator=self.user,
            content="How long?",
            msg_type="HUMAN",
        )
        ChatMessage.objects.create(
            conversation=thread,
            creator=self.user,
            content="One year.",
            msg_type="LLM",
            parent_message=question,
            data={"source": "term"},
        )
        data = self._archive()
        validate_archive(data, expected_version="3.0", check_relationships=True)
        (conversation,) = data["conversations"]
        self.assertEqual(
            conversation["chat_with_document_hash"], self.pdf.pdf_file_hash
        )
        parent, child = data["messages"]
        self.assertEqual(child["parent_message_id"], parent["id"])
        self.assertEqual(
            (child["msg_type"], child["message_type"], child["role"]),
            ("LLM", "LLM", "assistant"),
        )
        # A shared-type producer can send only message_type. Older native
        # exports use only msg_type. Both must keep their original authorship.
        del child["msg_type"]
        del parent["message_type"]
        target = Corpus.objects.create(title="Imported", creator=self.user)
        import_conversations(
            data["conversations"],
            data["messages"],
            data["message_votes"],
            target,
            self.user,
            {self.pdf.pdf_file_hash: self.pdf},
        )
        reply = ChatMessage.objects.get(
            conversation__chat_with_corpus=target, content="One year."
        )
        self.assertEqual(reply.conversation.chat_with_document_id, self.pdf.pk)
        self.assertEqual(reply.msg_type, "LLM")
        self.assertEqual(reply.data, {"source": "term"})
        assert reply.parent_message is not None
        self.assertEqual(reply.parent_message.msg_type, "HUMAN")
        self.assertEqual(reply.parent_message.content, "How long?")

    def test_offset_only_document_and_structural_spans(self) -> None:
        span = {"start": 14, "end": 35}
        clause = Annotation.objects.get(
            document=self.text, annotation_label=self.span_label
        )
        clause.json = span
        clause.save(update_fields=["json"])
        shared = StructuralAnnotationSet.objects.create(
            content_hash="side-letter",
            parser_name="text",
            parser_version="1",
            page_count=1,
            token_count=0,
            creator=self.user,
            txt_extract_file=ContentFile(b"Heading and body", name="structure.txt"),
        )
        self.text.structural_annotation_set = shared
        self.text.save(update_fields=["structural_annotation_set"])
        heading = Annotation.objects.create(
            structural_set=shared,
            annotation_label=self.span_label,
            structural=True,
            annotation_type=SPAN_LABEL,
            raw_text="Heading",
            page=1,
            json={"start": 0, "end": 16},
            creator=self.user,
        )
        data = self._archive()
        validate_archive(data, expected_version="3.0", check_relationships=True)
        document = next(
            d
            for d in data["annotated_docs"].values()
            if d.get("structural_set_hash") == shared.content_hash
        )
        (annotation,) = document["labelled_text"]
        self.assertEqual(annotation["annotation_json"]["text"], "The Term is extended.")
        (structure,) = data["structural_annotation_sets"][shared.content_hash][
            "structural_annotations"
        ]
        self.assertEqual(structure["annotationLabel"], "Clause")
        self.assertEqual(structure["annotation_json"]["text"], "Heading and body")
        clause.refresh_from_db()
        heading.refresh_from_db()
        self.assertEqual(clause.json, span)
        self.assertNotIn("text", heading.json)


_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8A"
    "AAAASUVORK5CYII="
)


class NullIconNameTests(TestCase):
    """``OpenContractsLabelSetType.icon_name`` may be null.

    PlasmaPDF declared it so, and analyzers built on it suggest label sets
    with ``icon_data`` and ``icon_name`` both null. The importers take that
    as "no icon".
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="icon-user", password="12345678")
        gremlin = GremlinEngine.objects.create(
            url="http://icon-gremlin.test", creator=self.user
        )
        self.analyzer = Analyzer.objects.create(
            id="icon.analyzer",
            description="Suggests a label set",
            host_gremlin=gremlin,
            creator=self.user,
            manifest={},
        )

    def _label_set(self, icon_data: str | None) -> dicts.OpenContractsLabelSetType:
        label_set: dicts.OpenContractsLabelSetType = {
            "id": "suggested",
            "title": "Suggested labels",
            "description": "Labels the analyzer applies",
            "icon_data": icon_data,
            "icon_name": None,
            "creator": "analyzer@example.com",
        }
        self.assertEqual(violations(label_set, "OpenContractsLabelSetType"), [])
        return label_set

    def test_an_exported_label_set_with_a_null_icon_name_imports_without_an_icon(
        self,
    ) -> None:
        label_set = unpack_label_set_from_export(self._label_set(None), self.user)

        assert label_set is not None
        self.assertEqual(label_set.title, "Suggested labels")
        self.assertFalse(label_set.icon)

    def test_an_exported_corpus_with_a_null_icon_name_imports_without_an_icon(
        self,
    ) -> None:
        label_set = unpack_label_set_from_export(self._label_set(None), self.user)
        assert label_set is not None
        corpus_data: dicts.OpenContractCorpusType = {
            "id": 1,
            "title": "Supplier agreements",
            "description": "Written by another tool",
            "icon_data": None,
            "icon_name": None,
            "creator": "analyzer@example.com",
            "label_set": str(label_set.id),
        }

        corpus = unpack_corpus_from_export(corpus_data, self.user, label_set.id, None)

        assert corpus is not None
        self.assertEqual(corpus.title, "Supplier agreements")
        self.assertEqual(corpus.label_set_id, label_set.id)
        self.assertFalse(corpus.icon)

    def test_an_analyzer_label_set_with_a_null_icon_name_installs(self) -> None:
        label_ids = install_labels_for_analyzer(
            self.analyzer.id,
            self.user.id,
            doc_labels=[],
            text_labels=[],
            label_set=self._label_set(None),
            install_label_set=True,
        )

        self.assertEqual(label_ids, {})
        installed = LabelSet.objects.get(analyzer=self.analyzer)
        self.assertEqual(installed.title, "Suggested labels")
        self.assertFalse(installed.icon)

    def test_icon_data_without_a_name_installs_the_label_set_without_the_icon(
        self,
    ) -> None:
        install_labels_for_analyzer(
            self.analyzer.id,
            self.user.id,
            doc_labels=[],
            text_labels=[],
            label_set=self._label_set(_TINY_PNG_B64),
            install_label_set=True,
        )

        self.assertFalse(LabelSet.objects.get(analyzer=self.analyzer).icon)
