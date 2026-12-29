"""Many people share the account of a worker. The audit trail says whose token it was."""

import io
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import READ_REFUSED, WRITE_REFUSED
from opencontractserver.corpuses.models import Corpus
from opencontractserver.enrichment import authorities
from opencontractserver.shared.audit_actor import acting_as, acting_for
from opencontractserver.shared.refusals import Refusals
from opencontractserver.shared.services.authorization import log_denial
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.worker_uploads import tasks
from opencontractserver.worker_uploads.models import (
    CorpusAccessToken,
    WorkerAccount,
    WorkerAuthoritySectionBatch,
    WorkerDocumentUpload,
)
from opencontractserver.worker_uploads.services import CorpusAccessTokenService


class WorkerTokenAuditTests(TestCase):
    account: ClassVar[WorkerAccount]
    private: ClassVar[Corpus]

    @classmethod
    def setUpTestData(cls):
        admin = User.objects.create_superuser(username="token-admin", password="x")
        cls.account = WorkerAccount.create_with_user(name="scanner", creator=admin)
        cls.private = Corpus.objects.create(title="Private", creator=admin)

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def token_of(self, name) -> tuple[User, CorpusAccessToken, str]:
        """Somebody with a corpus makes a token for the account that all of them use."""
        person = User.objects.create_user(username=name, password="x")
        corpus = Corpus.objects.create(title=name, creator=person)
        made = CorpusAccessTokenService.create_token(
            person, worker_account_id=self.account.pk, corpus_id=corpus.pk
        )
        assert made.value is not None, made.error
        return person, *made.value

    def upload(self, secret):
        """Into a corpus that the token is not for. Returns the entry that it leaves."""
        before = set(AuditEvent.objects.values_list("pk", flat=True))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {secret}")
        response = client.post(
            "/api/imports/documents/",
            {
                "file": io.BytesIO(b"text"),
                "filename": "a.txt",
                "title": "A",
                "add_to_corpus_id": str(self.private.pk),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 403, response.content)
        return (
            AuditEvent.objects.filter(action=WRITE_REFUSED).exclude(pk__in=before).get()
        )

    def said(self, person, token) -> dict[str, Any]:
        return {
            "token_id": token.pk,
            "token": token.key_prefix,
            "issued_by_id": person.pk,
            "issued_by": str(person),
        }

    def test_two_people_with_the_same_worker(self):
        for name in ("ana", "ben"):
            with self.subTest(name):
                person, token, secret = self.token_of(name)
                event = self.upload(secret)
                self.assertEqual(event.actor, self.account.user)
                self.assertEqual(
                    event.detail,
                    {
                        "via": "http POST /api/imports/documents/",
                        **self.said(person, token),
                    },
                )
                self.assertNotIn(secret, str(event.detail))

    def test_the_names_outlive_the_token_and_the_person(self):
        person, token, secret = self.token_of("ana")
        said = self.said(person, token)
        event = self.upload(secret)
        token.delete()
        person.delete()
        event.refresh_from_db()
        self.assertLessEqual(said.items(), event.detail.items())

    def test_a_token_whose_issuer_is_not_known(self):
        """Made before that was kept, or by somebody whose account is gone."""
        person, token, secret = self.token_of("ana")
        CorpusAccessToken.objects.filter(pk=token.pk).update(issued_by=None)
        detail = self.upload(secret).detail
        self.assertEqual(detail["token_id"], token.pk)
        self.assertNotIn("issued_by", detail)
        self.assertNotIn("issued_by_id", detail)

    def test_a_refused_read_of_each_of_them_is_news(self):
        """One account asks for one corpus, but two people do."""
        tokens = [self.token_of(name)[:2] for name in ("ana", "ben")]
        for _ in range(2):
            for _, token in tokens:
                refusals = Refusals()
                worker = SimpleNamespace(user=self.account.user, auth=token)
                with acting_for(worker), refusals.collecting():
                    BaseService.get_or_none(Corpus, self.private.pk, worker.user)
                refusals.store()
        events = AuditEvent.objects.filter(action=READ_REFUSED).order_by("pk")
        self.assertEqual(
            [event.detail for event in events], [self.said(*each) for each in tokens]
        )

    def test_work_that_is_done_later(self):
        """One task works off what two people sent, and is refused the same for each."""
        said = []
        for name in ("ana", "ben"):
            person, token, _ = self.token_of(name)
            token.can_push_authority_sections = True
            token.save()
            said.append(self.said(person, token))
            staged = {"corpus_access_token": token, "corpus": token.corpus}
            WorkerDocumentUpload.objects.create(**staged, metadata={})
            WorkerAuthoritySectionBatch.objects.create(
                **staged, payload=[{"key": "a:1", "title": "T", "text": "x"}]
            )

        def refuse(*args, **kwargs):
            log_denial(self.account.user, self.private, P.UPDATE)
            raise ValueError("Refused")

        uploads = [patch.object(tasks.dicts, "normalize_worker_upload", refuse)]
        sections = [
            patch.object(authorities, "parse_section_spec", return_value=([], [])),
            patch.object(authorities, "bootstrap_authority_corpus", refuse),
        ]
        cases: tuple[tuple[Any, list[Any]], ...] = (
            (tasks.process_pending_uploads, uploads),
            (tasks.process_pending_section_batches, sections),
        )
        for work, patches in cases:
            with self.subTest(work.name), ExitStack() as stack:
                for each in patches:
                    stack.enter_context(each)
                before = set(AuditEvent.objects.values_list("pk", flat=True))
                work.apply()
                events = AuditEvent.objects.filter(action=WRITE_REFUSED)
                details = [
                    event.detail
                    for event in events.exclude(pk__in=before).order_by("pk")
                ]
                self.assertEqual(len(details), 2)
                for expected, detail in zip(said, details):
                    self.assertLessEqual(expected.items(), detail.items())

    def test_an_issuer_who_is_deleted_in_the_meantime(self):
        """The task has loaded the token, and stores the refusal at its end."""
        person, token, _ = self.token_of("ana")
        issuer = User.objects.create_user(username="dee", password="x")
        CorpusAccessToken.objects.filter(pk=token.pk).update(issued_by=issuer)
        said = self.said(issuer, token)
        WorkerAuthoritySectionBatch.objects.create(
            corpus_access_token=token, corpus=token.corpus, payload=[{"key": "a:1"}]
        )
        CorpusAccessToken.objects.filter(pk=token.pk).update(
            can_push_authority_sections=True
        )

        def refuse(*args, **kwargs):
            log_denial(self.account.user, self.private, P.UPDATE)
            User.objects.get(pk=issuer.pk).delete()
            raise ValueError("Refused")

        with (
            patch.object(authorities, "parse_section_spec", return_value=([], [])),
            patch.object(authorities, "bootstrap_authority_corpus", refuse),
        ):
            tasks.process_pending_section_batches.apply()
        event = AuditEvent.objects.get(action=WRITE_REFUSED)
        self.assertLessEqual(said.items(), event.detail.items())

    def test_whoever_comes_without_one(self):
        """What else can stand in ``request.auth`` is no upload token."""
        person = User.objects.create_user(username="cy", password="x")
        for source in (acting_as(person), acting_for(SimpleNamespace(auth="jwt"))):
            with source:
                log_denial(person, self.private, P.UPDATE)
        details = AuditEvent.objects.filter(action=WRITE_REFUSED).values_list(
            "detail", flat=True
        )
        self.assertEqual(list(details), [{}, {}])

    def test_the_admin_shows_both(self):
        _, token, secret = self.token_of("ana")
        self.upload(secret)
        self.client.force_login(User.objects.get(username="token-admin"))
        page = self.client.get(
            reverse("admin:walls_auditevent_changelist"), {"action": WRITE_REFUSED}
        )
        self.assertContains(page, f"{token.key_prefix}… from ana")
        url = reverse("admin:worker_uploads_corpusaccesstoken_change", args=[token.pk])
        page = self.client.get(url)
        self.assertContains(page, "ana")
        self.assertNotIn("issued_by", page.context["adminform"].form.fields)
