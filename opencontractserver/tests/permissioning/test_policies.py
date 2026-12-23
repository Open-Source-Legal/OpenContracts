"""One table for all access policies: does every list agree with every check?

``policies.POLICIES`` holds the rule of each model that does not follow the
standard one. The rows built here cover all of them, so a new policy without a
row fails ``test_every_policy_has_a_row``.
"""

from io import StringIO
from typing import Any, ClassVar

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from walls import barriers
from walls.shortcuts import assign_perm

from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    CorpusReference,
    LabelSet,
    Note,
    Relationship,
)
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTemplate,
    CorpusActionTrigger,
    CorpusFolder,
)
from opencontractserver.documents.models import (
    Document,
    DocumentAnalysisRow,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.documents.services import DocumentRelationshipService
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.feedback.models import UserFeedback
from opencontractserver.research.models import ResearchReport
from opencontractserver.shared.services.authorization.explain import explain_access
from opencontractserver.shared.services.authorization.policies import (
    POLICIES,
    STANDARD,
    can,
    policy_for,
    visible,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import UserExport
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

ACTIONS = (P.READ, P.CREATE, P.UPDATE, P.DELETE, P.COMMENT, P.CRUD)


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
        Note.objects.create(title="Note", document=source, corpus=corpus, **common),
        Relationship.objects.create(document=source, corpus=corpus, **common),
        ChatMessage.objects.create(
            conversation=thread, msg_type="HUMAN", content="x", **common
        ),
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


class PolicyAgreementTests(PolicyCase):
    def assert_lists_agree_with_checks(self):
        for rows in (self.rows, self.former_rows):
            for label, row in rows.items():
                for name, user in self.users().items():
                    with self.subTest(model=label, creator=row, user=name):
                        everything = type(row)._default_manager.all()
                        self.assertEqual(
                            visible(everything, user).filter(pk=row.pk).exists(),
                            can(user, row, P.READ),
                        )

    def test_every_policy_has_a_row(self):
        self.assertEqual(set(self.rows), set(POLICIES))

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
        not_about_the_matter = {"users.user", "corpuses.corpusactiontemplate"}
        self.assertEqual(self.readable(self.owner, self.rows), not_about_the_matter)
        for label in set(self.rows) - not_about_the_matter:
            for action in ACTIONS:
                with self.subTest(model=label, action=action):
                    self.assertFalse(can(self.owner, self.rows[label], action))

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
        inherited = {
            "agents.agentactionresult",
            "agents.agentconfiguration",
            "annotations.annotation",
            "annotations.note",
            "annotations.relationship",
            "conversations.chatmessage",
            "conversations.conversation",
            "corpuses.corpus",
            "corpuses.corpusactiontemplate",
            "corpuses.corpusfolder",
            "documents.documentrelationship",
            "feedback.userfeedback",
        }
        self.assertEqual(self.readable(self.colleague, self.rows), inherited)
        self.assertEqual(self.readable(self.member, self.rows), inherited)

    def test_a_reader_changes_nothing(self):
        for user in (self.colleague, self.member, self.stranger, self.superuser):
            for label, row in self.rows.items():
                for action in (P.UPDATE, P.DELETE, P.CRUD):
                    with self.subTest(model=label, user=user, action=action):
                        self.assertFalse(can(user, row, action))

    def test_outsiders_see_only_the_catalog(self):
        catalog = {"corpuses.corpusactiontemplate"}
        self.assertEqual(self.readable(self.stranger, self.rows), catalog)
        self.assertEqual(self.readable(self.superuser, self.rows), catalog)
        self.assertEqual(self.readable(AnonymousUser(), self.rows), set())
        self.assertEqual(self.readable(None, self.rows), set())

    def test_writing_a_row_does_not_keep_the_corpus_open(self):
        """What is left is the person's own writing, and nothing of the corpus."""
        self.assertEqual(
            self.readable(self.former, self.former_rows),
            {
                "annotations.note",
                "conversations.chatmessage",
                "conversations.conversation",
                "corpuses.corpusactiontemplate",
                "feedback.userfeedback",
                "users.user",
            },
        )

    def test_a_model_without_a_rule_is_refused(self):
        bare = apps.get_model("users", "Installation")
        with self.assertRaises(TypeError):
            visible(bare.objects.all(), self.owner)
        self.assertIs(policy_for(UserExport), STANDARD)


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


class DocumentLinkFlagTests(PolicyCase):
    """``myPermissions`` of a relationship says what the mutations allow."""

    def flags(self, user, pk):
        row = DocumentRelationshipService.get_visible_relationships(user).get(pk=pk)
        return [row._can_read, row._can_create, row._can_update, row._can_delete]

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

    def test_the_author_of_a_link_can_change_it_only_with_the_documents(self):
        link = self.former_rows["documents.documentrelationship"]
        set_permissions_for_obj_to_user(self.former, self.corpus, [P.READ])
        self.assertEqual(self.flags(self.former, link.pk), [True, False, False, False])
        self.assertFalse(
            DocumentRelationshipService.user_has_permission(self.former, link, "UPDATE")
        )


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
        self.assertIn("visitors", self.reasons(AnonymousUser(), self.corpus))
        self.assertEqual("no such account", self.reasons(None, self.corpus))

    def test_a_public_corpus_explains_itself_and_its_label_set(self):
        labels = LabelSet.objects.create(title="Labels", creator=self.owner)
        corpus = Corpus.objects.create(
            title="Open", creator=self.owner, is_public=True, label_set=labels
        )
        visitor = AnonymousUser()
        self.assertEqual(
            "it is public, which gives READ", self.reasons(visitor, corpus)
        )
        self.assertEqual(
            "a public corpus shows it, which gives READ", self.reasons(visitor, labels)
        )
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
        self.assertIn("visitors", out.getvalue())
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
