"""Who runs an agent for everyone, starts an extract or an analyzer, and reads cells."""

from typing import ClassVar
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.test import override_settings
from walls import barriers

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.agents.services import AgentConfigurationService
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation
from opencontractserver.annotations.services import (
    AnnotationService,
    RelationshipService,
)
from opencontractserver.constants.corpus_branding import CORPUS_BRANDING_AGENT_TOOLS
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.services.branding import _generate_readme
from opencontractserver.corpuses.services.corpus_actions import CorpusActionService
from opencontractserver.corpuses.services.corpus_groups import CorpusGroupService
from opencontractserver.enrichment import constants as enrichment
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService, MetadataService
from opencontractserver.llms.tools.moderation_tools import add_thread_message
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import JobStatus
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


class GlobalAgentTests(NamesTestCase):
    """A global agent works for everyone. Superusers manage it, whoever made it."""

    def setUp(self):
        self.maker = User.objects.create_superuser("maker", password="x")
        # Not "admin": the migrations make that account, and it is there for as long as no
        # other test has emptied the database.
        self.admin = User.objects.create_superuser("root", password="x")
        self.agent = AgentConfiguration.objects.create(
            name="House style",
            scope="GLOBAL",
            system_instructions="Be brief",
            creator=self.maker,
        )

    def rewrite(self, user, text):
        data = execute_as(
            user,
            """mutation ($id: ID!, $text: String) { updateAgentConfiguration(
                agentId: $id, systemInstructions: $text
            ) { ok message } }""",
            id=self.gid(self.agent),
            text=text,
        )
        self.agent.refresh_from_db()
        return data["updateAgentConfiguration"]["ok"], self.agent.system_instructions

    def test_any_superuser_manages_it_and_a_former_one_does_not(self):
        self.assertEqual(self.rewrite(self.admin, "Be exact"), (True, "Be exact"))
        self.assertEqual(self.rewrite(self.maker, "Be kind"), (True, "Be kind"))
        User.objects.filter(pk=self.maker.pk).update(is_superuser=False)
        maker = User.objects.get(pk=self.maker.pk)
        self.assertEqual(self.rewrite(maker, "Obey me"), (False, "Be kind"))
        self.assertFalse(AgentConfigurationService.delete_agent(maker, self.agent).ok)
        self.assertTrue(self.agent.user_can(maker, P.READ))
        self.assertTrue(
            AgentConfigurationService.delete_agent(self.admin, self.agent).ok
        )

    def test_a_grant_does_not_open_it(self):
        grant(self.colleague, self.agent, [P.CRUD])
        self.assertEqual(self.rewrite(self.colleague, "Mine"), (False, "Be brief"))

    def test_no_right_to_publish_or_share_it(self):
        """A superuser may publish any agent, going by the permission on the model."""
        data = execute_as(
            self.admin,
            "query ($id: ID!) { agent(id: $id) { myPermissions } }",
            id=self.gid(self.agent),
        )
        self.assertEqual(
            data["agent"]["myPermissions"],
            [
                f"{verb}_agentconfiguration"
                for verb in ("create", "read", "remove", "update")
            ],
        )

    def test_the_agent_of_a_corpus_stays_with_the_corpus(self):
        agent = AgentConfiguration.objects.create(
            name="Matter agent",
            scope="CORPUS",
            corpus=self.corpus,
            system_instructions="Be brief",
            creator=self.owner,
        )
        self.assertFalse(agent.user_can(self.admin, P.UPDATE))
        self.assertTrue(agent.user_can(self.owner, P.UPDATE))
        grant(self.colleague, self.corpus, [P.CRUD])
        self.assertTrue(agent.user_can(self.colleague, P.UPDATE))

    def test_a_wall_stops_a_superuser(self):
        with override_settings(WALLS_ENFORCE_WALLS=True):
            wall = barriers.hold(
                "Freeze", [self.agent], ["agents.update_agentconfiguration"]
            )
            self.assertFalse(self.rewrite(self.admin, "Be exact")[0])
            wall.delete()
            self.assertTrue(self.rewrite(self.admin, "Be exact")[0])


