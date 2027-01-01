"""What is left to somebody whose corpus now belongs to another person."""

from typing import Any

from django.contrib.auth.models import Group
from django.db.models.fields.files import FieldFile
from django.forms import MultiWidget
from django.test import TestCase
from django.urls import reverse
from walls.models import AuditEvent
from walls.shortcuts import assign_perm

from opencontractserver.corpuses.models import Corpus, CorpusAction
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.shared.services.authorization.corpus_actions import (
    triggered_actions,
)
from opencontractserver.tests.helpers import execute_as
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
        """Send the form as the browser would, with ``changes``."""
        data: dict[str, Any] = {}
        for field in self.client.get(self.url).context["adminform"].form:
            value = field.value()
            if value is None or value is False or isinstance(value, FieldFile):
                continue
            if isinstance(field.field.widget, MultiWidget):
                parts = field.field.widget.decompress(value) or []
                data |= {f"{field.html_name}_{n}": part for n, part in enumerate(parts)}
            else:
                data[field.html_name] = value
        response = self.client.post(self.url, data | changes)
        if response.status_code != 302:
            self.fail(response.context["adminform"].form.errors)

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
