"""What ``explain_access`` says about the rules in the app services.

``tests/architecture/test_explained_rules.py`` finds a rule that it does not know.
"""

from collections.abc import Callable
from typing import Any, ClassVar

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.test import TestCase, override_settings
from walls.models import AuditEvent

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import AnnotationLabel, LabelSet, Note
from opencontractserver.annotations.services import NoteService
from opencontractserver.badges.models import Badge
from opencontractserver.badges.services import BadgeService
from opencontractserver.conversations.services import ModeratorService
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services import CorpusActionService
from opencontractserver.documents.models import Document, IngestionSource
from opencontractserver.documents.services import IngestionSourceService
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.research.models import ResearchReport
from opencontractserver.research.services.research_reports import (
    ResearchReportService,
)
from opencontractserver.shared.audit_actor import acting_as
from opencontractserver.shared.refusals import Refusals
from opencontractserver.shared.services.authorization.explain import (
    explain_access,
    load_service_rules,
)
from opencontractserver.shared.services.authorization.other_rules import SERVICE_RULES
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.services import (
    CorpusAccessTokenService,
    WorkerAccountService,
)

User = get_user_model()

# Who may do what, among the owner, an editor of the corpus, a reader and a superuser.
EXPECTED: dict[str, dict[str, set[str]]] = {
    "corpuses.Corpus": {
        "start an extract in it": {"owner", "editor"},
        "run an analyzer on it": {"owner", "editor"},
        "publish documents in it": {"owner"},
        "write its description, have a logo drawn and choose another embedder": {
            "owner"
        },
        "issue upload tokens for it": {"owner", "admin"},
        "issue API keys for it": {"owner", "admin"},
        "appoint its moderators": {"owner"},
    },
    "corpuses.CorpusAction": {"change it": {"owner"}},
    "documents.Document": {"put an earlier version of it back": {"owner", "editor"}},
    "documents.IngestionSource": {"upload from it, change it and delete it": {"owner"}},
    "analyzer.Analysis": {
        "delete it with its results": {"owner"},
        "make it public": set(),
    },
    "extracts.Extract": {"run it": {"owner"}},
    "annotations.AnnotationLabel": {
        "rename it, for everything that has it": {"owner"},
        "delete it, with everything that has it": {"owner"},
    },
    "annotations.Note": {"change its text": {"owner"}},
    "badges.Badge": {
        "award it": {"owner"},  # The editor cannot read this one.
        "take it back from somebody": {"owner", "editor"},
    },
    "research.ResearchReport": {"cancel it": {"owner"}},
}


