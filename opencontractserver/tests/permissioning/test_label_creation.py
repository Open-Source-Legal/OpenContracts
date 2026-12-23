"""Label sets are shared between corpuses. Work that writes annotations may use the
labels of the set, but may only add to it for someone who can edit it."""

import json
from types import SimpleNamespace
from typing import Any

from asgiref.sync import async_to_sync
from django.test import TestCase

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    RELATIONSHIP_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
)
from opencontractserver.constants.annotations import KEY_TERM_LABEL, OC_SECTION_LABEL
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.llms.tools.core_tools import duplicate_annotations_with_label
from opencontractserver.llms.tools.core_tools._helpers import label_for_new_annotations
from opencontractserver.llms.tools.pydantic_ai_tools import _check_target_permissions
from opencontractserver.tasks.doc_tasks import _wire_pending_relationships
from opencontractserver.tasks.import_tasks import import_zip_with_folder_structure
from opencontractserver.tests.fixtures import SAMPLE_PDF_FILE_ONE_PATH
from opencontractserver.tests.test_sidecar_import import (
    _build_labels_json,
    _build_sidecar_json,
    _make_label_data,
    _SidecarImportTestMixin,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.tasks import _prepare_labels


class LabelCreationTests(_SidecarImportTestMixin, TestCase):
    """``editor`` runs a corpus that uses the label set of ``librarian``."""

    def setUp(self):
        self.librarian = User.objects.create_user(username="librarian")
        self.editor = User.objects.create_user(username="editor")
        self.labels = LabelSet.objects.create(title="Firm", creator=self.librarian)
        self.clause = self.label("Clause", TOKEN_LABEL)
        self.corpus = Corpus.objects.create(
            title="Matter", creator=self.editor, label_set=self.labels
        )
        source = Document.objects.create(title="Lease", creator=self.editor)
        self.document, _, _ = self.corpus.add_document(
            document=source, user=self.editor
        )

    def label(self, text, kind) -> AnnotationLabel:
        label = AnnotationLabel.objects.create(
            text=text, label_type=kind, creator=self.librarian
        )
        self.labels.annotation_labels.add(label)
        return label

    def names(self) -> list[str]:
        return sorted(self.labels.annotation_labels.values_list("text", flat=True))

    def annotation(self) -> Annotation:
        return Annotation.objects.create(
            raw_text="Rent",
            page=1,
            json={},
            annotation_type=TOKEN_LABEL,
            annotation_label=self.clause,
            document=self.document,
            corpus=self.corpus,
            creator=self.editor,
        )

    # -- agents ---------------------------------------------------------------
    def test_an_agent_does_not_add_to_a_set_its_user_cannot_edit(self):
        def ask(text):
            return label_for_new_annotations(
                self.editor.pk, self.corpus, text, TOKEN_LABEL
            )

        self.assertEqual(ask("Clause"), self.clause)
        with self.assertRaisesMessage(ValueError, "has no label 'Invented'"):
            ask("Invented")
        self.assertEqual(self.names(), ["Clause"])

        grant(self.editor, self.labels, [P.READ, P.UPDATE])
        self.assertEqual(ask("Invented").text, "Invented")

    def test_built_in_features_have_their_labels(self):
        for text in (OC_SECTION_LABEL, KEY_TERM_LABEL):
            label = label_for_new_annotations(
                self.editor.pk, self.corpus, text, TOKEN_LABEL
            )
            self.assertEqual(label.text, text)

    def test_an_agent_needs_create_on_the_corpus(self):
        reader = User.objects.create_user(username="reader")
        grant(reader, self.corpus, [P.READ, P.UPDATE])
        with self.assertRaises(PermissionError):
            label_for_new_annotations(reader.pk, self.corpus, "Clause", TOKEN_LABEL)

    def test_the_duplicate_tool_follows_the_rule(self):
        original = self.annotation()
        with self.assertRaises(ValueError):
            duplicate_annotations_with_label(
                [original.pk], new_label_text="Invented", creator_id=self.editor.pk
            )
        self.assertEqual(Annotation.objects.filter(corpus=self.corpus).count(), 1)
        self.assertEqual(self.names(), ["Clause"])

    # -- worker uploads -------------------------------------------------------
    def metadata(self, *texts) -> dict:
        return {
            "text_labels": {
                text: {"text": text, "label_type": TOKEN_LABEL, "color": "#000"}
                for text in texts
            },
            "doc_labels_definitions": {"Lease": {"text": "Lease", "color": "#000"}},
        }

    def test_a_worker_upload_reuses_labels_and_refuses_new_ones(self):
        lease = self.label("Lease", DOC_TYPE_LABEL)
        found, doc_labels = _prepare_labels(
            self.metadata("Clause"), self.editor, self.corpus
        )
        self.assertEqual(found, {"Clause": self.clause, "Lease": lease})
        self.assertEqual(doc_labels, {"Lease": lease})

        with self.assertRaisesMessage(ValueError, "may not add to it"):
            _prepare_labels(
                self.metadata("Clause", "Invented"), self.editor, self.corpus
            )
        self.assertEqual(self.names(), ["Clause", "Lease"])

    def test_a_second_worker_upload_does_not_duplicate_labels(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(creator=self.librarian)
        self.corpus.refresh_from_db()
        results = [
            _prepare_labels(self.metadata("New"), self.librarian, self.corpus)
            for _ in range(2)
        ]
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.names(), ["Clause", "Lease", "New"])

    # -- ZIP imports ------------------------------------------------------------
    def import_labels(self, *texts) -> dict:
        labels = {text: _make_label_data(text) for text in texts}
        files = {
            "lease.pdf": SAMPLE_PDF_FILE_ONE_PATH.read_bytes(),
            "lease.json": json.dumps(_build_sidecar_json()).encode(),
            "labels.json": json.dumps(_build_labels_json(labels)).encode(),
        }
        handle = self._create_temp_file_handle(self._create_test_zip(files))
        with self.captureOnCommitCallbacks(execute=False):
            return import_zip_with_folder_structure(
                temporary_file_handle_id=handle.pk,
                user_id=self.corpus.creator_id,
                job_id="labels",
                corpus_id=self.corpus.pk,
            )

    def test_a_zip_import_with_labels_takes_the_right_to_edit_the_set(self):
        """It is refused as a whole, before any of its files are added."""
        result = self.import_labels("Invented")
        self.assertEqual(result["errors"], ["Permission denied for label set changes."])
        self.assertEqual(result["files_processed"], 0)
        self.assertEqual(self.names(), ["Clause"])

    def test_a_second_zip_import_does_not_duplicate_labels(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(creator=self.librarian)
        self.corpus.refresh_from_db()
        for _ in range(2):
            result = self.import_labels("Clause", "New")
            self.assertEqual(result["errors"], [])
            self.assertTrue(result["labels_loaded"])
        self.assertEqual(self.names(), ["Clause", "New"])

    # -- sidecar relationships --------------------------------------------------
    def test_a_sidecar_relationship_label_must_exist_or_be_allowed(self):
        self.label("Refers to", RELATIONSHIP_LABEL)
        first, second = self.annotation(), self.annotation()
        specs = [
            {
                "id": text,
                "relationshipLabel": text,
                "source_annotation_ids": ["1"],
                "target_annotation_ids": ["2"],
            }
            for text in ("Refers to", "Invented")
        ]
        report: list[dict] = []
        counts = _wire_pending_relationships(
            specs,
            {"1": first.pk, "2": second.pk},
            self.document,
            self.corpus,
            self.editor.pk,
            report,
        )
        self.assertEqual(counts, (1, 1))
        dropped = [row for row in report if row.get("dropped")]
        self.assertEqual(
            [(row["id"], row["reason"]) for row in dropped],
            [("Invented", "relationship label unavailable")],
        )
        self.assertEqual(Relationship.objects.filter(corpus=self.corpus).count(), 1)
        self.assertEqual(self.names(), ["Clause", "Refers to"])


class MessageSenderTests(TestCase):
    """The model supplies ``agent_config_id``. The wrapper checks it like any ID."""

    def test_a_private_agent_cannot_be_impersonated(self):
        owner = User.objects.create_user(username="agent-owner")
        user = User.objects.create_user(username="agent-user")
        corpus = Corpus.objects.create(title="Private", creator=owner)
        shared, private = (
            AgentConfiguration.objects.create(
                name=scope, system_instructions="x", scope=scope, creator=owner, **about
            )
            for scope, about in (("GLOBAL", {}), ("CORPUS", {"corpus": corpus}))
        )
        tool: Any = SimpleNamespace(
            name="add_thread_message", requires_write_permission=False
        )
        ctx: Any = SimpleNamespace(
            deps=SimpleNamespace(document_id=None, corpus_id=None)
        )

        def post_as(sender, agent):
            async_to_sync(_check_target_permissions)(
                ctx, sender, {"agent_config_id": agent.pk}, tool=tool
            )

        post_as(user, shared)
        post_as(owner, private)
        with self.assertRaises(PermissionError):
            post_as(user, private)
