"""What is left to somebody whose corpus or document now belongs to another person."""

from concurrent.futures import ThreadPoolExecutor
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from walls.models import AuditEvent
from walls.shortcuts import assign_perm

from opencontractserver.corpuses.models import Corpus, CorpusAction
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.document_service import DocumentService
from opencontractserver.documents.models import Document
from opencontractserver.documents.versioning import import_document
from opencontractserver.shared.services.authorization.corpus_actions import (
    triggered_actions,
)
from opencontractserver.tests.helpers import (
    execute_as,
    submit_admin_form,
    wait_for_a_blocked_query,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount

GRANTED_AT_CREATION = {
    f"{verb}_corpus"
    for verb in ("create", "read", "update", "remove", "permission", "publish")
}


class FormerCreatorCase(TestCase):
    def setUp(self):
        self.former, self.new, self.colleague = (
            User.objects.create_user(username=name)
            for name in ("former", "new", "colleague")
        )
        self.corpus = Corpus.objects.create(title="Leases", creator=self.former)
        CorpusService.grant_creator_permissions(self.former, self.corpus)
        set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.READ, P.UPDATE])

    def granted(self, user) -> set[str]:
        grants = self.corpus.corpususerobjectpermission_set.filter(user=user)
        return set(grants.values_list("permission__codename", flat=True))

    def rights(self, user) -> set[P]:
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        return {
            action
            for action in (P.READ, P.UPDATE, P.DELETE, P.PERMISSION, P.PUBLISH)
            if corpus.user_can(user, action)
        }


class AdminSiteTests(FormerCreatorCase):
    """The admin site is where a corpus changes hands."""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser(username="admin", password="pw")
        self.client.force_login(self.admin)
        self.url = reverse("admin:corpuses_corpus_change", args=(self.corpus.pk,))

    def submit(self, **changes):
        submit_admin_form(self.client, self.corpus, **changes)

    def test_the_former_creator_loses_the_corpus(self):
        self.submit(creator=self.new.pk)

        self.assertEqual(self.granted(self.former), set())
        self.assertEqual(self.rights(self.former), set())
        self.assertNotIn(self.corpus, Corpus.objects.visible_to_user(self.former))
        self.assertEqual(self.rights(self.colleague), {P.READ, P.UPDATE})

    def test_the_new_creator_can_do_everything_without_a_grant(self):
        self.submit(creator=self.new.pk)

        self.assertEqual(self.granted(self.new), set())
        query = "query ($id: ID!) { corpus(id: $id) { myPermissions } }"
        corpus = to_global_id("CorpusType", self.corpus.pk)
        shown = execute_as(self.new, query, id=corpus)["corpus"]["myPermissions"]
        self.assertLessEqual(GRANTED_AT_CREATION, set(shown))

    def test_the_audit_trail_says_who_took_the_rights_away(self):
        before = list(AuditEvent.objects.values_list("pk", flat=True))
        self.submit(creator=self.new.pk)
        entries = AuditEvent.objects.exclude(pk__in=before).filter(user=self.former)
        self.assertEqual(
            {(entry.action, entry.permission, entry.actor) for entry in entries},
            {("revoke", name, self.admin) for name in GRANTED_AT_CREATION},
        )

    def test_another_edit_takes_nothing_away(self):
        self.submit(title="Leases 2026")
        self.corpus.refresh_from_db()
        self.assertEqual(self.corpus.title, "Leases 2026")
        self.assertEqual(self.granted(self.former), GRANTED_AT_CREATION)

    def test_the_form_warns_before_the_change(self):
        self.assertContains(self.client.get(self.url), "takes back what the current")
        add = self.client.get(reverse("admin:corpuses_corpus_add"))
        self.assertNotContains(add, "takes back what the current")


