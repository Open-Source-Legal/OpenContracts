"""Authorization of corpus actions at configuration, dispatch and execution."""

from types import SimpleNamespace

from django.test import TestCase

from config.graphql.schema import schema
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


class CorpusActionScopeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.editor = User.objects.create_user(username="editor")
        self.corpus = Corpus.objects.create(title="Corpus", creator=self.owner)
        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.action = CorpusAction.objects.create(
            name="Review",
            corpus=self.corpus,
            creator=self.owner,
            trigger="add_document",
            task_instructions="Review",
        )
        self.action_id = to_global_id("CorpusActionType", self.action.pk)

    def execute(self, user, mutation, **variables):
        response = schema.execute_sync(
            mutation,
            variable_values=variables,
            context_value=SimpleNamespace(user=user),
        )
        self.assertIsNone(response.errors)
        assert response.data is not None
        return next(iter(response.data.values()))["ok"]

    def test_global_setting_requires_admin_on_create_and_update(self):
        create = """mutation($c:ID!, $allCorpora:Boolean!) {
            createCorpusAction(corpusId:$c, trigger:"add_document",
                taskInstructions:"Read", runOnAllCorpuses:$allCorpora) { ok }
        }"""
        corpus_id = to_global_id("CorpusType", self.corpus.pk)
        self.assertFalse(self.execute(self.owner, create, c=corpus_id, allCorpora=True))
        self.assertFalse(
            self.execute(
                self.owner,
                """mutation($id:ID!) {
            updateCorpusAction(id:$id, runOnAllCorpuses:true) { ok }
        }""",
                id=self.action_id,
            )
        )
        self.assertFalse(CorpusAction.objects.filter(run_on_all_corpuses=True).exists())
        self.assertTrue(self.execute(self.owner, create, c=corpus_id, allCorpora=False))

    def test_readable_agent_bound_to_another_corpus_is_rejected(self):
        other = Corpus.objects.create(title="Other", creator=self.owner)
        agent = AgentConfiguration.objects.create(
            name="Local agent",
            creator=self.owner,
            scope="CORPUS",
            corpus=other,
            system_instructions="Review",
            is_active=True,
        )
        agent_id = to_global_id("AgentConfigurationType", agent.pk)
        self.assertTrue(agent.user_can(self.owner, P.READ))
        self.assertFalse(
            self.execute(
                self.owner,
                """mutation($c:ID!, $a:ID!) {
            createCorpusAction(corpusId:$c, trigger:"add_document",
                taskInstructions:"Read", agentConfigId:$a) { ok }
        }""",
                c=to_global_id("CorpusType", self.corpus.pk),
                a=agent_id,
            )
        )
        self.assertFalse(
            self.execute(
                self.owner,
                """mutation($id:ID!, $a:ID!) {
            updateCorpusAction(id:$id, agentConfigId:$a) { ok }
        }""",
                id=self.action_id,
                a=agent_id,
            )
        )
        self.assertFalse(CorpusAction.objects.filter(agent_config=agent).exists())

    def test_installer_losing_update_stops_changes_and_dispatch(self):
        self.action.creator = self.editor
        self.action.save()
        grant(self.editor, self.action, [P.CRUD])
        grant(self.editor, self.corpus, [P.READ])
        self.assertFalse(
            self.execute(
                self.editor,
                """mutation($id:ID!) {
            updateCorpusAction(id:$id, name:"Changed") { ok }
        }""",
                id=self.action_id,
            )
        )
        self.assertFalse(
            self.execute(
                self.editor,
                """mutation($id:String!) {
            deleteCorpusAction(id:$id) { ok }
        }""",
                id=self.action_id,
            )
        )
        self.action.refresh_from_db()
        self.assertEqual(self.action.name, "Review")
