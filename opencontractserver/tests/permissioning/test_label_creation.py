"""Label sets are shared between corpuses. Work that writes annotations may use the
labels of the set, but may only add to it for someone who can edit it."""

import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.auth.models import AnonymousUser, Group
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers
from walls.shortcuts import assign_perm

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
from opencontractserver.constants.annotations import (
    ENTITY_GROUP_LABELS,
    KEY_TERM_LABEL,
    OC_SECTION_LABEL,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.labels import CorpusLabelService
from opencontractserver.documents.models import Document
from opencontractserver.llms.tools.core_tools import duplicate_annotations_with_label
from opencontractserver.llms.tools.core_tools._helpers import label_for_new_annotations
from opencontractserver.llms.tools.moderation_tools import aadd_thread_message
from opencontractserver.llms.tools.pydantic_ai_tools import _check_target_permissions
from opencontractserver.llms.tools.tool_factory import CoreTool
from opencontractserver.shared.audit_actor import acting_with
from opencontractserver.tasks.doc_tasks import _wire_pending_relationships
from opencontractserver.tasks.import_tasks import (
    import_document_to_corpus,
    import_zip_with_folder_structure,
)
from opencontractserver.tasks.import_tasks_v2 import _setup_corpus_and_labels
from opencontractserver.tests.fixtures import SAMPLE_PDF_FILE_ONE_PATH
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.test_import_tasks_v2_typing_coverage import (
    _MINIMAL_EXPORT_DATA,
)
from opencontractserver.tests.test_sidecar_import import (
    _build_labels_json,
    _build_sidecar_json,
    _make_label_data,
    _SidecarImportTestMixin,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import from_global_id, to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount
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
        for text in ("Invented", "OC_INVENTED"):
            with self.assertRaisesMessage(ValueError, text):
                ask(text)
        self.assertEqual(self.names(), ["Clause"])

        grant(self.editor, self.labels, [P.READ, P.UPDATE])
        self.assertEqual(ask("Invented").text, "Invented")

    def test_built_in_features_have_their_labels(self):
        pii = [text for text, _color, _icon in ENTITY_GROUP_LABELS.values()]
        for text in (OC_SECTION_LABEL, KEY_TERM_LABEL, *pii):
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

        with self.assertRaisesMessage(ValueError, "may not add to it: Invented"):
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

    def test_a_corpus_without_a_set_gets_one(self):
        corpus = Corpus.objects.create(title="Bare", creator=self.editor)
        found = [
            _prepare_labels(self.metadata("New"), self.editor, corpus) for _ in range(2)
        ]
        self.assertEqual(found[0], found[1])
        corpus.refresh_from_db()
        assert corpus.label_set is not None
        self.assertEqual(corpus.label_set.annotation_labels.count(), 2)

    def test_the_set_of_a_corpus_belongs_to_its_creator(self):
        """Whoever adds the first label can go on, and doesn't lock out the owner."""
        corpus = Corpus.objects.create(title="Bare", creator=self.librarian)
        grant(self.editor, corpus, [P.READ, P.UPDATE])
        for user, text in (
            (self.editor, "A"),
            (self.editor, "B"),
            (self.librarian, "C"),
        ):
            _prepare_labels(self.metadata(text), user, corpus)
        corpus.refresh_from_db()
        assert corpus.label_set is not None
        self.assertEqual(corpus.label_set.creator, self.librarian)
        self.assertEqual(corpus.label_set.annotation_labels.count(), 4)

    def test_the_set_that_gets_the_labels_is_the_one_that_is_checked(self):
        """The corpus was given another label set after this copy was loaded."""
        own = LabelSet.objects.create(title="Own", creator=self.editor)
        corpus = Corpus.objects.create(
            title="Leases", creator=self.editor, label_set=own
        )
        assert corpus.label_set == own
        shared = LabelSet.objects.create(title="Firm-wide", creator=self.librarian)
        Corpus.objects.filter(pk=corpus.pk).update(label_set=shared)
        with self.assertRaisesMessage(ValueError, "may not add to it: Tenant"):
            CorpusLabelService.ensure(
                self.editor, corpus, {"Tenant": {"label_type": TOKEN_LABEL}}
            )
        self.assertFalse(AnnotationLabel.objects.filter(text="Tenant").exists())

    def test_known_labels_take_no_lock(self):
        """Uploads run in parallel, and many corpuses share one set."""
        self.label("Lease", DOC_TYPE_LABEL)
        with CaptureQueriesContext(connection) as captured:
            _prepare_labels(self.metadata("Clause"), self.editor, self.corpus)
        self.assertNotIn("FOR UPDATE", str(captured.captured_queries))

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


SMART_LABEL = """
    mutation ($corpus: String!, $text: String!) {
        smartLabelSearchOrCreate(
            corpusId: $corpus, searchTerm: $text, labelType: "TOKEN_LABEL",
            createIfNotFound: true
        ) { ok labelCreated labelsetCreated labels { text } labelset { title } }
    }
"""


class DefaultLabelSetTests(_SidecarImportTestMixin, TestCase):
    """Everyone sees the default set, so the labels of a corpus stay out of it.

    ``editor`` may edit the corpus of ``owner``, ``annotator`` may annotate in it,
    and ``reader`` may read it.
    """

    def setUp(self):
        librarian, self.owner, self.editor, self.annotator, self.reader = (
            User.objects.create_user(username=name)
            for name in ("librarian", "owner", "editor", "annotator", "reader")
        )
        LabelSet.objects.filter(is_default=True).update(is_default=False)
        self.default = LabelSet.objects.create(
            title="Default", creator=librarian, is_default=True, is_public=True
        )
        self.clause = AnnotationLabel.objects.create(
            text="Clause", label_type=TOKEN_LABEL, creator=librarian, is_public=True
        )
        self.default.annotation_labels.add(self.clause)
        self.corpus, self.other = (
            Corpus.objects.create(
                title=title, creator=self.owner, label_set=self.default
            )
            for title in ("Acme v. Beta", "Other")
        )
        grant(self.editor, self.corpus, [P.CRUD])
        grant(self.annotator, self.corpus, [P.READ, P.CREATE])
        group = Group.objects.create(name="Team")
        group.user_set.add(self.reader)
        assign_perm("read_corpus", group, self.corpus)

    def upload(self, user, *texts):
        return _prepare_labels(
            {
                "text_labels": {
                    text: {"text": text, "label_type": TOKEN_LABEL} for text in texts
                }
            },
            user,
            self.corpus,
        )[0]

    def own_set(self) -> LabelSet:
        """The set of the corpus. The default set and the other corpus are as before."""
        self.assertEqual(list(self.default.annotation_labels.all()), [self.clause])
        self.other.refresh_from_db()
        self.assertEqual(self.other.label_set, self.default)
        self.corpus.refresh_from_db()
        assert self.corpus.label_set is not None
        self.assertNotEqual(self.corpus.label_set, self.default)
        return self.corpus.label_set

    def names(self) -> list[str]:
        return sorted(self.own_set().annotation_labels.values_list("text", flat=True))

    def test_the_first_new_label_gives_the_corpus_a_set_of_its_own(self):
        found = self.upload(self.editor, "Clause", "Beta waiver")
        own = self.own_set()
        self.assertEqual(found["Clause"], self.clause)
        self.assertEqual(self.names(), ["Beta waiver", "Clause"])
        self.assertFalse(own.is_public or own.is_default)

        # The next one goes into the same set, also from an older instance.
        self.corpus.label_set = self.default
        self.upload(self.owner, "Beta waiver", "Acme notice")
        self.assertEqual(self.own_set(), own)
        self.assertEqual(self.names(), ["Acme notice", "Beta waiver", "Clause"])

    def rights(self, user) -> set[P]:
        """The rights of ``user`` on the set. The page is told the same, and that a label
        is changed by whoever made it."""
        own = self.own_set()
        held = {a for a in (P.READ, P.UPDATE, P.DELETE) if own.user_can(user, a)}
        listed = LabelSet.objects.visible_to_user(user).filter(pk=own.pk).exists()
        self.assertEqual(listed, P.READ in held)
        if P.READ not in held:
            return held
        shown = execute_as(
            user,
            """query ($id: ID!) {
                corpus(id: $id) {
                    labelSet { myPermissions allAnnotationLabels { id myPermissions } }
                }
            }""",
            id=to_global_id("CorpusType", self.corpus.pk),
        )["corpus"]
        verbs = {P.READ: "read", P.UPDATE: "update", P.DELETE: "remove"}

        def told(row) -> set[str]:
            names = {name.split("_")[0] for name in row["myPermissions"]}
            return names & set(verbs.values())

        self.assertEqual(told(shown["labelSet"]), {verbs[a] for a in held})
        mine = set(
            own.annotation_labels.filter(creator=user).values_list("pk", flat=True)
        )
        for row in shown["labelSet"]["allAnnotationLabels"]:
            is_mine = int(from_global_id(row["id"])[1]) in mine
            self.assertEqual(told(row), set(verbs.values()) if is_mine else {"read"})
        return held

    def test_the_set_follows_the_corpus(self):
        self.upload(self.editor, "Beta waiver")
        own = self.own_set()
        self.assertEqual(own.creator, self.owner)
        self.assertNotIn(self.corpus.title, own.title)
        self.assertEqual(self.rights(self.owner), {P.READ, P.UPDATE, P.DELETE})
        self.assertEqual(self.rights(self.editor), {P.READ, P.UPDATE})
        self.assertEqual(self.rights(self.annotator), {P.READ})
        self.assertEqual(self.rights(self.reader), {P.READ})

        # Also when someone gets the corpus later, or loses it.
        newcomer = User.objects.create_user(username="newcomer")
        self.assertEqual(self.rights(newcomer), set())
        grant(newcomer, self.corpus, [P.READ, P.UPDATE])
        self.assertEqual(self.rights(newcomer), {P.READ, P.UPDATE})
        self.upload(newcomer, "Acme notice")
        grant(self.editor, self.corpus, [])
        self.assertEqual(self.rights(self.editor), set())
        with self.assertRaises(ValueError):
            self.upload(self.editor, "Too late")

    def test_nobody_else_sees_the_labels(self):
        self.upload(self.editor, "Beta waiver")
        stranger = User.objects.create_user(username="stranger")
        for user in (stranger, User.objects.get(username="librarian")):
            with self.subTest(user=user.username):
                answer = execute_as(
                    user,
                    """{
                        defaultLabelset { allAnnotationLabels { text } }
                        labelsets { edges { node { allAnnotationLabels { text } } } }
                    }""",
                )
                self.assertIn("Clause", str(answer))
                self.assertNotIn("Beta waiver", str(answer))

    def test_a_set_that_the_corpus_left_follows_it_no_more(self):
        """Its labels stay private when the corpus is published with another set."""
        self.upload(self.editor, "Beta waiver")
        own = self.own_set()
        Corpus.objects.filter(pk=self.corpus.pk).update(
            label_set=self.default, is_public=True
        )
        own.refresh_from_db()
        for user in (self.editor, self.reader, AnonymousUser()):
            with self.subTest(user=user.username):
                self.assertFalse(own.user_can(user, P.READ))
                self.assertNotIn(own, LabelSet.objects.visible_to_user(user))
        self.assertTrue(own.user_can(self.owner, P.UPDATE))

    def test_label_rights_take_no_query_per_corpus_or_label(self):
        """Every set that starts from the default one contains the same labels."""

        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.rights(self.reader)
            return len(captured)

        self.upload(self.editor, "Beta waiver")
        queries()
        few = queries()
        stranger = User.objects.create_user(username="stranger")
        for n in range(5):
            Corpus.objects.create(
                title=f"Elsewhere {n}", creator=stranger, label_set=self.default
            ).ensure_label_and_labelset(label_text="Theirs", creator_id=stranger.pk)
        self.upload(self.editor, *(f"Label {n}" for n in range(5)))
        self.assertEqual(queries(), few)

    def test_an_imported_corpus_shares_its_set_with_its_members(self):
        """A fork goes the same way."""
        corpus, labels, _, _ = _setup_corpus_and_labels(
            cast(Any, _MINIMAL_EXPORT_DATA), self.owner, None
        )
        assert labels is not None
        self.assertEqual(corpus.label_set, labels)
        self.assertFalse(labels.user_can(self.editor, P.READ))
        grant(self.editor, corpus, [P.READ, P.UPDATE])
        self.assertTrue(labels.user_can(self.editor, P.UPDATE))

    def test_a_deleted_corpus_leaves_the_set_to_its_creator(self):
        self.upload(self.editor, "Beta waiver")
        own = self.own_set()
        self.corpus.delete()
        own.refresh_from_db()
        self.assertTrue(own.user_can(self.owner, P.UPDATE))
        self.assertFalse(own.user_can(self.editor, P.READ))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_the_corpus_covers_the_set(self):
        """Uploads go on. They run as the creator, who may be the one kept out, but it is
        the worker that comes in."""
        account = WorkerAccount.create_with_user(name="Scanner", creator=self.owner)
        token, _ = CorpusAccessToken.create_token(
            worker_account=account, corpus=self.corpus
        )
        barriers.screen(
            "Conflict", objects=[self.corpus], parties=[self.editor, self.owner]
        )
        for text in ("Beta waiver", "Acme notice"):
            with self.subTest(text), self.assertRaises(ValueError):
                self.upload(self.owner, text)
            with acting_with(token):
                self.upload(self.owner, text)
        self.assertEqual(self.names(), ["Acme notice", "Beta waiver", "Clause"])
        own = self.own_set()
        for user in (self.editor, self.owner):
            for action in (P.READ, P.UPDATE, P.DELETE):
                with self.subTest(user=user.username, action=action):
                    self.assertFalse(own.user_can(user, action))
            self.assertNotIn(own, LabelSet.objects.visible_to_user(user))
        self.assertEqual(self.rights(self.annotator), {P.READ})

        barriers.screen("Vendor", objects=[self.corpus], parties=[account.user])
        with acting_with(token), self.assertRaises(ValueError):
            self.upload(self.owner, "Shared")

    def test_a_change_of_the_corpus_during_an_upload_keeps_the_set(self):
        """``updateCorpus`` can wait for an upload and must not undo what it did."""

        def upload_meanwhile(*args):
            self.upload(self.editor, "Beta waiver")
            return False

        with patch(
            "opencontractserver.shared.services.records.RecordService.is_locked_by_other",
            side_effect=upload_meanwhile,
        ):
            answer = execute_as(
                self.owner,
                """mutation ($id: String!) {
                    updateCorpus(id: $id, title: "Renamed") { ok message }
                }""",
                id=to_global_id("CorpusType", self.corpus.pk),
            )["updateCorpus"]
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(self.names(), ["Beta waiver", "Clause"])
        self.assertEqual(self.corpus.title, "Renamed")

    def test_labels_of_the_default_set_need_no_copy(self):
        with CaptureQueriesContext(connection) as captured:
            self.upload(self.editor, "Clause")
        self.assertNotIn("FOR UPDATE", str(captured.captured_queries))
        self.assertEqual(
            self.corpus.ensure_label_and_labelset(
                label_text="Clause", creator_id=self.editor.pk
            ),
            self.clause,
        )
        self.corpus.refresh_from_db()
        self.assertEqual(self.corpus.label_set, self.default)

    def test_a_new_label_takes_the_right_to_edit_the_corpus(self):
        def ask(text):
            return label_for_new_annotations(
                self.annotator.pk, self.corpus, text, TOKEN_LABEL
            )

        with self.assertRaisesMessage(ValueError, "Beta waiver"):
            ask("Beta waiver")
        self.corpus.refresh_from_db()
        self.assertEqual(self.corpus.label_set, self.default)

        # A built-in feature works for them, and gives them no say over the set.
        self.assertEqual(ask(KEY_TERM_LABEL).text, KEY_TERM_LABEL)
        self.assertFalse(self.own_set().user_can(self.annotator, P.UPDATE))
        with self.assertRaises(ValueError):
            ask("Beta waiver")

    def test_the_label_selector(self):
        def create(user, text):
            return execute_as(
                user,
                SMART_LABEL,
                corpus=to_global_id("CorpusType", self.corpus.pk),
                text=text,
            )["smartLabelSearchOrCreate"]

        self.assertFalse(create(self.annotator, "Waiver")["ok"])
        for text, new_set in (("Waiver", True), ("Notice", False)):
            with self.subTest(text=text):
                self.assertEqual(
                    create(self.editor, text),
                    {
                        "ok": True,
                        "labelCreated": True,
                        "labelsetCreated": new_set,
                        "labels": [{"text": text}],
                        "labelset": {"title": "Acme v. Beta Labels"},
                    },
                )
        self.assertEqual(self.names(), ["Clause", "Notice", "Waiver"])

    def test_an_annotated_document(self):
        """New labels go into the own set. Labels of the corpus need no definition."""
        contract = _make_label_data("Contract")
        data: dict[str, Any] = {
            "doc_data": {
                "title": "Lease",
                "pawls_file_content": [],
                "content": "",
                "doc_labels": ["Contract"],
                "labelled_text": [
                    {
                        "id": "1",
                        "annotationLabel": "Waiver",
                        "rawText": "waives",
                        "page": 0,
                        "annotation_json": {},
                        "parent_id": None,
                        "annotation_type": TOKEN_LABEL,
                        "structural": False,
                    }
                ],
            },
            "pdf_name": "lease",
            "pdf_base64": base64.b64encode(
                SAMPLE_PDF_FILE_ONE_PATH.read_bytes()
            ).decode(),
            "text_labels": {"Waiver": _make_label_data("Waiver")},
            "doc_labels": {"Contract": {**contract, "label_type": DOC_TYPE_LABEL}},
        }
        for defined in (True, False):
            with self.subTest(defined=defined):
                if not defined:
                    data.update(text_labels={}, doc_labels={})
                document_id = import_document_to_corpus.run(
                    target_corpus_id=self.corpus.pk,
                    user_id=self.editor.pk,
                    document_import_data=data,
                )
                self.assertIsNotNone(document_id)
                self.assertEqual(self.names(), ["Clause", "Contract", "Waiver"])
                found = Annotation.objects.filter(document_id=document_id)
                self.assertEqual(
                    sorted(found.values_list("annotation_label__text", flat=True)),
                    ["Contract", "Waiver"],
                )

    def test_a_zip_import(self):
        files = {
            "lease.pdf": SAMPLE_PDF_FILE_ONE_PATH.read_bytes(),
            "lease.json": json.dumps(_build_sidecar_json()).encode(),
            "labels.json": json.dumps(
                _build_labels_json({"Waiver": _make_label_data("Waiver")})
            ).encode(),
        }
        handle = self._create_temp_file_handle(self._create_test_zip(files))
        with self.captureOnCommitCallbacks(execute=False):
            result = import_zip_with_folder_structure(
                temporary_file_handle_id=handle.pk,
                user_id=self.editor.pk,
                job_id="labels",
                corpus_id=self.corpus.pk,
            )
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["labels_loaded"])
        self.assertEqual(self.names(), ["Clause", "Waiver"])


class LinkMadeForACorpusTests(TestCase):
    """The data migration for sets that uploads created before the link existed."""

    def test_only_a_set_that_an_upload_made_for_this_corpus(self):
        owner, uploader = (
            User.objects.create_user(username=name) for name in ("owner", "uploader")
        )
        corpuses = [
            Corpus.objects.create(title=f"Corpus {n}", creator=owner) for n in range(4)
        ]
        auto = "Auto-created label set"

        def use(title, description, *users):
            labels = LabelSet.objects.create(
                title=title, description=description, creator=uploader
            )
            Corpus.objects.filter(pk__in=[c.pk for c in users]).update(label_set=labels)
            return labels

        first, second, third, fourth = corpuses
        made = use(f"Corpus {first.pk} Set", auto, first)
        shared = use(f"Corpus {second.pk} Set", auto, second, third)
        own_words = use(f"Corpus {fourth.pk} Set", "Mine", fourth)
        import_module(
            "opencontractserver.annotations.migrations."
            "0112_link_label_sets_made_for_a_corpus"
        ).link(apps, None)
        for labels, corpus in ((made, first), (shared, None), (own_words, None)):
            labels.refresh_from_db()
            self.assertEqual(labels.corpus, corpus)
        self.assertTrue(made.user_can(owner, P.UPDATE))
        self.assertFalse(own_words.user_can(owner, P.READ))


class ParallelUploadTests(TransactionTestCase):
    def test_two_uploads_at_once_create_a_label_once(self):
        self.upload_twice(is_default=False)
        self.assertEqual(LabelSet.objects.count(), 1)

    def test_two_uploads_at_once_copy_the_default_set_once(self):
        self.upload_twice(is_default=True)
        self.assertEqual(LabelSet.objects.count(), 2)

    def upload_twice(self, *, is_default):
        LabelSet.objects.all().delete()
        owner = User.objects.create_user(username="uploader")
        corpus = Corpus.objects.create(
            title="Batch",
            creator=owner,
            label_set=LabelSet.objects.create(
                title="Own", creator=owner, is_default=is_default
            ),
        )
        metadata = {
            "text_labels": {"New": {"text": "New", "label_type": TOKEN_LABEL}},
        }
        start = threading.Barrier(2, timeout=30)

        def upload():
            try:
                with transaction.atomic():
                    mine = Corpus.objects.get(pk=corpus.pk)
                    start.wait()
                    found, _ = _prepare_labels(metadata, owner, mine)
                    return found["New"].pk
            finally:
                connection.close()

        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(upload) for _ in range(2)]
            created = {job.result(timeout=60) for job in jobs}
        self.assertEqual(len(created), 1)
        self.assertEqual(AnnotationLabel.objects.filter(text="New").count(), 1)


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
        tool = CoreTool.from_function(aadd_thread_message, "add_thread_message")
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
