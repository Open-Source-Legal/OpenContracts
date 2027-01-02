"""One table for all access policies: does every list agree with every check?

``policies.POLICIES`` holds the rule of each model that answers for access. The rows
built here cover all of them, so a new policy without a row fails
``test_every_policy_has_a_row``.
"""

from importlib import import_module
from io import StringIO
from typing import Any, ClassVar
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from walls import barriers
from walls.models import AuditEvent
from walls.shortcuts import assign_perm

from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    AuthorityFrontier,
    AuthorityKeyEquivalence,
    AuthorityNamespace,
    CorpusReference,
    Embedding,
    LabelSet,
    Note,
    NoteRevision,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.constants.permissioning import READ_REFUSED, WRITE_REFUSED
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationVote,
    CorpusModerator,
    MessageVote,
    ModerationAction,
    UserReputation,
)
from opencontractserver.conversations.services.conversation_service import (
    ConversationService,
)
from opencontractserver.corpuses.models import (
    Artifact,
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusActionTemplate,
    CorpusActionTrigger,
    CorpusCategory,
    CorpusFolder,
    CorpusGroup,
    CorpusVote,
)
from opencontractserver.corpuses.services.artifact_service import ArtifactService
from opencontractserver.documents.models import (
    Document,
    DocumentAnalysisRow,
    DocumentPath,
    DocumentRelationship,
    DocumentSummaryRevision,
    IngestionSource,
)
from opencontractserver.documents.services import DocumentRelationshipService
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.feedback.models import UserFeedback
from opencontractserver.notifications.models import Notification
from opencontractserver.research.models import ResearchReport
from opencontractserver.shared.request_memo import deciding
from opencontractserver.shared.services import authorization
from opencontractserver.shared.services.authorization.actions import CRUD, VERBS, allows
from opencontractserver.shared.services.authorization.explain import (
    OTHER_RULES,
    explain_access,
)
from opencontractserver.shared.services.authorization.policies import (
    POLICIES,
    STANDARD,
    allowed,
    can,
    policy_for,
    rights,
    visible,
)
from opencontractserver.shared.services.authorization.roles import (
    is_creator,
    owned_rows,
    site_admin,
)
from opencontractserver.shared.services.authorization.standard import (
    has_own_rights,
    rows_by_own_rights,
)
from opencontractserver.shared.services.authorization.wall_cover import (
    _ABOUT_A_MATTER,
    matters_of,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as, shown_rights
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import Assignment, UserExport, UserImport
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

ACTIONS = (P.READ, P.CREATE, P.UPDATE, P.DELETE, P.COMMENT, P.CRUD)

# Open to everyone, and to everyone who is signed in.
FOR_ALL = {"corpuses.corpuscategory"}
CATALOG = FOR_ALL | {"corpuses.corpusactiontemplate"}
# Run by superusers, and closed to everyone else.
REGISTRY = {
    "annotations.authorityfrontier",
    "annotations.authoritykeyequivalence",
    "annotations.authoritynamespace",
}
# Rows of the table below that have nothing to do with its corpus.
INDEPENDENT = {
    *CATALOG,
    *(label for label, policy in POLICIES.items() if policy is STANDARD),
    "extracts.column",
    "extracts.fieldset",
    "notifications.notification",
    "users.assignment",
    "users.user",
} - {"corpuses.corpus", "documents.document"}


def build_rows(corpus, documents, creator) -> dict[str, Any]:
    """One row of every model with a policy, all about ``corpus``."""
    source, target = documents
    common = {"creator": creator}
    fieldset = Fieldset.objects.create(name="Fields", **common)
    extract = Extract.objects.create(
        name="Extract", corpus=corpus, fieldset=fieldset, **common
    )
    column = Column.objects.create(
        name="Column", fieldset=fieldset, output_type="str", **common
    )
    annotation = Annotation.objects.create(
        document=source, corpus=corpus, raw_text="text", **common
    )
    thread = Conversation.objects.create(
        title="Thread",
        chat_with_corpus=corpus,
        conversation_type="thread",
        **common,
    )
    agent = AgentConfiguration.objects.create(
        name=f"Agent {creator.pk}",
        system_instructions="x",
        scope="CORPUS",
        corpus=corpus,
        **common,
    )
    action = CorpusAction.objects.create(
        name="Action",
        corpus=corpus,
        fieldset=fieldset,
        trigger=CorpusActionTrigger.ADD_DOCUMENT,
        **common,
    )
    analyzer = Analyzer.objects.create(
        id=f"task.analyzer.{creator.pk}", task_name=f"tasks.{creator.pk}", **common
    )
    message = ChatMessage.objects.create(
        conversation=thread, msg_type="HUMAN", content="x", **common
    )
    note = Note.objects.create(title="Note", document=source, corpus=corpus, **common)
    badge = Badge.objects.create(
        name=f"Closer {creator.pk}",
        description="x",
        icon="Trophy",
        badge_type="CORPUS",
        corpus=corpus,
        **common,
    )
    rows = [
        corpus,
        Analysis.objects.create(analyzer=analyzer, analyzed_corpus=corpus, **common),
        annotation,
        extract,
        thread,
        agent,
        action,
        creator,
        AgentActionResult.objects.create(
            corpus_action=action, document=source, **common
        ),
        CorpusReference.objects.create(
            corpus=corpus,
            reference_type="DOCUMENT",
            source_annotation=annotation,
            target_document=target,
            **common,
        ),
        LabelSet.objects.create(title="Labels", corpus=corpus, **common),
        note,
        NoteRevision.objects.create(note=note, author=creator, version=100),
        Relationship.objects.create(document=source, corpus=corpus, **common),
        message,
        CorpusActionTemplate.objects.create(
            name=f"Template {creator.pk}",
            task_instructions="x",
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            **common,
        ),
        CorpusFolder.objects.create(
            name=f"Folder {creator.pk}", corpus=corpus, **common
        ),
        DocumentAnalysisRow.objects.create(document=source, extract=extract, **common),
        DocumentRelationship.objects.create(
            source_document=source,
            target_document=target,
            corpus=corpus,
            relationship_type="NOTES",
            **common,
        ),
        Datacell.objects.create(
            extract=extract,
            column=column,
            document=source,
            data_definition="str",
            **common,
        ),
        UserFeedback.objects.create(commented_annotation=annotation, **common),
        ResearchReport.objects.create(corpus=corpus, prompt="x", **common),
        fieldset,
        column,
        Artifact.objects.create(corpus=corpus, template="x", **common),
        badge,
        UserBadge.objects.create(user=creator, badge=badge, corpus=corpus),
        DocumentSummaryRevision.objects.create(
            document=source, corpus=corpus, author=creator, version=creator.pk
        ),
        Notification.objects.create(
            recipient=creator, notification_type="REPLY", conversation=thread
        ),
        Assignment.objects.create(
            assignor=creator, assignee=creator, document=source, corpus=corpus
        ),
        AuthorityNamespace.objects.create(prefix=f"policy-{creator.pk}"),
        AuthorityFrontier.objects.create(canonical_key=f"policy-{creator.pk}:1"),
        AuthorityKeyEquivalence.objects.create(
            from_key=f"policy-{creator.pk}:1", to_key=f"policy-{creator.pk}:2"
        ),
        CorpusActionExecution.objects.create(
            corpus_action=action,
            corpus=corpus,
            document=source,
            action_type="fieldset",
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            queued_at=timezone.now(),
            **common,
        ),
        ModerationAction.objects.create(
            conversation=thread,
            action_type="lock_thread",
            moderator=creator,
            reason="About the price",
            **common,
        ),
        CorpusModerator.objects.create(
            corpus=corpus,
            user=User.objects.create_user(f"moderator-for-{creator.pk}"),
            permissions=["lock_threads"],
            **common,
        ),
        UserReputation.objects.create(user=creator, corpus=corpus, **common),
        CorpusCategory.objects.create(name=f"Category {creator.pk}", **common),
        DocumentPath.objects.get(corpus=corpus, document=source),
        # What follows the standard rule.
        source,
        analyzer,
        GremlinEngine.objects.create(url="https://example.com", **common),
        AnnotationLabel.objects.create(text="Label", **common),
        Embedding.objects.create(annotation=annotation, embedder_path="x", **common),
        StructuralAnnotationSet.objects.create(
            content_hash=f"hash-{creator.pk}", is_public=False, **common
        ),
        ConversationVote.objects.create(
            conversation=thread, vote_type="upvote", **common
        ),
        MessageVote.objects.create(message=message, vote_type="upvote", **common),
        CorpusVote.objects.create(corpus=corpus, vote_type="upvote", **common),
        CorpusGroup.objects.create(title="Group", **common),
        IngestionSource.objects.create(name=f"Source {creator.pk}", **common),
        UserExport.objects.create(**common),
        UserImport.objects.create(**common),
    ]
    return {row._meta.label_lower: row for row in rows}


class PolicyCase(TestCase):
    owner: ClassVar[Any]
    colleague: ClassVar[Any]
    member: ClassVar[Any]
    stranger: ClassVar[Any]
    superuser: ClassVar[Any]
    former: ClassVar[Any]
    corpus: ClassVar[Corpus]
    documents: ClassVar[list[Document]]
    rows: ClassVar[dict[str, Any]]
    former_rows: ClassVar[dict[str, Any]]

    @classmethod
    def setUpTestData(cls):
        for name in ("owner", "colleague", "member", "stranger", "former"):
            user = User.objects.create_user(f"policy-{name}", password="x")
            User.objects.filter(pk=user.pk).update(is_profile_public=False)
            setattr(cls, name, User.objects.get(pk=user.pk))
        cls.superuser = User.objects.create_superuser("policy-super", password="x")
        cls.corpus = Corpus.objects.create(title="Matter", creator=cls.owner)
        cls.documents = [
            Document.objects.create(title=f"Document {n}", creator=cls.owner)
            for n in range(2)
        ]
        for document in cls.documents:
            DocumentPath.objects.create(
                document=document,
                corpus=cls.corpus,
                creator=cls.owner,
                path=f"/{document.pk}",
                version_number=1,
                is_current=True,
                is_deleted=False,
            )
        set_permissions_for_obj_to_user(cls.colleague, cls.corpus, [P.READ])
        team = Group.objects.create(name="Litigation")
        cls.member.groups.add(team)
        assign_perm("read_corpus", team, cls.corpus)
        cls.rows = build_rows(cls.corpus, cls.documents, cls.owner)
        cls.corpus.label_set = cls.rows["annotations.labelset"]
        cls.corpus.save(update_fields=["label_set"])
        # Rows written by someone who has since lost the corpus.
        cls.former_rows = build_rows(cls.corpus, cls.documents, cls.former)

    def users(self):
        return {
            "owner": self.owner,
            "colleague": self.colleague,
            "member": self.member,
            "stranger": self.stranger,
            "superuser": self.superuser,
            "former": self.former,
            "visitor": AnonymousUser(),
        }

    def readable(self, user, rows) -> set[str]:
        return {label for label, row in rows.items() if can(user, row, P.READ)}

    def assert_lists_agree_with_checks(self):
        for rows in (self.rows, self.former_rows):
            for label, row in rows.items():
                for name, user in self.users().items():
                    with self.subTest(model=label, creator=row, user=name):
                        everything = type(row)._default_manager.all()
                        listed = visible(everything, user).filter(pk=row.pk).exists()
                        self.assertEqual(listed, can(user, row, P.READ))
                        if not listed:
                            for action in ACTIONS:
                                self.assertFalse(can(user, row, action), action)

    def assert_bulk_agrees_with_checks(self):
        """``allowed`` and ``rights`` give the answers of ``can`` for a page of rows."""
        users = {name: self.users()[name] for name in ("owner", "colleague", "visitor")}
        for label, row in self.rows.items():
            page = type(row)._default_manager.filter(
                pk__in=[row.pk, self.former_rows[label].pk]
            )
            for name, user in users.items():
                with self.subTest(model=label, user=name), deciding():
                    held = rights(page, user)
                    for each in page.all():
                        checked = {verb for verb in VERBS if can(user, each, verb)}
                        self.assertEqual(held[each.pk], checked)
                    for action in (P.READ, P.UPDATE, P.CRUD):
                        found = allowed(page, user, action).values_list("pk", flat=True)
                        expected = {
                            pk
                            for pk, actions in held.items()
                            if allows(actions, action)
                        }
                        self.assertEqual(set(found), expected, action)


class PolicyAgreementTests(PolicyCase):
    def test_every_policy_has_a_row(self):
        self.assertEqual(set(self.rows), set(POLICIES))

    def test_every_model_that_answers_for_access_has_a_policy(self):
        """Fails for a new model until somebody decides who may read it."""
        models = {
            model._meta.label_lower
            for model in apps.get_models(include_auto_created=True)
            if hasattr(model, "user_can")
            or hasattr(model._default_manager, "visible_to_user")
        }
        self.assertEqual(models, set(POLICIES))

    def test_lists_agree_with_checks_in_a_private_corpus(self):
        self.assert_lists_agree_with_checks()

    def test_lists_agree_with_checks_in_a_public_corpus(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.corpus.refresh_from_db()
        for rows in (self.rows, self.former_rows):
            for row in rows.values():
                row.refresh_from_db()
        self.assert_lists_agree_with_checks()

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_lists_agree_with_checks_behind_a_wall(self):
        barriers.screen(
            "Conflict", objects=[self.corpus], parties=[self.colleague, self.owner]
        )
        self.assert_lists_agree_with_checks()
        self.assertEqual(self.readable(self.owner, self.rows), INDEPENDENT)
        for label in set(self.rows) - INDEPENDENT:
            for action in ACTIONS:
                with self.subTest(model=label, action=action):
                    self.assertFalse(can(self.owner, self.rows[label], action))

    def test_checks_of_many_rows_agree_with_checks_of_one(self):
        self.assert_bulk_agrees_with_checks()

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_checks_of_many_rows_agree_behind_a_wall_and_a_legal_hold(self):
        frozen = ["corpuses.update_corpus", "corpuses.remove_corpus"]
        barriers.hold("Hold", objects=[self.corpus], permissions=frozen)
        document = self.documents[0]
        barriers.screen("Memo", objects=[document], parties=[self.colleague])
        self.assert_bulk_agrees_with_checks()
        held = rights([self.corpus], self.owner)[self.corpus.pk]
        self.assertEqual(held & CRUD, {P.READ, P.CREATE})

    def test_managers_and_instances_ask_the_policy(self):
        for label, row in self.rows.items():
            for name, user in self.users().items():
                with self.subTest(model=label, user=name):
                    listed = type(row).objects.visible_to_user(user)
                    self.assertEqual(
                        listed.filter(pk=row.pk).exists(), can(user, row, P.READ)
                    )
                    if hasattr(row, "user_can"):
                        for action in ACTIONS:
                            self.assertEqual(
                                row.user_can(user, action), can(user, row, action)
                            )

    def test_what_a_reader_of_the_corpus_sees(self):
        """Direct and group grants on the corpus open the same rows."""
        inherited = CATALOG | {
            "agents.agentactionresult",
            "agents.agentconfiguration",
            "annotations.annotation",
            "annotations.labelset",
            "annotations.note",
            "annotations.noterevision",
            "annotations.relationship",
            "conversations.chatmessage",
            "conversations.conversation",
            "corpuses.artifact",
            "corpuses.corpus",
            "corpuses.corpusfolder",
            "documents.documentpath",
            "documents.documentrelationship",
            "documents.documentsummaryrevision",
            "feedback.userfeedback",
        }
        self.assertEqual(self.readable(self.colleague, self.rows), inherited)
        self.assertEqual(self.readable(self.member, self.rows), inherited)

    def test_a_reader_changes_nothing(self):
        for user in (self.colleague, self.member, self.stranger, self.superuser):
            for label, row in self.rows.items():
                administers = label in FOR_ALL | REGISTRY and user == self.superuser
                for action in (P.UPDATE, P.DELETE, P.CRUD):
                    with self.subTest(model=label, user=user, action=action):
                        self.assertEqual(can(user, row, action), administers)

    def test_outsiders_see_only_the_catalog(self):
        self.assertEqual(self.readable(self.stranger, self.rows), CATALOG)
        # A superuser also reads what moderators did, everywhere.
        self.assertEqual(
            self.readable(self.superuser, self.rows),
            CATALOG | REGISTRY | {"conversations.moderationaction", "users.assignment"},
        )
        self.assertEqual(self.readable(AnonymousUser(), self.rows), FOR_ALL)
        self.assertEqual(self.readable(None, self.rows), set())

    def test_writing_a_row_does_not_keep_the_corpus_open(self):
        """What is left is the person's own writing, and nothing of the corpus."""
        self.assertEqual(
            self.readable(self.former, self.former_rows),
            INDEPENDENT
            | {
                "annotations.labelset",
                "annotations.note",
                "annotations.noterevision",
                "conversations.chatmessage",
                "feedback.userfeedback",
            },
        )

    def test_a_model_without_a_rule_is_refused(self):
        bare = apps.get_model("users", "Installation")
        with self.assertRaises(TypeError):
            visible(bare.objects.all(), self.owner)
        # No default either, for a model that has the methods but no entry.
        with patch.dict(POLICIES):
            del POLICIES["users.userexport"]
            with self.assertRaisesMessage(TypeError, "users.UserExport"):
                can(self.owner, self.rows["users.userexport"], P.READ)


class RemovedDocumentTests(PolicyCase):
    """One document is in the trash, the other was replaced by a new version."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        trashed, replaced = cls.documents
        paths = DocumentPath.objects.filter(corpus=cls.corpus)
        paths.filter(document=trashed).update(is_deleted=True)
        paths.filter(document=replaced).update(is_current=False)
        # Public documents, so that people other than the owner can read them.
        Document.objects.filter(pk=trashed.pk).update(is_public=True)
        for rows in (cls.rows, cls.former_rows):
            for row in rows.values():
                row.refresh_from_db()

    def test_lists_agree_with_checks(self):
        self.assert_lists_agree_with_checks()

    def test_annotations_leave_with_their_document(self):
        for label in ("annotations.annotation", "annotations.relationship"):
            for user in (self.owner, self.colleague, self.stranger):
                with self.subTest(model=label, user=user):
                    self.assertFalse(can(user, self.rows[label], P.READ))


@override_settings(WALLS_ENFORCE_WALLS=True)
class WallReachTests(PolicyCase):
    """A wall around a matter closes whatever people made about it."""

    # Models that keep rights of their own and point at a matter, without a cascade.
    LEFT_OUT = {
        "agents.AgentConfiguration": "its rule asks the corpus",
        "annotations.Embedding": "numbers only",
        "conversations.ConversationVote": "a vote says nothing about the matter",
        "conversations.MessageVote": "a vote says nothing about the matter",
        "corpuses.Corpus": "the matter itself",
        "corpuses.CorpusGroup": "its members are filtered one by one",
        "corpuses.CorpusVote": "a vote says nothing about the matter",
        "documents.Document": "covered by its path",
    }

    made: ClassVar[list[Any]]
    outside_a_corpus: ClassVar[list[Any]]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        common = {"creator": cls.owner}
        schema = Fieldset.objects.create(name="Schema", corpus=cls.corpus, **common)
        extract = Extract.objects.create(name="Run", fieldset=schema, **common)
        extract.documents.set(cls.documents)
        analysis = Analysis.objects.create(
            analyzer=cls.rows["analyzer.analysis"].analyzer, **common
        )
        analysis.analyzed_documents.set(cls.documents)
        cls.outside_a_corpus = [extract, analysis]
        cls.made = [
            schema,
            Column.objects.create(
                name="Price", fieldset=schema, output_type="str", **common
            ),
            cls.rows["corpuses.artifact"],
            cls.rows["badges.badge"],
            cls.rows["corpuses.corpusactionexecution"],
        ]

    def assert_closed(self, user, rows, closed=True):
        for row in rows:
            with self.subTest(model=row._meta.label, user=user):
                self.assertNotEqual(
                    type(row).objects.visible_to_user(user).filter(pk=row.pk).exists(),
                    closed,
                )
                for action in (P.READ, P.UPDATE):
                    self.assertNotEqual(can(user, row, action), closed)

    # What each of these rows is about. ``Policy.parents`` leads there, so a change of
    # those can take a wall away.
    MATTERS = {
        "agents.AgentActionResult": {"corpus": "corpus_action__corpus"},
        "analyzer.Analysis": {"corpus": "analyzed_corpus"},
        "annotations.LabelSet": {"corpus": "corpus"},
        "annotations.Note": {"corpus": "corpus", "document": "document"},
        "badges.Badge": {"corpus": "corpus"},
        "conversations.ChatMessage": {"conversation": "conversation"},
        "conversations.Conversation": {
            "corpus": "chat_with_corpus",
            "document": "chat_with_document",
        },
        "corpuses.Artifact": {"corpus": "corpus"},
        "corpuses.CorpusAction": {"corpus": "corpus"},
        "corpuses.CorpusActionExecution": {"corpus": "corpus", "document": "document"},
        "documents.DocumentAnalysisRow": {"document": "document"},
        "extracts.Column": {"corpus": "fieldset__corpus"},
        "extracts.Datacell": {"corpus": "extract__corpus", "document": "document"},
        "extracts.Extract": {"corpus": "corpus"},
        "extracts.Fieldset": {"corpus": "corpus"},
        "feedback.UserFeedback": {
            "corpus": "commented_annotation__corpus",
            "document": "commented_annotation__document",
        },
    }

    def test_what_each_of_them_is_about(self):
        found = {label: dict(matters_of(label)) for label in _ABOUT_A_MATTER}
        self.assertEqual(found, self.MATTERS)
        # A link between documents is about two of them.
        with self.assertRaisesMessage(ValueError, "more than one document"):
            matters_of("documents.DocumentRelationship")

    def test_every_model_about_a_matter_is_covered(self):
        """Fails for a new model until it gets a cascade or a reason to go without."""
        about = set()
        matters = {Corpus, Document, Annotation, Conversation, ChatMessage, Fieldset}
        for model in apps.get_models():
            if not hasattr(model._default_manager, "visible_to_user"):
                continue
            if policy_for(model).own_rights and any(
                field.related_model in matters
                for field in model._meta.get_fields()
                if field.many_to_one or field.one_to_one or field.many_to_many
                if not field.auto_created
            ):
                about.add(model)
        labels = {model._meta.label for model in about}
        self.assertEqual(labels - set(self.LEFT_OUT) - set(_ABOUT_A_MATTER), set())
        self.assertEqual(set(self.LEFT_OUT) - labels, set())
        tested = {row._meta.label for row in [*self.rows.values(), *self.made]}
        self.assertEqual(set(_ABOUT_A_MATTER) - tested, set())

    def test_the_author_loses_what_they_made(self):
        rows = [*self.made, *self.outside_a_corpus]
        self.assert_closed(self.owner, rows, closed=False)
        barriers.screen("Conflict", objects=[self.corpus], parties=[self.owner])
        self.assert_closed(self.owner, rows)

    def test_a_wall_around_one_document_closes_runs_outside_a_corpus_only(self):
        barriers.screen("Memo", objects=[self.documents[1]], parties=[self.owner])
        self.assert_closed(self.owner, self.outside_a_corpus)
        extract = self.rows["extracts.extract"]
        extract.documents.set(self.documents)
        self.assert_closed(self.owner, [extract, *self.made], closed=False)

    def test_trash_and_earlier_versions_stay_behind_the_wall(self):
        """The uploader keeps rights to both, so only the wall can close them."""
        paths = DocumentPath.objects.filter(corpus=self.corpus)
        paths.filter(document=self.documents[0]).update(is_deleted=True)
        paths.filter(document=self.documents[1]).update(is_current=False)
        chat = Conversation.objects.create(
            title="Chat",
            chat_with_document=self.documents[0],
            conversation_type="chat",
            creator=self.owner,
        )
        rows = [*self.documents, chat]
        self.assert_closed(self.owner, rows, closed=False)
        barriers.screen("Conflict", objects=[self.corpus], parties=[self.owner])
        self.assert_closed(self.owner, rows)


class PartOfACorpusTests(PolicyCase):
    """Models whose rule used to live next to the API that shows them."""

    editor: ClassVar[Any]
    schema: ClassVar[Fieldset]
    field: ClassVar[Column]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.editor = User.objects.create_user("policy-editor")
        set_permissions_for_obj_to_user(cls.editor, cls.corpus, [P.READ, P.UPDATE])
        # A former member made the metadata schema and everything else here.
        cls.schema = Fieldset.objects.create(
            name="Schema", corpus=cls.corpus, creator=cls.former
        )
        cls.field = Column.objects.create(
            name="Governing law",
            fieldset=cls.schema,
            output_type="str",
            is_manual_entry=True,
            creator=cls.former,
        )

    def assert_allowed(self, row, action, *users):
        for name, user in {**self.users(), "editor": self.editor}.items():
            with self.subTest(row=row._meta.label, action=action, user=name):
                self.assertEqual(can(user, row, action), name in users)
                if action == P.READ:
                    listed = type(row).objects.visible_to_user(user)
                    self.assertEqual(listed.filter(pk=row.pk).exists(), name in users)

    def test_a_metadata_field_is_read_and_changed_with_its_corpus(self):
        readers = ("owner", "colleague", "member", "editor")
        self.assert_allowed(self.field, P.READ, *readers)
        self.assert_allowed(self.field, P.UPDATE, "owner", "editor")
        self.assert_allowed(self.field, P.DELETE, "owner")

        column = to_global_id("ColumnType", self.field.pk)
        read = "query { columns { edges { node { id } } } }"
        rename = """
            mutation ($id: ID!, $name: String!) {
                updateMetadataColumn(columnId: $id, name: $name) { ok }
            }
        """
        for user, reads, changes in (
            (self.former, False, False),
            (self.colleague, True, False),
            (self.editor, True, True),
        ):
            with self.subTest(user=user.username):
                shown = execute_as(user, read)["columns"]["edges"]
                self.assertEqual({"node": {"id": column}} in shown, reads)
                outcome = execute_as(user, rename, id=column, name="Law")
                self.assertEqual(outcome["updateMetadataColumn"]["ok"], changes)

    def test_a_group_edits_metadata_fields_through_its_right_on_the_corpus(self):
        team = Group.objects.get(name="Litigation")
        assign_perm("update_corpus", team, self.corpus)
        self.assert_allowed(self.field, P.UPDATE, "owner", "editor", "member")

    def test_a_metadata_schema_closes_with_its_corpus(self):
        self.assert_allowed(self.schema, P.READ)
        set_permissions_for_obj_to_user(self.colleague, self.schema, [P.READ])
        self.assert_allowed(self.schema, P.READ, "colleague")

    def test_a_corpus_shows_its_metadata_fields_and_no_other_columns(self):
        extracted = Column.objects.create(
            name="Price", fieldset=self.schema, output_type="str", creator=self.former
        )
        self.assert_allowed(extracted, P.READ)

    def test_a_metadata_schema_is_not_changed_as_an_extraction_schema(self):
        rename = """
            mutation ($id: ID!) { updateFieldset(id: $id, name: "Mine") { ok } }
        """
        for schema, changes in (
            (self.rows["extracts.fieldset"], True),
            (self.schema, False),
        ):
            set_permissions_for_obj_to_user(self.colleague, schema, [P.READ, P.UPDATE])
            with self.subTest(corpus=schema.corpus_id):
                pk = to_global_id("FieldsetType", schema.pk)
                outcome = execute_as(self.colleague, rename, id=pk)
                self.assertEqual(outcome["updateFieldset"]["ok"], changes)

    def test_a_column_of_an_extraction_schema_is_deleted_by_its_author(self):
        fieldset = self.rows["extracts.fieldset"]
        column = self.rows["extracts.column"]
        set_permissions_for_obj_to_user(self.colleague, fieldset, [P.CRUD])
        self.assert_allowed(column, P.READ, "owner", "colleague")
        self.assert_allowed(column, P.UPDATE, "owner", "colleague")
        self.assert_allowed(column, P.DELETE, "owner")
        self.assert_allowed(column, P.CRUD, "owner")

    def test_who_lost_the_extraction_schema_cannot_delete_their_column(self):
        fieldset = self.rows["extracts.fieldset"]
        column = Column.objects.create(
            name="Rent", fieldset=fieldset, output_type="str", creator=self.colleague
        )
        self.assert_allowed(column, P.DELETE)
        set_permissions_for_obj_to_user(self.colleague, fieldset, [P.READ, P.UPDATE])
        self.assert_allowed(column, P.DELETE, "colleague")

    def test_a_column_of_an_extraction_schema_can_be_shared_alone(self):
        column = self.rows["extracts.column"]
        set_permissions_for_obj_to_user(self.stranger, column, [P.READ])
        self.assert_allowed(column, P.READ, "owner", "stranger")
        self.assert_allowed(column.fieldset, P.READ, "owner")

    def test_a_poster_is_read_with_its_corpus(self):
        poster = self.former_rows["corpuses.artifact"]
        Artifact.objects.filter(pk=poster.pk).update(is_public=True)
        poster.refresh_from_db()
        readers = ("owner", "colleague", "member", "editor")
        self.assert_allowed(poster, P.READ, *readers)
        self.assert_allowed(poster, P.UPDATE)
        set_permissions_for_obj_to_user(self.superuser, self.corpus, [P.READ])
        self.assert_allowed(poster, P.UPDATE, "superuser")
        for user in (*self.users().values(), self.editor):
            with self.subTest(user=user):
                self.assertEqual(
                    ArtifactService.get_by_slug(user, poster.slug) is not None,
                    explain_access(user, poster, P.READ).allowed,
                )
                changed = ArtifactService.update_captions(user, poster.slug, title="x")
                self.assertEqual(
                    changed is not None, explain_access(user, poster, P.UPDATE).allowed
                )

    def test_an_execution_closes_with_its_corpus(self):
        execution = self.former_rows["corpuses.corpusactionexecution"]
        self.assert_allowed(execution, P.READ)
        for user in (self.colleague, self.stranger):
            set_permissions_for_obj_to_user(user, execution, [P.READ])
        self.assert_allowed(execution, P.READ, "colleague")

    def test_a_public_badge_of_a_private_corpus_stays_with_it(self):
        badge = self.former_rows["badges.badge"]
        Badge.objects.filter(pk=badge.pk).update(is_public=True)
        badge.refresh_from_db()
        readers = ("owner", "colleague", "member", "editor")
        self.assert_allowed(badge, P.READ, *readers)
        self.assert_allowed(badge, P.UPDATE, "owner", "editor")
        self.assert_allowed(badge, P.DELETE, "owner", "editor")

        everywhere = Badge.objects.create(
            name="First post",
            description="x",
            icon="Trophy",
            badge_type="GLOBAL",
            is_public=True,
            creator=self.owner,
        )
        self.assert_allowed(everywhere, P.READ, *self.users(), "editor")
        self.assert_allowed(everywhere, P.UPDATE, "superuser")

    def test_moderators_and_what_they_did(self):
        appointment = CorpusModerator.objects.create(
            corpus=self.corpus,
            user=self.stranger,
            permissions=["lock_threads"],
            creator=self.owner,
        )
        self.assert_allowed(appointment, P.READ, "owner", "stranger")
        self.assert_allowed(appointment, P.UPDATE, "owner")
        # Whoever recorded an appointment has no say over it.
        recorded = self.former_rows["conversations.corpusmoderator"]
        self.assert_allowed(recorded, P.UPDATE, "owner")
        action = self.former_rows["conversations.moderationaction"]
        self.assert_allowed(action, P.READ, "owner", "stranger", "superuser")
        # Moderators without any power left keep the history, one by one as in the list.
        CorpusModerator.objects.filter(pk=appointment.pk).update(permissions=[])
        self.assert_allowed(action, P.READ, "owner", "stranger", "superuser")
        self.assert_allowed(action, P.UPDATE)
        # Nobody but its owner looks into a chat, whoever moderates the corpus.
        Conversation.objects.filter(pk=action.conversation_id).update(
            conversation_type="chat"
        )
        action.refresh_from_db()
        self.assert_allowed(action, P.READ, "former", "superuser")

    def test_a_score_is_shown_with_the_profile_and_the_corpus(self):
        score = self.rows["conversations.userreputation"]
        self.assert_allowed(score, P.READ, "owner", "editor")
        User.objects.filter(pk=self.owner.pk).update(is_profile_public=True)
        readers = ("owner", "colleague", "member", "editor")
        self.assert_allowed(score, P.READ, *readers)
        self.assert_allowed(score, P.UPDATE)
        overall = UserReputation.objects.create(user=self.owner, creator=self.owner)
        self.assert_allowed(overall, P.READ, *self.users(), "editor")
        User.objects.filter(pk=self.owner.pk).update(is_profile_public=False)
        self.assert_allowed(overall, P.READ, "owner", "editor")

    def test_the_past_of_a_file_takes_its_document_as_well(self):
        path = self.rows["documents.documentpath"]
        document = self.documents[0]
        self.assert_allowed(path, P.READ, "owner", "colleague", "member", "editor")
        for user in (self.member, self.stranger):
            set_permissions_for_obj_to_user(user, document, [P.READ])
        for past in (
            {"is_deleted": True, "is_current": True},
            {"is_deleted": False, "is_current": False},
        ):
            DocumentPath.objects.filter(pk=path.pk).update(**past)
            with self.subTest(**past):
                self.assert_allowed(path, P.READ, "owner", "member")

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_one_document_covers_its_path(self):
        path = self.rows["documents.documentpath"]
        barriers.screen("Memo", objects=[self.documents[0]], parties=[self.colleague])
        self.assert_allowed(path, P.READ, "owner", "member", "editor")


class FeedbackGrantTests(PolicyCase):
    def test_a_grant_to_a_group_counts_in_the_list_and_in_the_check(self):
        feedback = self.rows["feedback.userfeedback"]
        team = Group.objects.create(name="Quality")
        self.stranger.groups.add(team)
        self.assertFalse(can(self.stranger, feedback, P.READ))
        assign_perm("read_userfeedback", team, feedback)
        reader = User.objects.get(pk=self.stranger.pk)
        self.assertTrue(can(reader, feedback, P.READ))
        self.assertIn(feedback, BaseService.filter_visible(UserFeedback, reader))


class FolderTests(PolicyCase):
    def test_folders_follow_the_corpus(self):
        folder = self.former_rows["corpuses.corpusfolder"]
        self.assertIn(folder, BaseService.filter_visible(CorpusFolder, self.colleague))
        self.assertNotIn(folder, BaseService.filter_visible(CorpusFolder, self.former))


class GlobalAgentTests(PolicyCase):
    def test_everyone_can_use_an_active_global_agent(self):
        agent = AgentConfiguration.objects.create(
            name="Global",
            system_instructions="x",
            scope="GLOBAL",
            is_public=False,
            creator=self.owner,
        )
        self.assertTrue(can(self.stranger, agent, P.READ))
        self.assertFalse(can(self.stranger, agent, P.UPDATE))
        agent.is_active = False
        agent.save()
        self.assertFalse(can(self.stranger, agent, P.READ))
        self.assertTrue(can(self.superuser, agent, P.READ))  # To switch it on again.


class DocumentLinkFlagTests(PolicyCase):
    """``myPermissions`` of a relationship says what the mutations allow."""

    def flags(self, user, pk):
        rows = DocumentRelationshipService.get_visible_relationships(user)
        held = shown_rights(rows.filter(pk=pk), user)[pk]
        return [each in held for each in (P.READ, P.CREATE, P.UPDATE, P.DELETE)]

    def test_flags_agree_with_checks(self):
        link = self.former_rows["documents.documentrelationship"]
        for user in (self.owner, self.colleague, self.member):
            with self.subTest(user=user):
                self.assertEqual(
                    self.flags(user, link.pk),
                    [
                        can(user, link, a)
                        for a in (P.READ, P.CREATE, P.UPDATE, P.DELETE)
                    ],
                )
        self.assertEqual(self.flags(self.owner, link.pk), [True] * 4)

    def test_a_new_link_says_the_same(self):
        """CREATE on everything is enough to make a link, not to change it."""
        set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.READ, P.CREATE])
        for document in self.documents:
            set_permissions_for_obj_to_user(
                self.colleague, document, [P.READ, P.CREATE]
            )
        data = execute_as(
            self.colleague,
            """mutation ($corpus: String!, $source: String!, $target: String!) {
                createDocumentRelationship(
                    corpusId: $corpus, sourceDocumentId: $source,
                    targetDocumentId: $target, relationshipType: "NOTES"
                ) { ok message documentRelationship { myPermissions } } }""",
            corpus=to_global_id("CorpusType", self.corpus.pk),
            source=to_global_id("DocumentType", self.documents[0].pk),
            target=to_global_id("DocumentType", self.documents[1].pk),
        )["createDocumentRelationship"]
        self.assertTrue(data["ok"], data["message"])
        self.assertCountEqual(
            data["documentRelationship"]["myPermissions"],
            ["read_documentrelationship", "create_documentrelationship"],
        )

    def test_the_author_of_a_link_can_change_it_only_with_the_documents(self):
        link = self.former_rows["documents.documentrelationship"]
        set_permissions_for_obj_to_user(self.former, self.corpus, [P.READ])
        self.assertEqual(self.flags(self.former, link.pk), [True, False, False, False])
        self.assertFalse(
            DocumentRelationshipService.user_has_permission(self.former, link, "UPDATE")
        )


class AccountTests(PolicyCase):
    """Who holds no account in use gets nothing from it."""

    def deactivate(self, user):
        User.objects.filter(pk=user.pk).update(is_active=False)
        return User.objects.get(pk=user.pk)

    def assert_nothing(self, user, row):
        rows = type(row)._default_manager.filter(pk=row.pk)
        self.assertFalse(visible(rows, user).exists())
        self.assertEqual(rights([row], user), {row.pk: set()})
        for action in ACTIONS:
            self.assertFalse(can(user, row, action), action)
            self.assertFalse(allowed(rows, user, action).exists(), action)

    def test_a_deactivated_account_reads_and_changes_nothing(self):
        """Neither its own rows, nor shared or public ones, whatever its roles."""
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        owner, superuser = map(self.deactivate, (self.owner, self.superuser))
        for label, row in self.rows.items():
            row = type(row)._default_manager.get(pk=row.pk)
            for user in (owner, owner.pk, superuser):
                with self.subTest(model=label, user=user):
                    self.assert_nothing(user, row)

    def test_it_keeps_no_role(self):
        thread = self.rows["conversations.conversation"]
        for user, role in (
            (self.superuser, site_admin),
            (self.owner, lambda user: is_creator(user, self.corpus)),
            (self.owner, lambda user: owned_rows(Corpus.objects.all(), user).exists()),
            (self.owner, lambda user: ConversationService.can_moderate(thread, user)),
            (self.owner, lambda user: rows_by_own_rights(Corpus, user).exists()),
            (self.owner, lambda user: has_own_rights(user, self.corpus, P.READ)),
        ):
            with self.subTest(user=user.username, role=role):
                self.assertTrue(role(user))
                self.assertFalse(role(self.deactivate(user)))
                User.objects.filter(pk=user.pk).update(is_active=True)

    def test_others_keep_what_it_made_and_it_can_come_back(self):
        before = {
            user: self.readable(user, self.rows) for user in self.users().values()
        }
        self.deactivate(self.owner)
        for user in (self.colleague, self.member):
            self.assertEqual(self.readable(user, self.rows), before[user])
        User.objects.filter(pk=self.owner.pk).update(is_active=True)
        self.assertEqual(self.readable(self.owner.pk, self.rows), before[self.owner])

    def test_an_unknown_account_is_a_visitor_who_changes_nothing(self):
        public = Corpus.objects.create(creator=self.owner, is_public=True)
        rows = Corpus.objects.filter(pk__in=[public.pk, self.corpus.pk])
        for user in (None, 0, "nobody", 999999999):
            with self.subTest(user=user):
                self.assertEqual(list(visible(rows, user)), [public])
                self.assertEqual(
                    rights(rows, user), {public.pk: set(), self.corpus.pk: set()}
                )
                self.assertFalse(allowed(rows, user, P.UPDATE).exists())


class ExplainAccessTests(PolicyCase):
    def test_the_answer_is_the_one_user_can_gives(self):
        for rows in (self.rows, self.former_rows):
            for label, row in rows.items():
                for name, user in self.users().items():
                    for action in ACTIONS:
                        with self.subTest(model=label, user=name, action=action):
                            explanation = explain_access(user, row, action)
                            self.assertEqual(
                                explanation.allowed, can(user, row, action)
                            )
                            self.assertEqual(
                                explanation.rule, policy_for(type(row)).rule
                            )

    def reasons(self, user, row, action=P.READ):
        return " / ".join(explain_access(user, row, action).reasons)

    def test_reasons_name_the_source(self):
        self.assertIn("created it", self.reasons(self.owner, self.corpus))
        self.assertIn(
            "a direct grant gives READ", self.reasons(self.colleague, self.corpus)
        )
        self.assertIn(
            'the group "Litigation" gives READ', self.reasons(self.member, self.corpus)
        )
        self.assertIn(
            "nothing on the row itself gives UPDATE",
            self.reasons(self.member, self.corpus, P.UPDATE),
        )
        self.assertIn(
            "nothing on the row itself gives READ",
            self.reasons(self.superuser, self.corpus),
        )
        self.assertIn(
            "nothing on the row itself gives READ",
            self.reasons(AnonymousUser(), self.corpus),
        )
        self.assertEqual("no such account", self.reasons(None, self.corpus))

    def test_it_also_answers_for_rules_outside_the_table(self):
        """Whoever imported a document may replace it, without a grant on the version."""
        document = Document.objects.create(title="Memo", creator=self.owner)
        copy, _, _ = self.corpus.add_document(document=document, user=self.owner)
        thread = Conversation.objects.create(
            title="Rent",
            creator=self.colleague,
            chat_with_corpus=self.corpus,
            conversation_type="thread",
        )

        def besides(user, row):
            return " / ".join(explain_access(user, row, P.READ).besides)

        replaces = "replace it (documents/services/versions.py::can_replace_document)"
        self.assertIn(f"may {replaces}", besides(self.owner, copy))
        self.assertIn(f"may not {replaces}", besides(self.colleague, copy))
        moderates = (
            "moderate it (conversations/services/moderation_rules.py::can_moderate)"
        )
        self.assertIn(f"may {moderates}", besides(self.colleague, thread))
        self.assertIn(f"may not {moderates}", besides(self.member, thread))
        self.assertIn("may write in it", besides(self.member, thread))
        self.assertIn("may not write in it", besides(AnonymousUser(), thread))
        self.assertEqual("", besides(None, thread))
        printed = str(explain_access(self.owner, copy, P.READ)).splitlines()
        self.assertEqual(f"  besides: may {replaces}", printed[-1])

    def test_the_rules_outside_the_table_exist(self):
        for rule in (rule for rules in OTHER_RULES.values() for rule in rules):
            with self.subTest(rule=rule.what):
                file, _, name = rule.decided_by.partition("::")
                module = import_module(f"{authorization.__name__}.{file[:-3]}")
                self.assertTrue(callable(getattr(module, name)))

    def test_asking_leaves_no_refusal_in_the_audit_trail(self):
        with self.captureOnCommitCallbacks(execute=True):
            for row in self.rows.values():
                for user in self.users().values():
                    explain_access(user, row, P.READ)
        self.assertFalse(
            AuditEvent.objects.filter(action__in=(READ_REFUSED, WRITE_REFUSED)).exists()
        )

    def test_a_public_corpus_explains_itself_and_its_label_set(self):
        labels = LabelSet.objects.create(title="Labels", creator=self.owner)
        corpus = Corpus.objects.create(
            title="Open", creator=self.owner, is_public=True, label_set=labels
        )
        visitor = AnonymousUser()
        self.assertEqual("it is public", self.reasons(visitor, corpus))
        self.assertEqual("a public corpus shows it", self.reasons(visitor, labels))
        self.assertTrue(explain_access(visitor, labels, P.READ).allowed)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_document_names_the_corpus_that_shows_it(self):
        """READ on the document is refused, yet the reader finds it in the corpus."""
        shown = f"corpus {self.corpus.pk} shows it anyway"
        document = Document.objects.create(title="Memo", creator=self.owner)
        copy, _, _ = self.corpus.add_document(document=document, user=self.owner)

        self.assertFalse(explain_access(self.colleague, copy, P.READ).allowed)
        self.assertIn(shown, self.reasons(self.colleague, copy))
        self.assertNotIn(shown, self.reasons(self.colleague, copy, P.UPDATE))
        self.assertNotIn(shown, self.reasons(self.superuser, copy))
        self.assertNotIn(shown, self.reasons(self.colleague, document))
        self.assertNotIn(shown, self.reasons(self.owner, copy))

        barriers.screen("Conflict 43", objects=[copy], parties=[self.colleague])
        self.assertNotIn(shown, self.reasons(self.colleague, copy))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_is_named_before_any_right(self):
        barriers.screen("Conflict 42", objects=[self.corpus], parties=[self.owner])
        explanation = explain_access(self.owner, self.corpus, P.READ)
        self.assertFalse(explanation.allowed)
        self.assertEqual(explanation.reasons[0], 'the wall "Conflict 42" is in the way')

    def test_a_rule_that_differs_from_the_rights_of_the_row_says_so(self):
        """The reasons are facts. Where the rule weighs them its own way, it is named."""
        more, anyway = "the rule asks for more", "the rule opens it all the same"
        public_chat = Conversation.objects.create(
            title="Chat", creator=self.owner, is_public=True, conversation_type="chat"
        )
        deleted_chat = Conversation.objects.create(
            title="Gone", creator=self.owner, deleted_at=timezone.now()
        )
        agent = self.rows["agents.agentconfiguration"]
        self.assertIn(anyway, self.reasons(self.colleague, agent))
        self.assertNotIn(anyway, self.reasons(self.owner, agent))
        # Whoever made it cannot manage the corpus, so they lose it while it is off.
        inactive = AgentConfiguration.objects.create(
            name="Off",
            system_instructions="x",
            scope="CORPUS",
            corpus=self.corpus,
            creator=self.colleague,
            is_active=False,
        )
        report = self.rows["research.researchreport"]
        for user, row in (
            (AnonymousUser(), public_chat),
            (self.owner, deleted_chat),
            (self.colleague, inactive),
            (self.colleague, report),
        ):
            with self.subTest(row=row):
                explanation = explain_access(user, row, P.READ)
                self.assertFalse(explanation.allowed)
                self.assertIn(more, " / ".join(explanation.reasons))

    def test_a_deactivated_account_is_the_only_reason(self):
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        explanation = explain_access(self.owner.pk, self.corpus, P.READ)
        self.assertFalse(explanation.allowed)
        self.assertEqual(explanation.reasons, ("the account is deactivated",))

    def test_the_parents_are_explained_too(self):
        note = self.former_rows["annotations.note"]
        explanation = explain_access(self.colleague, note, P.READ)
        parents = dict(explanation.parents)
        self.assertEqual(set(parents), {"document", "corpus"})
        self.assertTrue(parents["corpus"].allowed)
        self.assertFalse(parents["document"].allowed)

    def test_command(self):
        out = StringIO()
        call_command(
            "explain_access",
            self.member.username,
            "corpuses.Corpus",
            str(self.corpus.pk),
            stdout=out,
        )
        text = out.getvalue()
        self.assertIn(f"may {self.member.username} READ corpuses.Corpus", text)
        self.assertIn("yes", text)
        self.assertIn('the group "Litigation" gives READ', text)

    def test_command_takes_the_ids_from_the_log(self):
        with self.assertLogs("opencontractserver", "INFO") as logged:
            BaseService.require_permission(self.corpus, self.stranger, P.UPDATE)
        entry = dict(
            part.split("=") for part in logged.output[0].split() if "=" in part
        )
        out = StringIO()
        call_command(
            "explain_access",
            entry["user"],
            *entry["object"].split(":"),
            entry["action"],
            stdout=out,
        )
        self.assertIn(f"may {self.stranger.username} UPDATE", out.getvalue())

    def test_command_explains_visitors_and_rejects_mistakes(self):
        out = StringIO()
        arguments = ["corpuses.Corpus", str(self.corpus.pk), "update"]
        call_command("explain_access", "anonymous", *arguments, stdout=out)
        self.assertIn("may a visitor UPDATE", out.getvalue())
        content_type = ContentType.objects.get_for_model(Corpus)
        for wrong in (
            ["nobody-here", *arguments],
            ["999999999", *arguments],
            [self.owner.username, "corpuses.Nothing", "1"],
            [self.owner.username, "nothing", "1"],
            [self.owner.username, "corpuses.Corpus", "999999999"],
            [self.owner.username, "corpuses.Corpus", "abc"],
            [self.owner.username, "contenttypes.ContentType", str(content_type.pk)],
        ):
            with self.subTest(wrong=wrong), self.assertRaises(CommandError):
                call_command("explain_access", *wrong, stdout=StringIO())


class DenialLogTests(PolicyCase):
    logger = "opencontractserver.shared.services.authorization"

    def test_a_refused_operation_is_logged_by_id_only(self):
        with self.assertLogs(self.logger, "INFO") as logs:
            self.assertTrue(
                BaseService.require_permission(self.corpus, self.colleague, P.UPDATE)
            )
        (line,) = logs.output
        self.assertIn(f"user={self.colleague.pk} action=UPDATE", line)
        self.assertIn(f"object=corpuses.Corpus:{self.corpus.pk}", line)
        self.assertNotIn(self.corpus.title, line)
        self.assertNotIn(self.colleague.username, line)

    def test_an_allowed_operation_is_not(self):
        with self.assertNoLogs(self.logger, "INFO"):
            self.assertFalse(
                BaseService.require_permission(self.corpus, self.owner, P.UPDATE)
            )