@override_settings(WALLS_ENFORCE_WALLS=True)
class ServiceRuleTests(TestCase):
    people: ClassVar[dict[str, Any]]
    rows: ClassVar[dict[str, Any]]

    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user("explained-owner")
        editor = User.objects.create_user("explained-editor")
        reader = User.objects.create_user("explained-reader")
        cls.people = {
            "owner": owner,
            "editor": editor,
            "reader": reader,
            "admin": User.objects.create_superuser("explained-admin", password="x"),
        }
        labels = LabelSet.objects.create(title="Terms", creator=owner)
        label = AnnotationLabel.objects.create(text="Rent", creator=owner)
        labels.annotation_labels.add(label)
        corpus = Corpus.objects.create(title="Deals", creator=owner, label_set=labels)
        document = corpus.add_document(
            document=Document.objects.create(title="Lease", creator=owner), user=owner
        )[0]
        for person, rights in ((editor, [P.CRUD]), (reader, [P.READ])):
            grant(person, corpus, rights)
            grant(person, document, rights)
        cls.rows = {
            "corpuses.Corpus": corpus,
            "corpuses.CorpusAction": CorpusAction.objects.create(
                name="Sum up",
                corpus=corpus,
                trigger=CorpusActionTrigger.ADD_DOCUMENT,
                task_instructions="Sum it up",
                creator=owner,
            ),
            "documents.Document": document,
            "documents.IngestionSource": IngestionSource.objects.create(
                name="Court", creator=owner
            ),
            "analyzer.Analysis": Analysis.objects.create(
                analyzer=Analyzer.objects.create(
                    id="explained", task_name="explained.task", creator=owner
                ),
                analyzed_corpus=corpus,
                creator=owner,
            ),
            "extracts.Extract": Extract.objects.create(
                name="Rents",
                corpus=corpus,
                fieldset=Fieldset.objects.create(name="Terms", creator=owner),
                creator=owner,
            ),
            "annotations.AnnotationLabel": label,
            "annotations.Note": Note.objects.create(
                title="To do", document=document, corpus=corpus, creator=owner
            ),
            "badges.Badge": Badge.objects.create(
                name="Reviewer",
                description="Reads a lot",
                icon="Star",
                badge_type="CORPUS",
                corpus=corpus,
                creator=owner,
            ),
            "research.ResearchReport": ResearchReport.objects.create(
                title="Rents", prompt="Rents?", corpus=corpus, creator=owner
            ),
        }

    def besides(self, label: str, person: Any) -> list[str]:
        return list(explain_access(person, self.rows[label], P.READ).besides)

    def test_every_service_rule_has_a_row_here(self):
        load_service_rules()
        found = {
            label: {rule.what for rule in rules}
            for label, rules in SERVICE_RULES.items()
        }
        self.assertEqual(found, {label: {*what} for label, what in EXPECTED.items()})

    def test_who_may(self):
        load_service_rules()
        for label, expected in EXPECTED.items():
            for rule in SERVICE_RULES[label]:
                line = f"{rule.what} ({rule.decided_by})"
                may = {
                    name
                    for name, person in self.people.items()
                    if f"may {line}" in self.besides(label, person)
                }
                with self.subTest(label, what=rule.what):
                    self.assertEqual(may, expected[rule.what])
                    visitor = self.besides(label, AnonymousUser())
                    self.assertIn(f"may not {line}", visitor)

    def test_the_services_answer_the_same(self):
        """For the rules that ``also_decides`` puts in other words than the service."""
        corpus = self.rows["corpuses.Corpus"]
        someone = self.people["reader"].pk

        def issue(person, row):
            account = WorkerAccountService.create_worker_account(
                self.people["admin"], name=f"Worker of {person}"
            )
            assert account.value is not None
            return CorpusAccessTokenService.create_token(
                person, worker_account_id=account.value.pk, corpus_id=row.pk
            )

        calls: dict[tuple[str, str], Callable[[Any, Any], Any]] = {
            ("corpuses.Corpus", "issue upload tokens for it"): issue,
            ("corpuses.Corpus", "appoint its moderators"): (
                lambda person, row: ModeratorService.dismiss(person, row.pk, someone)
            ),
            ("corpuses.CorpusAction", "change it"): (
                lambda person, row: CorpusActionService.update_action(
                    person, row.pk, name="Other"
                )
            ),
            ("documents.IngestionSource", "upload from it, change it and delete it"): (
                lambda person, row: IngestionSourceService.update(
                    person, row.pk, name="Other"
                )
            ),
            ("annotations.Note", "change its text"): (
                lambda person, row: NoteService.update_note(
                    person, row.pk, content="Other"
                )
            ),
            ("badges.Badge", "award it"): (
                lambda person, row: BadgeService.award(
                    person, row.pk, person.pk, corpus_pk=corpus.pk
                )
            ),
            ("research.ResearchReport", "cancel it"): (
                lambda person, row: ResearchReportService.cancel(person, row.pk)
            ),
        }
        for (label, what), call in calls.items():
            may = set()
            for name, person in self.people.items():
                with transaction.atomic():
                    if call(person, self.rows[label]).ok:
                        may.add(name)
                    transaction.set_rollback(True)
            with self.subTest(label, what=what):
                self.assertEqual(may, EXPECTED[label][what])

    def test_asking_leaves_no_record(self):
        for label in self.rows:
            refusals = Refusals()
            AuditEvent.objects.all().delete()
            with acting_as(self.people["reader"]), refusals.collecting():
                explain_access(self.people["reader"], self.rows[label], P.DELETE)
            refusals.store()
            self.assertFalse(AuditEvent.objects.exists(), label)
