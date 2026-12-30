"""Whose ethical walls count for what a worker uploads: its own, on every way in.

The documents belong to the owner of the corpus, and the rules on the way ask about the
owner. A wall around the owner is no reason to refuse a delivery to the rest of the team.
"""

import io
import json
import uuid
import zipfile
from typing import Any
from unittest.mock import patch

from celery import shared_task
from django.core.files.base import ContentFile
from django.test import TestCase
from rest_framework.test import APIClient
from walls import barriers
from walls.models import AuditEvent

from opencontractserver.annotations.models import Annotation, LabelSet, Relationship
from opencontractserver.constants.permissioning import WRITE_REFUSED
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusFolder,
)
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    PendingDocumentAnnotations,
)
from opencontractserver.extracts.models import Fieldset
from opencontractserver.notifications.models import Notification
from opencontractserver.shared.audit_actor import acting_with, upload_token
from opencontractserver.tasks.doc_tasks import remap_pending_annotations
from opencontractserver.tests.permissioning.test_ethical_walls import enforced
from opencontractserver.tests.test_sidecar_import import (
    _build_labels_json,
    _build_sidecar_json,
    _make_label_data,
)
from opencontractserver.tests.test_worker_authority_sections import _make_payload
from opencontractserver.tests.test_worker_uploads import _make_metadata
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.worker_uploads.models import (
    CorpusAccessToken,
    WorkerAccount,
    WorkerAuthoritySectionBatch,
    WorkerDocumentUpload,
)
from opencontractserver.worker_uploads.tasks import (
    process_pending_section_batches,
    process_pending_uploads,
)

SERVICES = "opencontractserver.document_imports.services"
VIEWS = "opencontractserver.worker_uploads.views"
UPDATE = ("corpuses.update_corpus", "corpuses.remove_corpus")


def pdf(text: Any) -> io.BytesIO:
    file = io.BytesIO(f"%PDF-1.4\n%{text}\n%%EOF".encode())
    file.name = f"{text}.pdf"
    return file


def archive(files: dict[str, bytes]) -> io.BytesIO:
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w") as contents:
        for name, data in files.items():
            contents.writestr(name, data)
    file.seek(0)
    file.name = "delivery.zip"
    return file


@shared_task
def _whose_token() -> Any:
    return getattr(upload_token(), "pk", None)