class EverySaveTests(FormerCreatorCase):
    """Scripts change the creator as well."""

    def test_whichever_way_the_creator_is_saved(self):
        for fields in (None, ["creator"], ["creator_id"], ["title", "creator"]):
            with self.subTest(update_fields=fields):
                self.corpus.creator = self.former
                self.corpus.save()
                CorpusService.grant_creator_permissions(self.former, self.corpus)

                self.corpus.creator = self.new
                self.corpus.save(update_fields=fields)
                self.assertEqual(self.granted(self.former), set())
                self.assertEqual(self.rights(self.former), set())

    def test_a_creator_that_is_not_saved_changes_nothing(self):
        self.corpus.creator = self.new
        for fields in (["title"], ["is_public"]):
            with self.subTest(update_fields=fields):
                self.corpus.save(update_fields=fields)
                self.assertEqual(self.granted(self.former), GRANTED_AT_CREATION)

    def test_saving_the_creator_alone_publishes_nothing(self):
        """``is_public`` was changed on the instance, and is not part of this save."""
        document, _, _ = self.corpus.import_content(
            content=b"Ten years",
            user=self.former,
            filename="Lease.txt",
            file_type="text/plain",
            path="/Lease.txt",
        )
        before = AuditEvent.objects.filter(action="made_public").count()
        self.corpus.creator, self.corpus.is_public = self.new, True
        self.corpus.save(update_fields=["creator"])

        for row in (self.corpus, document):
            row.refresh_from_db()
            self.assertFalse(row.is_public)
        published = AuditEvent.objects.filter(action="made_public").count()
        self.assertEqual(published, before)

    def test_rights_through_a_group_stay(self):
        lawyers = Group.objects.create(name="Lawyers")
        lawyers.user_set.add(self.former)
        assign_perm("corpuses.read_corpus", lawyers, self.corpus)
        self.corpus.creator = self.new
        self.corpus.save()
        self.assertEqual(self.rights(self.former), {P.READ})

    def test_the_corpus_can_be_shared_with_them_again(self):
        self.corpus.creator = self.new
        self.corpus.save()
        set_permissions_for_obj_to_user(self.former, self.corpus, [P.READ])
        self.corpus.save()
        self.assertEqual(self.rights(self.former), {P.READ})

    def test_what_rests_on_their_rights_stops(self):
        actions = {
            user: CorpusAction.objects.create(
                name=f"Review for {user}",
                corpus=self.corpus,
                creator=user,
                trigger="add_document",
                task_instructions="Review",
            )
            for user in (self.former, self.colleague)
        }
        worker = WorkerAccount.create_with_user(name="scanner", creator=self.former)
        token, _ = CorpusAccessToken.create_token(
            worker_account=worker, corpus=self.corpus, issued_by=self.former
        )
        self.assertCountEqual(
            triggered_actions(self.corpus.pk, "add_document"), actions.values()
        )
        self.assertTrue(token.is_valid)

        self.corpus.creator = self.new
        self.corpus.save()

        self.assertEqual(
            list(triggered_actions(self.corpus.pk, "add_document")),
            [actions[self.colleague]],
        )
        token = CorpusAccessToken.objects.get(pk=token.pk)
        self.assertEqual(token.why_invalid(), CorpusAccessToken.ISSUER_LEFT)


class TwoVersions(TransactionTestCase):
    """A document of two versions, in a corpus that all of them may edit."""

    def setUp(self):
        self.former, self.new, self.colleague, boss = (
            User.objects.create_user(username=name)
            for name in ("former", "new", "colleague", "boss")
        )
        self.admin = User.objects.create_superuser(username="admin", password="pw")
        self.client.force_login(self.admin)
        self.corpus = Corpus.objects.create(title="Deals", creator=boss)
        for user in (self.former, self.new, self.colleague):
            set_permissions_for_obj_to_user(user, self.corpus, [P.READ, P.UPDATE])
        self.first = self.write(self.former, "Draft")
        set_permissions_for_obj_to_user(self.former, self.first, [P.CRUD])
        set_permissions_for_obj_to_user(self.colleague, self.first, [P.READ, P.UPDATE])
        self.second = self.write(self.former, "Final")
        self.versions = (self.first, self.second)

    def write(self, user, text):
        return import_document(
            corpus=self.corpus,
            path="/documents/Lease.txt",
            content=text.encode(),
            user=user,
            file_type="text/plain",
            title="Lease.txt",
        )[0]

    def owners(self):
        tree = Document.objects.filter(version_tree_id=self.first.version_tree_id)
        return [version.creator for version in tree.order_by("pk")]

    def rights(self, user, document) -> set[P]:
        document = Document.objects.get(pk=document.pk)
        return {
            action
            for action in (P.READ, P.UPDATE, P.DELETE)
            if document.user_can(user, action)
        }


