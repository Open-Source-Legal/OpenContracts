"""What ``explain_access`` says about the rules in the app services.

``tests/architecture/test_explained_rules.py`` finds a rule that it does not know.
"""

from collections.abc import Callable
from typing import Any, ClassVar

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.test import TestCase, override_settings
from walls import barriers
from walls.models import AuditEvent

from config.graphql.annotation_serializers import AnnotationLabelSerializer
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import AnnotationLabel, LabelSet, Note
from opencontractserver.annotations.services import NoteService
from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.badges.services import BadgeService
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.conversations.services import ModeratorService
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
    CorpusFolder,
)
from opencontractserver.corpuses.services import (
    CorpusActionService,
    CorpusService,
    DocumentLifecycleService,
    FolderCRUDService,
)
from opencontractserver.document_imports.services import (
    ImportRefused,
    _import_target,
)
from opencontractserver.documents.document_service import DocumentService
from opencontractserver.documents.models import Document, IngestionSource
from opencontractserver.documents.services import (
    DocumentVersionService,
    IngestionSourceService,
)
from opencontractserver.documents.versioning import add_version
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService, MetadataService
from opencontractserver.research.models import ResearchReport
from opencontractserver.research.services.research_reports import (
    ResearchReportService,
)
from opencontractserver.shared.access_events import set_public
from opencontractserver.shared.audit_actor import acting_as
from opencontractserver.shared.refusals import Refusals
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.explain import (
    explain_access,
    load_service_rules,
)
from opencontractserver.shared.services.authorization.other_rules import SERVICE_RULES
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.services import (
    CorpusAccessTokenService,
    WorkerAccountService,
)

User = get_user_model()
ACCESS_LOG = "opencontractserver.shared.services.authorization"

