"""Publication, group membership and account roles are in the audit trail.

They change who can open what as much as a grant or a wall does, and neither says so.
"""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.admin import site
from django.contrib.auth.models import Group
from django.db import connection, transaction
from django.test import RequestFactory, TransactionTestCase
from django.urls import reverse
from walls.models import AuditEvent

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.agents.services import AgentConfigurationService
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.constants.permissioning import (
    ACCOUNT_CHANGED,
    AUDIT_ACTIONS,
    GROUP_JOINED,
    GROUP_LEFT,
    MADE_PRIVATE,
    MADE_PUBLIC,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.document_imports.services import import_document_for_user
from opencontractserver.documents.document_service import DocumentService
from opencontractserver.shared.audit_actor import acting_as
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import wait_for_a_blocked_query
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.utils.sharing import make_analysis_public

# Where every entry is written, for a trail that cannot be.
RECORD = "opencontractserver.shared.access_events._record"


class AccessEventCase(NamesTestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("site-admin", password="x")
        self.clear()

    def clear(self):
        AuditEvent.objects.all().delete()

    def events(self, *fields) -> list[Any]:
        """What was recorded since the last time, oldest first."""
        rows = AuditEvent.objects.filter(action__in=AUDIT_ACTIONS).order_by("pk")
        found = list(rows.values_list(*fields))
        self.clear()
        return found


class PublicationTests(AccessEventCase):
    WHAT = ("action", "actor", "content_type__model", "object_pk")

    def show(self, user, is_public):
        self.client.force_login(user)
        # The transaction of a test commits late. Over HTTP it does within the request.
        with acting_as(user), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/graphql/",
                {
                    "query": """mutation ($id: ID!, $public: Boolean!) {
                        setCorpusVisibility(corpusId: $id, isPublic: $public) { ok }
                    }""",
                    "variables": {"id": self.gid(self.corpus), "public": is_public},
                },
                content_type="application/json",
            )
        return response.json()["data"]["setCorpusVisibility"]["ok"]

    def test_opening_and_closing_a_corpus_names_who_did_it(self):
        """A task does the publishing. The entry names the person who asked for it."""
        grant(self.colleague, self.corpus, [P.READ, P.PERMISSION])
        self.clear()
        place = ("corpus", str(self.corpus.pk))
        with self.assertLogs(BaseService.__module__, "INFO") as logs:
            self.assertTrue(self.show(self.colleague, True))
        self.assertEqual(
            self.events(*self.WHAT), [(MADE_PUBLIC, self.colleague.pk, *place)]
        )
        self.assertIn(
            f"Published Corpus(id={self.corpus.pk}) by user={self.colleague.pk}",
            "\n".join(logs.output),
        )
        self.assertTrue(self.show(self.owner, False))
        self.assertEqual(
            self.events(*self.WHAT), [(MADE_PRIVATE, self.owner.pk, *place)]
        )

    def test_nothing_is_recorded_unless_the_flag_changes(self):
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        corpus.title = "Renamed"
        corpus.save()
        corpus.save(update_fields=["title"])
        self.assertEqual(self.events("action"), [])
        opened = Corpus.objects.create(title="Open", creator=self.owner, is_public=True)
        self.assertEqual(
            self.events("action", "object_pk"), [(MADE_PUBLIC, str(opened.pk))]
        )
        opened.save()
        self.assertEqual(self.events("action"), [])

    def test_no_corpus_is_open_without_an_entry(self):
        with patch(RECORD, side_effect=RuntimeError), self.assertRaises(RuntimeError):
            Corpus.objects.create(title="Open", creator=self.owner, is_public=True)
        self.assertFalse(Corpus.objects.filter(title="Open").exists())

    def test_saving_a_new_corpus_again_leaves_its_entry(self):
        """The row went with the transaction, but the object has kept its ID."""
        corpus = Corpus(title="Open", creator=self.owner, is_public=True)
        with patch(RECORD, side_effect=RuntimeError), self.assertRaises(RuntimeError):
            corpus.save()
        corpus.save()
        self.assertTrue(Corpus.objects.get(title="Open").is_public)
        self.assertEqual(self.events("action"), [(MADE_PUBLIC,)])

    def upload(self, title, text="Rent is due monthly.", **options):
        """As the upload form does. The entry is about the document in the corpus."""
        result = import_document_for_user(
            user=self.owner,
            file_bytes=text.encode(),
            filename=f"{title}.txt",
            title=title,
            description="",
            add_to_corpus_id=self.gid(self.corpus),
            **options,
        )
        self.assertIsNone(result.error)
        return result.document

    def test_a_document_that_is_uploaded_as_public(self):
        self.upload("Internal")
        self.assertEqual(self.events("action"), [])
        opened = self.upload("Notice", make_public=True)
        self.assertTrue(opened.is_public)
        self.assertEqual(
            self.events("action", "content_type__model", "object_pk"),
            [(MADE_PUBLIC, "document", str(opened.pk))],
        )

    def test_each_version_that_is_uploaded_as_public(self):
        """A new version starts out private, so opening it is a decision of its own."""
        put = partial(self.corpus.import_content, user=self.owner, path="/notice.txt")
        first, _, _ = put(content=b"Draft", is_public=True)
        second, _, _ = put(content=b"Final", is_public=True)
        put(content=b"Internal")
        self.assertEqual(
            self.events("action", "object_pk"),
            [(MADE_PUBLIC, str(first.pk)), (MADE_PUBLIC, str(second.pk))],
        )

    def test_a_document_that_is_opened_without_new_content(self):
        put = partial(
            self.corpus.import_content,
            user=self.owner,
            path="/notice.txt",
            content=b"Final",
            skip_if_unchanged=True,
        )
        document, _, _ = put()
        self.assertEqual(self.events("action"), [])
        for _ in range(2):
            put(is_public=True)
        self.assertEqual(
            self.events("action", "object_pk"), [(MADE_PUBLIC, str(document.pk))]
        )

    def test_a_document_outside_a_corpus(self):
        create = partial(
            DocumentService.create_document, self.owner, b"Rent", "a.txt", "Notice"
        )
        create()
        self.assertEqual(self.events("action"), [])
        document, _ = create(is_public=True)
        assert document is not None
        self.assertEqual(
            self.events("action", "object_pk"), [(MADE_PUBLIC, str(document.pk))]
        )

    def test_a_public_corpus_speaks_for_its_documents(self):
        self.assertTrue(self.show(self.owner, True))
        self.clear()
        self.assertTrue(self.upload("Notice", make_public=True).is_public)
        self.assertEqual(self.events("action"), [])

    def test_an_agent(self):
        write = AgentConfigurationService
        agent = write.create_agent(
            self.admin,
            name="Helper",
            description="",
            system_instructions="Answer.",
            scope="GLOBAL",
            is_public=True,
        ).value
        assert agent is not None
        for is_public in (True, False, None, True):
            write.update_agent(self.admin, agent, is_public=is_public)
        about = ("agentconfiguration", str(agent.pk))
        self.assertEqual(
            self.events("action", "content_type__model", "object_pk"),
            [(action, *about) for action in (MADE_PUBLIC, MADE_PRIVATE, MADE_PUBLIC)],
        )

    def test_an_agent_that_somebody_else_has_just_opened(self):
        """An older copy does not close it again."""
        agent = AgentConfiguration.objects.create(
            name="Helper",
            system_instructions="Answer.",
            scope="GLOBAL",
            is_public=False,
            creator=self.admin,
        )
        older = AgentConfiguration.objects.get(pk=agent.pk)
        write = AgentConfigurationService
        self.assertTrue(write.update_agent(self.admin, agent, is_public=True).ok)
        self.assertTrue(write.update_agent(self.admin, older, name="Guide").ok)
        self.assertTrue(write.update_agent(self.admin, older, is_public=True).ok)
        agent.refresh_from_db()
        self.assertEqual((agent.name, agent.is_public), ("Guide", True))
        self.assertEqual(self.events("action"), [(MADE_PUBLIC,)])

    def test_an_analysis(self):
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="falcon", description="x", task_name="t", creator=self.owner
            ),
            analyzed_corpus=self.corpus,
            creator=self.owner,
        )
        for expected in (1, 0):
            self.assertTrue(make_analysis_public(analysis.pk)["ok"])
            self.assertEqual(
                self.events(*self.WHAT),
                [(MADE_PUBLIC, None, "analysis", str(analysis.pk))] * expected,
            )


@skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
class RaceTests(TransactionTestCase):
    def test_a_role_that_an_older_copy_brings_back_leaves_an_entry(self):
        User.objects.create_superuser("race-admin", password="x")
        current, older = (User.objects.get(username="race-admin") for _ in range(2))
        AuditEvent.objects.all().delete()

        def save():
            try:
                older.save()
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                current.is_superuser = False
                current.save()
                second = pool.submit(save)
                wait_for_a_blocked_query()
            second.result(timeout=10)
        self.assertTrue(User.objects.get(pk=current.pk).is_superuser)
        changes = AuditEvent.objects.filter(action=ACCOUNT_CHANGED).order_by("pk")
        self.assertEqual(
            list(changes.values_list("detail", flat=True)),
            [{"is_superuser": False}, {"is_superuser": True}],
        )

    def test_two_tasks_that_publish_one_analysis_leave_one_entry(self):
        owner = User.objects.create_user("race-owner")
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="race", description="x", task_name="t", creator=owner
            ),
            analyzed_corpus=Corpus.objects.create(title="Matter", creator=owner),
            creator=owner,
        )

        def publish():
            try:
                return make_analysis_public(analysis.pk)["ok"]
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                self.assertTrue(make_analysis_public(analysis.pk)["ok"])
                second = pool.submit(publish)
                wait_for_a_blocked_query()
            self.assertTrue(second.result(timeout=10))
        opened = AuditEvent.objects.filter(action=MADE_PUBLIC)
        self.assertEqual(
            list(opened.values_list("object_pk", flat=True)), [str(analysis.pk)]
        )