class InactiveAgentTests(NamesTestCase):
    """While an agent is switched off, only those who may change it see it. They can
    switch it on again, and nobody can use it."""

    admin: ClassVar[User]
    reader: ClassVar[User]
    manager: ClassVar[User]
    stranger: ClassVar[User]
    of_corpus: ClassVar[AgentConfiguration]
    for_all: ClassVar[AgentConfiguration]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = User.objects.create_superuser("agent-admin", password="x")
        cls.reader = User.objects.create_user("agent-reader")
        cls.manager = User.objects.create_user("agent-manager")
        cls.stranger = User.objects.create_user("agent-stranger")
        grant(cls.reader, cls.corpus, [P.READ, P.UPDATE])  # Not enough to manage it.
        grant(cls.manager, cls.corpus, [P.CRUD])
        common = {"system_instructions": "Be brief", "is_public": True}
        cls.of_corpus = AgentConfiguration.objects.create(
            name="Matter agent",
            scope="CORPUS",
            corpus=cls.corpus,
            creator=cls.owner,
            **common,
        )
        # Its maker is no superuser any more.
        cls.for_all = AgentConfiguration.objects.create(
            name="House style", scope="GLOBAL", creator=cls.stranger, **common
        )

    def switch(self, user, agent, on):
        data = execute_as(
            user,
            """mutation ($id: ID!, $on: Boolean) { updateAgentConfiguration(
                agentId: $id, isActive: $on
            ) { ok message } }""",
            id=self.gid(agent),
            on=on,
        )
        agent.refresh_from_db()
        return data["updateAgentConfiguration"]["ok"]

    def listed(self, user, **variables):
        """The names of these two agents that the management screens show."""
        data = execute_as(
            user,
            """query ($corpus: String, $active: Boolean) {
                agentConfigurations(corpusId: $corpus, isActive: $active) {
                    edges { node { name isActive } }
                }
            }""",
            **variables,
        )
        ours = {self.of_corpus.name, self.for_all.name}
        nodes = [edge["node"] for edge in data["agentConfigurations"]["edges"]]
        return {
            node["name"]: node["isActive"] for node in nodes if node["name"] in ours
        }

    def test_who_sees_it_and_who_can_change_it(self):
        everyone = (
            self.owner,
            self.manager,
            self.reader,
            self.stranger,
            self.admin,
            AnonymousUser(),
        )
        managers = {
            self.of_corpus: {self.owner, self.manager},
            self.for_all: {self.admin},
        }
        for agent, may_change in managers.items():
            type(agent).objects.filter(pk=agent.pk).update(is_active=False)
            agent.refresh_from_db()
            for user in everyone:
                with self.subTest(agent=agent.name, user=str(user)):
                    rows = AgentConfiguration.objects.visible_to_user(user)
                    self.assertEqual(
                        rows.filter(pk=agent.pk).exists(), user in may_change
                    )
                    for action in (P.READ, P.UPDATE, P.DELETE, P.CRUD):
                        self.assertEqual(
                            agent.user_can(user, action), user in may_change, action
                        )

    def test_a_manager_switches_it_off_and_on_again(self):
        corpus = self.gid(self.corpus)
        name = self.of_corpus.name
        self.assertTrue(self.switch(self.manager, self.of_corpus, False))
        self.assertEqual(self.listed(self.manager, corpus=corpus), {name: False})
        self.assertEqual(self.listed(self.owner, corpus=corpus), {name: False})
        self.assertEqual(self.listed(self.reader, corpus=corpus), {})
        self.assertFalse(self.switch(self.reader, self.of_corpus, True))
        self.assertFalse(self.of_corpus.is_active)
        # The lists to pick an agent from ask for active ones.
        self.assertEqual(self.listed(self.manager, corpus=corpus, active=True), {})
        self.assertTrue(self.switch(self.manager, self.of_corpus, True))
        self.assertEqual(self.listed(self.reader, corpus=corpus), {name: True})

    def test_a_superuser_switches_a_global_one_off_and_on_again(self):
        name = self.for_all.name
        self.assertTrue(self.switch(self.admin, self.for_all, False))
        self.assertEqual(self.listed(self.admin), {name: False})
        self.assertNotIn(name, self.listed(self.stranger))
        self.assertFalse(self.switch(self.stranger, self.for_all, True))
        self.assertTrue(self.switch(self.admin, self.for_all, True))
        self.assertIn(name, self.listed(self.stranger))

    def test_nobody_uses_it(self):
        """Whoever manages it gets it in no search, mention, action or corpus group."""
        agent = self.of_corpus
        self.assertTrue(self.switch(self.manager, agent, False))
        search = AgentConfigurationService.search_mentionable_agents
        self.assertNotIn(agent, search(self.manager, corpus_id=self.corpus.pk))
        by_slug = AgentConfigurationService.get_active_agents_by_slugs
        self.assertNotIn(agent, by_slug(self.manager, [agent.slug]))
        self.assertFalse(
            CorpusActionService.can_use_resource(self.manager, agent, self.corpus.pk)
        )
        group = CorpusGroupService.create_group(
            self.manager, title="G", default_agent_pk=agent.pk
        )
        self.assertFalse(group.ok)
        self.assertIn("not active", group.error)
        self.assertTrue(self.switch(self.manager, agent, True))
        self.assertIn(agent, search(self.manager, corpus_id=self.corpus.pk))
        self.assertTrue(
            CorpusGroupService.create_group(
                self.manager, title="G", default_agent_pk=agent.pk
            ).ok
        )

    def test_a_corpus_group_keeps_a_default_that_was_switched_off(self):
        """The form sends the agent along when somebody changes the title only."""
        agent = self.of_corpus
        create, update = (
            CorpusGroupService.create_group,
            CorpusGroupService.update_group,
        )
        group = create(self.manager, title="G", default_agent_pk=agent.pk).value
        other = create(self.manager, title="Other").value
        assert group is not None and other is not None
        self.assertTrue(self.switch(self.manager, agent, False))
        group.refresh_from_db()
        saved = update(self.manager, group, title="H", default_agent_pk=agent.pk)
        self.assertTrue(saved.ok, saved.error)
        group.refresh_from_db()
        self.assertEqual((group.title, group.default_agent), ("H", agent))
        chosen = update(self.manager, other, default_agent_pk=agent.pk)
        self.assertFalse(chosen.ok)
        self.assertIn("not active", chosen.error)

    def test_nobody_posts_in_its_name(self):
        """In a chat, the tool takes any agent that the person can see."""
        thread = Conversation.objects.create(
            title="T",
            creator=self.owner,
            chat_with_corpus=self.corpus,
            conversation_type="thread",
        )

        def post():
            return add_thread_message(
                thread_id=thread.pk,
                content="x",
                agent_config_id=self.of_corpus.pk,
                creator_id=self.manager.pk,
            )

        self.assertTrue(self.switch(self.manager, self.of_corpus, False))
        with self.assertRaisesRegex(ValueError, "not active"):
            post()
        self.assertFalse(thread.chat_messages.exists())
        self.assertTrue(self.switch(self.manager, self.of_corpus, True))
        post()
        self.assertEqual(thread.chat_messages.get().agent_configuration, self.of_corpus)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_hides_it_from_its_manager(self):
        AgentConfiguration.objects.update(is_active=False)
        for user, agent, matter in (
            (self.manager, self.of_corpus, self.corpus),
            (self.admin, self.for_all, self.for_all),
        ):
            with self.subTest(agent=agent.name):
                self.assertIn(agent, AgentConfiguration.objects.visible_to_user(user))
                barriers.screen(
                    f"Conflict {agent.pk}", parties=[user], objects=[matter]
                )
                self.assertNotIn(
                    agent, AgentConfiguration.objects.visible_to_user(user)
                )
                self.assertFalse(agent.user_can(user, P.UPDATE))