# Who may do what, among the owner, an editor of the corpus, a reader and a superuser.
EXPECTED: dict[str, dict[str, set[str]]] = {
    "corpuses.Corpus": {
        "start an extract in it": {"owner", "editor"},
        "run an analyzer on it": {"owner", "editor"},
        "publish documents in it": {"owner"},
        "write its description, have a logo drawn and embed it anew": {"owner"},
        "issue upload tokens for it": {"owner", "admin"},
        "issue API keys for it": {"owner", "admin"},
        "appoint its moderators": {"owner"},
        "delete it, with what it knows about its documents": {"owner", "editor"},
        "run its actions": {"owner", "editor"},
        "read its memory": {"owner", "editor", "reader"},
        "change its memory": {"owner", "editor"},
        "see its moderators": {"owner", "admin"},
        "add labels to its label set": {"owner"},  # The set is not for the editor.
        "upload to it": {"owner", "editor"},
        "upload to it with annotations": {"owner", "editor"},
    },
    # The editor sees the action, but not what it has been told.
    "corpuses.CorpusAction": {"change it": {"owner"}, "start it": {"owner"}},
    "corpuses.CorpusFolder": {"delete it with the folders in it": {"owner", "editor"}},
    "documents.Document": {
        "put an earlier version back": {"owner", "editor"},
        "replace it": {"owner", "editor"},
        "open it, by itself or in a corpus": {"owner", "editor", "reader"},
        "change its metadata and its summary in a corpus": {"owner", "editor"},
        # It is in a corpus, and not in the trash.
        "delete it for good, while no corpus has it": set(),
        "get it back from the trash of a corpus": set(),
    },
    "documents.IngestionSource": {"upload from it, change it and delete it": {"owner"}},
    "analyzer.Analysis": {
        "delete it with its results": {"owner"},
        "make it public": set(),
    },
    "extracts.Column": {
        "delete it from an extraction schema, with its values": {"owner"},
        "delete it from the metadata of its corpus, with its values": set(),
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
    "conversations.Conversation": {
        "write in it": {"owner", "editor", "reader"},
        "moderate it": {"owner", "admin"},
        "delete it": {"owner", "admin"},
    },
    "conversations.ChatMessage": {
        "edit it": {"owner", "admin"},
        "delete it": {"owner", "admin"},
    },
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
        thread = Conversation.objects.create(
            title="Rents",
            conversation_type="thread",
            chat_with_corpus=corpus,
            creator=owner,
        )
        cls.rows = {
            "conversations.Conversation": thread,
            "conversations.ChatMessage": ChatMessage.objects.create(
                conversation=thread, msg_type="HUMAN", content="Hello", creator=owner
            ),
            "corpuses.Corpus": corpus,
            "corpuses.CorpusAction": CorpusAction.objects.create(
                name="Sum up",
                corpus=corpus,
                trigger=CorpusActionTrigger.ADD_DOCUMENT,
                task_instructions="Sum it up",
                creator=owner,
            ),
            "corpuses.CorpusFolder": CorpusFolder.objects.create(
                name="Leases", corpus=corpus, creator=owner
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
            "extracts.Column": Column.objects.create(
                name="Rent",
                query="Rent?",
                output_type="str",
                fieldset=(
                    terms := Fieldset.objects.create(name="Terms", creator=owner)
                ),
                creator=owner,
            ),
            "extracts.Extract": Extract.objects.create(
                name="Rents", corpus=corpus, fieldset=terms, creator=owner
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
        found = {label: {*rules} for label, rules in SERVICE_RULES.items()}
        self.assertEqual(found, {label: {*what} for label, what in EXPECTED.items()})

    def test_who_may(self):
        load_service_rules()
        for label, expected in EXPECTED.items():
            for rule in SERVICE_RULES[label].values():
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

    @override_settings(AUDIT_OPENS=True)
    def test_asking_leaves_no_record(self):
        for label in self.rows:
            for name in ("owner", "reader"):
                refusals = Refusals()
                AuditEvent.objects.all().delete()
                person = self.people[name]
                with (
                    acting_as(person),
                    refusals.collecting(),
                    self.assertNoLogs(ACCESS_LOG),
                ):
                    explain_access(person, self.rows[label], P.DELETE)
                refusals.store()
                self.assertFalse(AuditEvent.objects.exists(), label)

    def test_asking_changes_nothing_about_the_rules(self):
        load_service_rules()
        before = {label: {*rules} for label, rules in SERVICE_RULES.items()}
        explain_access(
            self.people["owner"], self.people["owner"], P.READ
        )  # No service has a rule about these.
        load_service_rules()
        self.assertEqual(
            {label: {*rules} for label, rules in SERVICE_RULES.items()}, before
        )


@override_settings(WALLS_ENFORCE_WALLS=True)
class SituationTests(TestCase):
    """What the service does decides, in cases where the right to the row is not all."""

    def setUp(self):
        self.owner, self.editor, self.other = (
            User.objects.create_user(f"case-{name}")
            for name in ("owner", "ed", "other")
        )
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)
        grant(self.editor, self.corpus, [P.CRUD])

    def file(self, title: str = "Lease", corpus: Any = None) -> Document:
        row = Document.objects.create(title=title, creator=self.owner)
        return (corpus or self.corpus).add_document(document=row, user=self.owner)[0]

    def check(self, person: Any, row: Any, what: str, done: Callable[[], Any]) -> bool:
        """What it says about ``what`` is what happens. Nothing of that stays."""
        row = type(row)._base_manager.get(pk=row.pk)
        besides = explain_access(person, row, P.DELETE).besides
        (line,) = (each for each in besides if f" {what} (" in each)
        says = line.startswith("may ") and not line.startswith("may not")
        with transaction.atomic():
            happens = bool(done())
            transaction.set_rollback(True)
        self.assertEqual(says, happens, line)
        return says

    def test_the_memory_of_a_corpus(self):
        for person, expected in ((self.owner, True), (self.other, False)):
            says = self.check(
                person,
                self.corpus,
                "read its memory",
                lambda: BaseService.get_or_none(Corpus, self.corpus.pk, person),
            )
            self.assertIs(says, expected)

    def test_publishing_in_a_public_corpus(self):
        set_public(Corpus.objects.filter(pk=self.corpus.pk), True)
        self.corpus.refresh_from_db()
        for person, expected in ((self.editor, True), (self.other, False)):

            def publish():
                try:
                    return _import_target(person, self._gid(self.corpus), True)
                except ImportRefused:
                    return None

            says = self.check(person, self.corpus, "publish documents in it", publish)
            self.assertIs(says, expected)

    @staticmethod
    def _gid(corpus: Corpus) -> str:
        return to_global_id("CorpusType", corpus.pk)

    def test_deleting_a_folder(self):
        top, below = CorpusFolder(name="Top"), CorpusFolder(name="Below")
        for folder in (top, below):
            folder.corpus, folder.creator = self.corpus, self.owner
            folder.parent = top if folder is below else None
            folder.save()

        def delete():
            folder = CorpusFolder.objects.get(pk=top.pk)
            return FolderCRUDService.delete_folder(self.owner, folder, False)[0]

        what = "delete it with the folders in it"
        self.assertTrue(self.check(self.owner, top, what, delete))
        barriers.hold("Hold", [below], ["corpuses.remove_corpusfolder"])
        self.assertFalse(self.check(self.owner, top, what, delete))

    def test_deleting_a_document(self):
        what = "delete it for good, while no corpus has it"
        alone = Document.objects.create(title="Draft", creator=self.owner)
        later = Document.objects.create(title="2", creator=self.owner, parent=alone)

        def delete(row):
            return lambda: DocumentService.delete_documents(self.owner, [row.pk])

        self.assertTrue(self.check(self.owner, alone, what, delete(alone)))
        barriers.hold("Hold", [later], ["documents.remove_document"])
        self.assertFalse(self.check(self.owner, alone, what, delete(alone)))
        filed = self.file()
        self.assertFalse(self.check(self.owner, filed, what, delete(filed)))

    def test_deleting_a_corpus(self):
        what = "delete it, with what it knows about its documents"

        def delete(row):
            pk = row.pk
            return lambda: CorpusService.delete_corpus_by_id(self.owner, pk).ok

        self.assertTrue(self.check(self.owner, self.corpus, what, delete(self.corpus)))
        own = Corpus.get_or_create_personal_corpus(self.owner)
        self.assertFalse(self.check(self.owner, own, what, delete(own)))
        memory = Document.objects.create(title="Memory", creator=self.owner)
        Corpus.objects.filter(pk=self.corpus.pk).update(memory_document=memory)
        self.corpus.refresh_from_db()
        barriers.hold("Hold", [memory], ["documents.remove_document"])
        self.assertFalse(self.check(self.owner, self.corpus, what, delete(self.corpus)))

    def test_deleting_a_metadata_field(self):
        """The editor of the corpus has no grant on the document with a value."""
        document = self.file()
        field = MetadataService.create_column(
            self.owner, self.corpus.pk, name="Court", data_type="STRING"
        ).value
        assert field is not None
        MetadataService.set_value(self.owner, document, field, "Delaware")
        what = "delete it from the metadata of its corpus, with its values"

        def delete():
            return MetadataService.delete_column(self.editor, field.pk).ok

        self.assertTrue(self.check(self.editor, field, what, delete))
        extract = Extract.objects.create(
            name="E", corpus=self.corpus, fieldset=field.fieldset, creator=self.owner
        )
        Datacell.objects.create(
            extract=extract,
            column=field,
            document=document,
            data_definition="STRING",
            creator=self.owner,
        )
        self.assertFalse(self.check(self.editor, field, what, delete))

    def test_taking_a_badge_back(self):
        badge = Badge.objects.create(
            name="Reviewer",
            description="Reads a lot",
            icon="Star",
            badge_type="CORPUS",
            corpus=self.corpus,
            creator=self.owner,
        )
        award = UserBadge.objects.create(
            user=self.other, badge=badge, corpus=self.corpus, awarded_by=self.owner
        )

        def revoke():
            return BadgeService.revoke(self.owner, award.pk).ok

        what = "take it back from somebody"
        self.assertTrue(self.check(self.owner, badge, what, revoke))
        barriers.hold("Hold", [badge], ["badges.update_badge"])
        self.assertFalse(self.check(self.owner, badge, what, revoke))

    def test_an_earlier_version(self):
        first = self.file()
        path = first.path_records.get(is_current=True)
        add_version(path, self.owner, title="Lease", file_type="text/plain")
        for version in (first, Document.objects.get(parent=first)):
            says = self.check(
                self.owner,
                version,
                "put an earlier version back",
                lambda: DocumentVersionService.can_restore(
                    self.owner, version, self.corpus.pk
                ),
            )
            self.assertTrue(says)

    def test_the_trash(self):
        document = self.file()
        what = "get it back from the trash of a corpus"

        def restore():
            return DocumentLifecycleService.restore_by_id(
                self.owner, document.pk, self.corpus.pk
            ).ok

        self.assertFalse(self.check(self.owner, document, what, restore))
        DocumentLifecycleService.soft_delete_document(self.owner, document, self.corpus)
        self.assertTrue(self.check(self.owner, document, what, restore))

    def test_labels_are_up_to_whoever_may_change_the_set(self):
        """The corpus can be closed to them, and its editor may have no say in the set."""
        labels = LabelSet.objects.create(title="Mine", creator=self.other)
        Corpus.objects.filter(pk=self.corpus.pk).update(label_set=labels)

        def add():
            data = {
                "text": "Rent",
                "label_type": "TOKEN_LABEL",
                "creator_id": person.pk,
            }
            new = AnnotationLabelSerializer(data=data)
            return LabelService.add_to_set(person, labels.pk, new).ok

        what = "add labels to its label set"
        for person, expected in ((self.other, True), (self.editor, False)):
            self.assertIs(self.check(person, self.corpus, what, add), expected)

    def test_deleting_a_column_under_a_hold_on_changes(self):
        column = Column.objects.create(
            name="Rent",
            query="Rent?",
            output_type="str",
            fieldset=Fieldset.objects.create(name="Terms", creator=self.owner),
            creator=self.owner,
        )
        what = "delete it from an extraction schema, with its values"

        def delete():
            return ExtractService.delete_column(self.owner, column.pk).ok

        self.assertTrue(self.check(self.owner, column, what, delete))
        barriers.hold("Hold", [column], ["extracts.update_column"])
        self.assertFalse(self.check(self.owner, column, what, delete))

    def test_an_earlier_version_that_is_closed_to_the_editor(self):
        first = self.file()
        path = first.path_records.get(is_current=True)
        now, _ = add_version(path, self.owner, title="Lease", file_type="text/plain")
        grant(self.editor, now, [P.CRUD])
        for version, expected in ((first, False), (now, True)):
            says = self.check(
                self.editor,
                version,
                "put an earlier version back",
                lambda: DocumentVersionService.can_restore(
                    self.editor, version, self.corpus.pk
                )
                and BaseService.get_or_none(Document, version.pk, self.editor),
            )
            self.assertIs(says, expected)

    def test_an_action_that_is_switched_off(self):
        action = CorpusAction.objects.create(
            name="Sum up",
            corpus=self.corpus,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            task_instructions="Sum it up",
            creator=self.owner,
            disabled=True,
        )
        says = self.check(
            self.owner,
            action,
            "start it",
            lambda: CorpusActionService.batch_run_on_corpus(self.owner, action.pk).ok,
        )
        self.assertFalse(says)