class MembershipTests(AccessEventCase):
    def test_joining_and_leaving_a_group(self):
        team, other = (Group.objects.create(name=name) for name in ("Deal", "Other"))
        what = ("action", "actor", "user", "group")
        joined, left = (
            [(action, self.admin.pk, self.colleague.pk, team.pk)]
            for action in (GROUP_JOINED, GROUP_LEFT)
        )
        groups, people = self.colleague.groups, team.user_set
        groups.clear()
        self.clear()
        with acting_as(self.admin):
            for add, take_out in (
                (lambda: groups.add(team), lambda: groups.remove(team)),
                (lambda: people.add(self.colleague), people.clear),
                (lambda: groups.set([team]), groups.clear),
            ):
                add()
                self.assertEqual(self.events(*what), joined)
                add()
                self.assertEqual(self.events(*what), [])
                take_out()
                self.assertEqual(self.events(*what), left)
                take_out()
                self.assertEqual(self.events(*what), [])
            groups.add(team, other)
        self.assertEqual(len(self.events("pk")), 2)

    def test_an_entry_outlives_the_account_and_the_group(self):
        team = Group.objects.create(name="Deal")
        self.colleague.groups.add(team)
        name = str(self.colleague)
        team.delete()
        self.colleague.delete()
        self.assertIn(
            (None, None, name, {"group": "Deal"}),
            self.events("user", "group", "principal_repr", "detail"),
        )


class AccountTests(AccessEventCase):
    WHAT = ("action", "actor", "user", "detail")

    def test_roles_and_deactivation(self):
        account = User.objects.get(pk=self.colleague.pk)
        with acting_as(self.admin):
            for change in (
                {"is_superuser": True, "is_staff": True},
                {"is_superuser": False},
                {"is_active": False},
                {"is_active": True, "is_staff": False},
            ):
                for flag, held in change.items():
                    setattr(account, flag, held)
                account.save()
                self.assertEqual(
                    self.events(*self.WHAT),
                    [(ACCOUNT_CHANGED, self.admin.pk, account.pk, change)],
                )
            account.name = "Somebody"
            account.save()
            account.save(update_fields=["name"])
            self.assertEqual(self.events("pk"), [])
            account.is_staff = True
            account.save(update_fields=["is_staff"])
            self.assertEqual(self.events("detail"), [({"is_staff": True},)])

    def test_no_role_changes_without_an_entry(self):
        account = User.objects.get(pk=self.colleague.pk)
        account.is_superuser = True
        with patch(RECORD, side_effect=RuntimeError), self.assertRaises(RuntimeError):
            account.save()
        self.assertFalse(User.objects.get(pk=account.pk).is_superuser)

    def test_new_accounts(self):
        def recorded(account):
            rows = [
                detail
                for user, action, detail in self.events("user", "action", "detail")
                if user == account.pk and action == ACCOUNT_CHANGED
            ]
            return rows

        self.assertEqual(recorded(User.objects.create_user("reader")), [])
        roles = {"is_superuser": True, "is_staff": True}
        admin = User.objects.create_superuser("second-admin", password="x")
        self.assertEqual(recorded(admin), [roles])

    def test_the_admin_site_offers_them_as_a_filter(self):
        self.colleague.is_staff = True
        self.colleague.save()
        self.client.force_login(self.admin)
        url = reverse("admin:walls_auditevent_changelist")
        page = self.client.get(url, {"action": ACCOUNT_CHANGED})
        self.assertEqual(page.context["cl"].result_count, 1)
        request = RequestFactory().get(url)
        request.user = self.admin
        action: Any = site.get_model_admin(AuditEvent).get_list_filter(request)[0]
        offered = dict(action.lookups(action, request, None))
        self.assertLessEqual(AUDIT_ACTIONS.items(), offered.items())