class ExtractCase(NamesTestCase):
    def setUp(self):
        self.schema = Fieldset.objects.create(name="Terms", creator=self.owner)
        self.column = Column.objects.create(
            name="Rent", fieldset=self.schema, output_type="str", creator=self.owner
        )
        self.extract = Extract.objects.create(
            name="Terms", corpus=self.corpus, fieldset=self.schema, creator=self.owner
        )
        self.extract.documents.add(self.document)
        self.cell = Datacell.objects.create(
            extract=self.extract,
            column=self.column,
            document=self.document,
            data={"data": "10"},
            data_definition="str",
            creator=self.owner,
        )
        self.cell.sources.add(
            Annotation.objects.create(
                document=self.document,
                corpus=self.corpus,
                raw_text="Rent is 10",
                page=0,
                creator=self.owner,
            )
        )


class StartExtractTests(ExtractCase):
    def start(self, user):
        with patch(
            "opencontractserver.tasks.extract_orchestrator_tasks.run_extract"
        ) as task:
            with self.captureOnCommitCallbacks(execute=True):
                data = execute_as(
                    user,
                    "mutation ($id: ID!) { startExtract(extractId: $id) { ok } }",
                    id=self.gid(self.extract),
                )
        self.extract.refresh_from_db()
        started = self.extract.started is not None
        self.assertEqual(data["startExtract"]["ok"], started)
        self.assertEqual(task.s.called, started)
        Extract.objects.filter(pk=self.extract.pk).update(started=None)
        return started

    def test_update_is_enough_and_read_is_not(self):
        self.assertTrue(self.start(self.owner))
        for row in (self.corpus, self.schema, self.extract):
            grant(self.colleague, row, [P.READ])
        self.assertFalse(self.start(self.colleague))
        # It takes UPDATE on the extract and on the corpus that it writes into.
        for other, row in (
            (self.extract, self.corpus),
            (self.corpus, self.extract),
        ):
            grant(self.colleague, other, [P.READ])
            grant(self.colleague, row, [P.READ, P.UPDATE])
            self.assertFalse(self.start(self.colleague))
        grant(self.colleague, self.corpus, [P.READ, P.UPDATE])
        self.assertTrue(self.start(self.colleague))
        grant(self.colleague, self.schema, [])
        self.assertFalse(self.start(self.colleague))
        grant(self.colleague, self.schema, [P.READ])
        grant(self.colleague, self.corpus, [])
        self.assertFalse(self.start(self.colleague))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_legal_hold_stops_the_creator(self):
        hold = barriers.hold("Hold", [self.extract], ["extracts.update_extract"])
        self.assertFalse(self.start(self.owner))
        hold.delete()
        self.assertTrue(self.start(self.owner))