class DocumentTests(TwoVersions, TestCase):
    def test_every_version_goes_along(self):
        """Whichever of them the administrator opens."""
        for version in self.versions:
            with self.subTest(version=version.pk):
                DocumentService.change_creator(version, self.former)
                set_permissions_for_obj_to_user(self.former, self.second, [P.CRUD])
                submit_admin_form(self.client, version, creator=self.new.pk)
                self.assertEqual(self.owners(), [self.new, self.new])
                for each in self.versions:
                    self.assertEqual(self.rights(self.former, each), set())
                    self.assertEqual(
                        self.rights(self.new, each), {P.READ, P.UPDATE, P.DELETE}
                    )
                    self.assertEqual(
                        self.rights(self.colleague, each), {P.READ, P.UPDATE}
                    )

    def test_the_next_version_stays_with_the_new_creator(self):
        submit_admin_form(self.client, self.second, creator=self.new.pk)
        with self.assertRaises(PermissionError):
            self.write(self.former, "Not theirs any more")
        third = self.write(self.colleague, "Signed")
        self.assertEqual(third.creator, self.new)
        self.assertEqual(self.rights(self.former, third), set())

    def test_the_audit_trail_says_who_took_the_rights_away(self):
        before = list(AuditEvent.objects.values_list("pk", flat=True))
        submit_admin_form(self.client, self.second, creator=self.new.pk)
        entries = AuditEvent.objects.exclude(pk__in=before)
        self.assertEqual(
            {(e.action, e.user, e.object_pk, e.permission, e.actor) for e in entries},
            {
                ("revoke", self.former, str(version.pk), f"{verb}_document", self.admin)
                for version in self.versions
                for verb in ("create", "read", "update", "remove")
            },
        )

    def test_a_slug_that_the_new_creator_uses_is_replaced(self):
        taken = Document.objects.create(
            title="Lease", creator=self.new, slug=self.first.slug
        )
        submit_admin_form(self.client, self.second, creator=self.new.pk)
        self.assertEqual(self.owners(), [self.new, self.new])
        kept = self.second.slug
        for document in (taken, *self.versions):
            document.refresh_from_db()
        self.assertEqual(self.second.slug, kept)
        self.assertEqual(len({taken.slug, self.first.slug, self.second.slug, ""}), 4)

    def test_a_new_slug_wins_over_that_of_another_version(self):
        """One form can change the creator and the slug."""
        wanted = self.first.slug
        submit_admin_form(self.client, self.second, creator=self.new.pk, slug=wanted)
        self.assertEqual(self.owners(), [self.new, self.new])
        for version in self.versions:
            version.refresh_from_db()
        self.assertEqual(self.second.slug, wanted)
        self.assertNotIn(self.first.slug, (wanted, ""))

    def test_the_versions_are_those_of_the_stored_document(self):
        """One form can change the creator and the version tree."""
        submit_admin_form(
            self.client, self.second, creator=self.new.pk, version_tree_id=uuid4()
        )
        for version in self.versions:
            version.refresh_from_db()
            self.assertEqual(version.creator, self.new)
            self.assertEqual(self.rights(self.former, version), set())

    def test_a_version_of_somebody_else_stays_theirs(self):
        """In an earlier release a version belonged to its uploader."""
        Document.objects.filter(pk=self.second.pk).update(creator=self.colleague)
        DocumentService.change_creator(self.second, self.new)
        self.assertEqual(self.owners(), [self.former, self.new])
        self.assertEqual(self.rights(self.colleague, self.first), set())
        self.assertIn(P.UPDATE, self.rights(self.former, self.second))

    def test_rights_through_a_group_and_copies_stay(self):
        lawyers = Group.objects.create(name="Lawyers")
        lawyers.user_set.add(self.former)
        assign_perm("documents.read_document", lawyers, self.second)
        own = Corpus.objects.create(title="Own", creator=self.former)
        copy, _, _ = own.add_document(document=self.second, user=self.former)

        DocumentService.change_creator(self.second, self.new)
        self.assertEqual(self.rights(self.former, self.second), {P.READ})
        copy.refresh_from_db()
        self.assertEqual(copy.creator, self.former)

    def test_what_changes_nothing(self):
        submit_admin_form(self.client, self.second, title="Lease 2026")
        self.second.refresh_from_db()
        self.assertEqual(self.second.title, "Lease 2026")
        DocumentService.change_creator(self.second, self.former)
        self.assertEqual(self.owners(), [self.former, self.former])
        granted = self.second.documentuserobjectpermission_set.filter(user=self.former)
        self.assertEqual(granted.count(), 4)

    def test_a_document_that_changed_hands_before_can_be_repaired(self):
        """As the changelog says: to the former creator and back."""
        Document.objects.filter(pk=self.second.pk).update(creator=self.new)
        for user in (self.former, self.new):
            submit_admin_form(self.client, self.second, creator=user.pk)
        self.assertEqual(self.owners(), [self.new, self.new])
        for version in self.versions:
            self.assertEqual(self.rights(self.former, version), set())

    def test_a_version_cannot_come_before_itself(self):
        """The admin form can ask, and used to fail on every later version."""
        with self.assertRaisesMessage(AssertionError, "descendant of itself"):
            submit_admin_form(self.client, self.first, parent=self.second.pk)

    def test_the_form_warns_before_the_change(self):
        url = reverse("admin:documents_document_change", args=(self.second.pk,))
        self.assertContains(self.client.get(url), "moves every version")


@skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
class UploadDuringTheChangeTests(TwoVersions):
    """The former creator uploads a version while an administrator takes the document."""

    def setUp(self):
        self.enterContext(patch("opencontractserver.documents.signals.chain"))
        super().setUp()

    def at_once(self, first, second):
        """``second`` starts while ``first`` is not committed, and waits for it."""

        def elsewhere():
            try:
                second()
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                first()
                waiting = pool.submit(elsewhere)
                wait_for_a_blocked_query()
                self.assertFalse(waiting.done())
            waiting.result(timeout=10)

    def upload(self):
        self.write(self.former, "Signed")

    def change(self):
        DocumentService.change_creator(self.second, self.new)

    def assert_all_is_the_new_creators(self):
        self.assertEqual(self.owners(), [self.new] * 3)
        for version in Document.objects.filter(
            version_tree_id=self.first.version_tree_id
        ):
            self.assertEqual(self.rights(self.former, version), set())

    def test_an_upload_that_was_first(self):
        self.at_once(self.upload, self.change)
        self.assert_all_is_the_new_creators()

    def test_an_upload_that_was_second(self):
        """It was allowed when it started."""
        self.at_once(self.change, self.upload)
        self.assert_all_is_the_new_creators()