@enforced
class WorkerWallTests(TestCase):
    owner: User
    colleague: User
    corpus: Corpus
    folder: CorpusFolder
    account: WorkerAccount
    token: CorpusAccessToken
    key: str

    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner = User.objects.create_user(
            username="matter-owner", is_usage_capped=False
        )
        cls.colleague = User.objects.create_user(username="matter-colleague")
        cls.corpus = Corpus.objects.create(
            title="Matter",
            creator=cls.owner,
            label_set=LabelSet.objects.create(title="Labels", creator=cls.owner),
        )
        cls.folder = CorpusFolder.objects.create(
            name="Inbox", corpus=cls.corpus, creator=cls.owner
        )
        cls.account = WorkerAccount.create_with_user(name="Scan", creator=cls.owner)
        cls.token, cls.key = CorpusAccessToken.create_token(
            worker_account=cls.account,
            corpus=cls.corpus,
            can_push_authority_sections=True,
            issued_by=User.objects.create_superuser(username="matter-admin"),
        )

    def setUp(self) -> None:
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {self.key}")
        self.routes = {
            "a file": lambda: self.file(),
            "a file, by folder id": lambda: self.file(add_to_folder_id=self.folder.pk),
            "a file, by folder path": lambda: self.file(add_to_folder_path="a/b"),
            "a file, in parts": lambda: self.in_parts(),
            "a zip": lambda: self.zip({"flat.pdf": pdf("flat").read()}),
            "a zip with folders": lambda: self.zip({"x/y.pdf": pdf("deep").read()}),
            "an annotated zip": lambda: self.zip(
                {
                    "lease.pdf": pdf("lease").read(),
                    "lease.json": json.dumps(_build_sidecar_json()).encode(),
                    "labels.json": json.dumps(
                        _build_labels_json({"Clause": _make_label_data("Clause")})
                    ).encode(),
                }
            ),
            "a parsed file": lambda: self.parsed(),
            "a parsed file, by folder path": lambda: self.parsed(
                target_folder_path="c/d", target_path="/c/d/parsed.pdf"
            ),
            "authority sections": lambda: self.sections(),
        }

    # -- the ways in. Each returns the status of the answer and what went wrong later -----
    def post(self, path: str, data: Any, **extra: Any) -> Any:
        return self.client.post(path, data, format="multipart", **extra)

    def file(self, **where: Any) -> tuple[int, Any]:
        name = f"file-{len(where)}-{'-'.join(where)}"
        data = {"file": pdf(name), "title": name, **where}
        answer = self.post("/api/imports/documents/", data)
        return answer.status_code, None

    def in_parts(self) -> tuple[int, Any]:
        content = pdf("parts").read()
        sizes = dict.fromkeys(("total_size", "chunk_size"), len(content))
        start = self.client.post(
            "/api/imports/chunked/start/",
            {
                "kind": "document",
                "filename": "parts.pdf",
                "total_chunks": 1,
                "metadata": {"title": "parts", "add_to_folder_path": "e"},
                **sizes,
            },
            format="json",
        )
        if start.status_code >= 400:
            return start.status_code, None
        url = f"/api/imports/chunked/{start.json()['upload_id']}/"
        part = self.client.put(
            f"{url}parts/0/", {"file": io.BytesIO(content)}, format="multipart"
        )
        self.assertLess(part.status_code, 400, part.content)
        return self.client.post(f"{url}complete/").status_code, None

    def staged_zip(self, files: dict[str, bytes]) -> tuple[int, Any]:
        with patch(f"{SERVICES}._queue_import") as queue:
            answer = self.post(
                "/api/imports/zip-to-corpus/",
                {"file": archive(files), "corpus_id": self.corpus.pk},
            )
        return answer.status_code, queue.call_args and queue.call_args.args[0]

    def zip(self, files: dict[str, bytes]) -> tuple[int, Any]:
        status, job = self.staged_zip(files)
        return status, job and job.apply().get()["errors"]

    def staged_parsed(self, **metadata: Any) -> int:
        data = {
            "file": pdf("parsed"),
            "metadata": json.dumps(_make_metadata(**metadata)),
        }
        with patch(f"{VIEWS}._nudge_upload_processor"):
            return self.post(
                "/api/worker-uploads/documents/",
                data,
                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            ).status_code

    def parsed(self, **metadata: Any) -> tuple[int, Any]:
        status = self.staged_parsed(**metadata)
        process_pending_uploads()
        upload = WorkerDocumentUpload.objects.order_by("-created").first()
        return status, upload and upload.error_message

    def staged_sections(self) -> int:
        with patch(f"{VIEWS}.process_pending_section_batches.apply_async"):
            return self.client.post(
                "/api/worker-uploads/authority-sections/",
                _make_payload(),
                format="json",
            ).status_code

    def sections(self) -> tuple[int, Any]:
        status = self.staged_sections()
        process_pending_section_batches()
        batch = WorkerAuthoritySectionBatch.objects.order_by("-created").first()
        return status, batch and batch.error_message

    # -- what became of it ----------------------------------------------------------------
    def filed(self) -> int:
        return DocumentPath.objects.live().filter(corpus=self.corpus).count()

    def everything_goes_in(self) -> None:
        for route, send in self.routes.items():
            with self.subTest(route):
                before = self.filed()
                status, problem = send()
                self.assertLess(status, 300)
                self.assertFalse(problem)
                self.assertEqual(self.filed(), before + 1)

    def nothing_goes_in(self) -> None:
        folders = CorpusFolder.objects.count()
        for route, send in self.routes.items():
            with self.subTest(route):
                self.assertEqual(send()[0], 403)
        self.assertEqual((self.filed(), CorpusFolder.objects.count()), (0, folders))
        self.assertFalse(WorkerDocumentUpload.objects.exists())
        self.assertFalse(WorkerAuthoritySectionBatch.objects.exists())

    def test_without_a_wall(self) -> None:
        self.everything_goes_in()

    def test_a_wall_around_the_owner_does_not_count(self) -> None:
        barriers.screen("Conflict", parties=[self.owner], objects=[self.corpus])
        self.everything_goes_in()
        # It still keeps the owner out, also from the news of what came in.
        self.assertFalse(self.corpus.user_can(self.owner, P.READ))
        filed = Document.objects.filter(path_records__corpus=self.corpus)
        self.assertGreater(filed.count(), 0)
        self.assertFalse(
            (filed & Document.objects.visible_to_user(self.owner)).exists()
        )
        self.assertFalse(Notification.objects.filter(recipient=self.owner).exists())

    def test_a_token_stops_at_a_wall_around_whoever_issued_it(self) -> None:
        """Also if that is the owner, who may know the key."""
        CorpusAccessToken.objects.update(issued_by=self.owner)
        self.assertEqual(self.file()[0], 201)
        barriers.screen("Conflict", parties=[self.owner], objects=[self.corpus])
        self.assertEqual(self.file(add_to_folder_path="a")[0], 401)
        self.assertEqual(self.filed(), 1)

    def test_the_annotations_of_a_zip_go_by_the_worker_too(self) -> None:
        """They are added by a task of their own, once the document is parsed."""
        text = "The tenant pays the landlord."
        spans = [
            {
                "id": word,
                "label": "Party",
                "rawText": word,
                "start": text.index(word),
                "end": text.index(word) + len(word),
            }
            for word in ("tenant", "landlord")
        ]
        pays = {
            "id": "pays",
            "relationshipLabel": "Pays",
            "source_annotation_ids": ["tenant"],
            "target_annotation_ids": ["landlord"],
        }
        labels = _build_labels_json({"Party": _make_label_data("Party")})
        for number, (reason, person, status) in enumerate(
            (
                ("the owner", self.owner, "done"),
                ("the worker", self.account.user, "failed"),
            )
        ):
            with self.subTest(reason):
                name = f"lease-{number}"
                sidecar = _build_sidecar_json(spans, relationships=[pays])
                _, problem = self.zip(
                    {
                        f"{name}.txt": text.encode(),
                        f"{name}.json": json.dumps(sidecar).encode(),
                        "labels.json": json.dumps(labels).encode(),
                    }
                )
                self.assertFalse(problem)
                pending = PendingDocumentAnnotations.objects.get(status="pending")
                pending.document.txt_extract_file.save("t.txt", ContentFile(text))
                wall = barriers.screen("S", parties=[person], objects=[self.corpus])
                remap_pending_annotations(doc_id=pending.document_id)
                pending.refresh_from_db()
                self.assertEqual(pending.status, status, pending.report)
                wall.delete()
        # Those of the first, and the link between them.
        self.assertEqual(Annotation.objects.filter(corpus=self.corpus).count(), 2)
        self.assertEqual(Relationship.objects.filter(corpus=self.corpus).count(), 1)

    def test_a_wall_around_the_worker(self) -> None:
        barriers.screen("Vendor", parties=[self.account.user], objects=[self.corpus])
        self.nothing_goes_in()
        for path in ("documents/list/", "authority-sections/list/"):
            answer = self.client.get(f"/api/worker-uploads/{path}")
            self.assertEqual(answer.status_code, 403, path)

    def test_a_legal_hold(self) -> None:
        barriers.hold("Litigation", objects=[self.corpus], permissions=UPDATE)
        self.nothing_goes_in()
        answer = self.client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(answer.status_code, 200)

    def test_a_wall_that_only_stops_annotations(self) -> None:
        """Adding a document takes UPDATE on the corpus, and annotating it CREATE."""
        barriers.hold(
            "No notes", objects=[self.corpus], permissions=["corpuses.create_corpus"]
        )
        lease = {"label_type": "DOC_TYPE_LABEL", "text": "Lease"}
        labels = {"doc_labels": ["Lease"], "doc_labels_definitions": {"Lease": lease}}
        annotated = {
            "an annotated zip": self.routes.pop("an annotated zip"),
            "an annotated file": lambda: self.parsed(**labels),
        }
        self.everything_goes_in()
        before = self.filed()
        for route, send in annotated.items():
            with self.subTest(route):
                self.assertTrue(send()[1])
        self.assertEqual(self.filed(), before)

    def test_a_folder_path_means_the_names_it_has(self) -> None:
        """Only the upload of a parsed file trims them, as it always did."""
        spaced = CorpusFolder.objects.create(
            name="Legal ", corpus=self.corpus, creator=self.owner
        )
        self.file(add_to_folder_path="Legal /Inbox")
        self.assertEqual(self.corpus.folders.get(parent=spaced).name, "Inbox")
        _, problem = self.parsed(target_folder_path=" Closed / 2026 ")
        self.assertFalse(problem)
        self.assertEqual(self.corpus.folders.get(name="2026").parent.name, "Closed")

    def test_a_folder_path_can_name_two_folders(self) -> None:
        """The database lets the root have two of a name. The first one gets the file."""
        CorpusFolder.objects.create(
            name="Inbox", corpus=self.corpus, creator=self.owner
        )
        self.assertEqual(self.file(add_to_folder_path="Inbox")[0], 201)
        _, problem = self.parsed(target_folder_path="Inbox")
        self.assertFalse(problem)
        filed = DocumentPath.objects.live().filter(corpus=self.corpus)
        self.assertEqual({path.folder for path in filed}, {self.folder})
        self.assertEqual(self.corpus.folders.count(), 2)

    def test_a_restricted_corpus_names_its_workers(self) -> None:
        """And whoever issued the token."""
        wall = barriers.restrict(
            "Deal team", parties=[self.colleague], objects=[self.corpus]
        )
        self.assertEqual(self.file()[0], 401)
        wall.add_parties(self.token.issued_by)
        self.nothing_goes_in()
        wall.add_parties(self.account.user)
        self.everything_goes_in()

    def test_a_wall_that_goes_up_while_the_upload_waits(self) -> None:
        status, job = self.staged_zip({"late.pdf": pdf("late").read()})
        self.assertEqual({status, self.staged_parsed(), self.staged_sections()}, {202})
        wall = barriers.hold("Late", objects=[self.corpus], permissions=UPDATE)
        process_pending_uploads()
        process_pending_section_batches()
        upload = WorkerDocumentUpload.objects.get()
        batch = WorkerAuthoritySectionBatch.objects.get()
        errors = [*job.apply().get()["errors"], upload.error_message]
        for error in (*errors, batch.error_message):
            self.assertIn("may not do this", error)
        self.assertEqual(self.filed(), 0)

        wall.delete()
        with patch(f"{VIEWS}._nudge_upload_processor"):
            url = f"/api/worker-uploads/documents/{upload.pk}/retry/"
            answer = self.client.post(url)
        self.assertEqual(answer.status_code, 202, answer.content)
        process_pending_uploads()
        upload.refresh_from_db()
        self.assertEqual((upload.status, upload.error_message), ("COMPLETED", ""))

    def test_a_zip_waits_for_a_token_that_is_revoked(self) -> None:
        _, job = self.staged_zip({"late.pdf": pdf("late").read()})
        CorpusAccessToken.objects.filter(pk=self.token.pk).update(is_active=False)
        (error,) = job.apply().get()["errors"]
        self.assertIn("revoked", error)
        self.assertEqual(self.filed(), 0)

    def test_a_document_on_hold_is_not_replaced(self) -> None:
        self.assertEqual(self.file(add_to_folder_id=self.folder.pk)[0], 201)
        held = Document.objects.get(path_records__corpus=self.corpus)
        barriers.hold(
            "Evidence", objects=[held], permissions=["documents.update_document"]
        )
        name = held.title
        answer = self.post(
            "/api/imports/documents/",
            {
                "file": pdf("other"),
                "filename": f"{name}.pdf",
                "title": name,
                "add_to_folder_id": self.folder.pk,
            },
        )
        self.assertEqual(answer.status_code, 201, answer.content)
        current = DocumentPath.objects.live().filter(corpus=self.corpus)
        self.assertTrue(current.filter(document=held).exists())

    def test_the_audit_trail_names_the_worker_and_the_wall(self) -> None:
        barriers.screen("Vendor", parties=[self.account.user], objects=[self.corpus])
        with self.captureOnCommitCallbacks(execute=True):
            self.file()
        event = AuditEvent.objects.get(action=WRITE_REFUSED)
        self.assertEqual(event.actor, self.account.user)
        self.assertEqual(event.object_pk, str(self.corpus.pk))
        self.assertEqual(event.detail["reason"], "wall")
        self.assertEqual(event.detail["token_id"], self.token.pk)

    def test_what_an_upload_sets_off_is_not_the_workers(self) -> None:
        """An action of the corpus acts for the owner. Were the walls of the worker to
        count for it, it could read the matter for an owner who is kept out."""
        action = CorpusAction.objects.create(
            name="Summarize",
            corpus=self.corpus,
            creator=self.owner,
            trigger="add_document",
            fieldset=Fieldset.objects.create(name="Terms", creator=self.owner),
        )

        def runs() -> int:
            # An upload commits while its token is at work. The tasks that wait for that
            # run right there if they are eager, as they can be in the lite profile.
            commits = self.captureOnCommitCallbacks(execute=True)
            with acting_with(self.token), commits:
                self.assertFalse(self.parsed()[1])
            return CorpusActionExecution.objects.filter(corpus_action=action).count()

        self.assertEqual(runs(), 1)
        barriers.screen("Conflict", parties=[self.owner], objects=[self.corpus])
        told = Notification.objects.filter(recipient=self.owner).count()
        self.assertEqual(runs(), 1)
        self.assertEqual(
            Notification.objects.filter(recipient=self.owner).count(), told
        )
        self.assertEqual(self.filed(), 2)

        with acting_with(self.token):
            self.assertTrue(self.corpus.user_can(self.owner, P.READ))
            self.assertIsNone(_whose_token.apply().get())
            self.assertEqual(upload_token(), self.token)
        self.assertFalse(self.corpus.user_can(self.owner, P.READ))