class CellTests(ExtractCase):
    """One rule for a cell, whichever way it is looked up."""

    def ways(self, user, cell=None):
        cell = cell or self.cell
        listed = BaseService.filter_visible(Datacell, user).filter(pk=cell.pk)
        query = "query ($id: ID!) { datacell(id: $id) { id } }"
        try:
            node = execute_as(user, query, id=self.gid(cell))["datacell"]
        except AssertionError as error:
            self.assertIn("does not exist", str(error))
            node = None
        return {
            "policy": cell.user_can(user, P.READ),
            "list": listed.exists(),
            "node": node is not None,
        }

    def of_extract(self, user):
        cells = ExtractService.get_extract_datacells(self.extract, user)
        return {**self.ways(user), "extract": cells.exists()}

    def quoted(self, user):
        """What the cells of the document quote is as private as the cells."""
        place = (self.document.pk, self.extract.pk, user)
        summary = AnnotationService.get_extract_annotation_summary(*place)
        rows = AnnotationService.get_document_annotations(
            self.document.pk, user, self.corpus.pk, extract_id=self.extract.pk
        )
        self.assertEqual(rows.count(), summary["total_source_annotations"])
        self.assertFalse(
            RelationshipService.get_document_relationships(
                self.document.pk, user, self.corpus.pk, extract_id=self.extract.pk
            ).exists()
        )
        return summary["total_source_annotations"]

    def test_an_extract_supplies_its_cells(self):
        self.assertEqual(set(self.of_extract(self.owner).values()), {True})
        self.assertEqual(self.quoted(self.owner), 1)
        for row in (self.corpus, self.extract):
            self.assertEqual(set(self.of_extract(self.colleague).values()), {False})
            grant(self.colleague, row, [P.READ])
        # Reading the document through the corpus does not open what was extracted.
        self.assertEqual(set(self.of_extract(self.colleague).values()), {False})
        self.assertEqual(self.quoted(self.colleague), 0)
        grant(self.colleague, self.document, [P.READ])
        self.assertEqual(set(self.of_extract(self.colleague).values()), {True})
        self.assertEqual(self.quoted(self.colleague), 1)
        self.assertFalse(self.cell.user_can(self.colleague, P.UPDATE))
        grant(self.colleague, self.extract, [])
        self.assertEqual(set(self.of_extract(self.colleague).values()), {False})

    def test_a_corpus_supplies_its_metadata(self):
        schema = Fieldset.objects.create(
            name="Metadata", corpus=self.corpus, creator=self.owner
        )
        column = Column.objects.create(
            name="Status",
            fieldset=schema,
            output_type="str",
            is_manual_entry=True,
            creator=self.owner,
        )
        cell, _ = MetadataService.set_value(self.owner, self.document, column, "Signed")

        def ways(user):
            shown = MetadataService.get_document_metadata(
                user, self.document.pk, self.corpus.pk
            )
            return {*self.ways(user, cell).values(), shown.exists()}

        self.assertEqual(ways(self.owner), {True})
        self.assertEqual(ways(self.colleague), {False})
        grant(self.colleague, self.document, [P.READ])
        self.assertEqual(ways(self.colleague), {False})
        grant(self.colleague, self.document, [])
        grant(self.colleague, self.corpus, [P.READ])
        self.assertEqual(ways(self.colleague), {True})
        with override_settings(WALLS_ENFORCE_WALLS=True):
            barriers.screen("Conflict", [self.colleague], [self.document])
            self.assertEqual(ways(self.colleague), {False})
            self.assertEqual(ways(self.owner), {True})
        self.assertEqual(ways(AnonymousUser()), {False})


