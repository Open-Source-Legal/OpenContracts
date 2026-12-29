"""Who runs an agent for everyone, starts an extract or an analyzer, and reads cells."""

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
from opencontractserver.corpuses.services.branding import _generate_readme
from opencontractserver.enrichment import constants as enrichment
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService, MetadataService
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
        self.admin = User.objects.create_superuser("admin", password="x")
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
        with patch("config.graphql.extract_mutations.run_extract") as task:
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
        grant(self.colleague, self.extract, [P.READ, P.UPDATE])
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