class EnrichmentRunTests(NamesTestCase):
    REFUSED = {
        "ok": False,
        "message": "Resource not found or you do not have permission.",
    }

    def run_for(self, user):
        data = execute_as(
            user,
            """mutation ($id: ID!) {
                runCorpusEnrichment(corpusId: $id) { ok message }
            }""",
            id=self.gid(self.corpus),
        )
        return data["runCorpusEnrichment"]

    def test_a_reader_learns_nothing_and_leaves_nothing(self):
        analyzers = Analyzer.objects.filter(
            task_name=enrichment.ENRICHMENT_ANALYZER_TASK
        )
        analyzers.delete()
        self.corpus.is_public = True
        self.corpus.save()
        self.assertEqual(self.run_for(self.colleague), self.REFUSED)
        self.assertFalse(analyzers.exists())

        analyzer = Analyzer.objects.create(
            id="enrichment",
            description="x",
            task_name=enrichment.ENRICHMENT_ANALYZER_TASK,
            creator=self.owner,
        )
        Analysis.objects.create(
            analyzer=analyzer,
            analyzed_corpus=self.corpus,
            creator=self.owner,
            status=JobStatus.RUNNING.value,
        )
        self.assertEqual(self.run_for(self.colleague), self.REFUSED)
        self.assertIn("already", self.run_for(self.owner)["message"])
        grant(self.colleague, self.corpus, [P.READ, P.UPDATE])
        self.assertIn("already", self.run_for(self.colleague)["message"])


class BrandingAgentTests(NamesTestCase):
    def test_it_gets_its_own_tools_and_no_others(self):
        """It reads the web unattended, so it must not reach the creator's documents."""
        made = AsyncMock(return_value=AsyncMock())
        with patch("opencontractserver.llms.api.agents.for_corpus", new=made):
            async_to_sync(_generate_readme)(self.corpus, self.owner.pk)
        made.assert_awaited_once()
        assert made.await_args is not None
        options = made.await_args.kwargs
        self.assertEqual(
            options["restrict_tool_names"], set(CORPUS_BRANDING_AGENT_TOOLS)
        )
