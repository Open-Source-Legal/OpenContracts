"""Lists return each row once without ``DISTINCT``, and their pages have an order.

``DISTINCT`` compares and sorts every row the user can read before the first page.
"""

from django.contrib.auth.models import AnonymousUser

from config.graphql.core.relay import resolve_connection_from_iterable
from opencontractserver.analyzer.models import Analysis
from opencontractserver.annotations.models import Annotation
from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
    CorpusModerator,
    ModerationAction,
    ModerationActionType,
)
from opencontractserver.shared.services.authorization.discussions import (
    moderation_history,
)
from opencontractserver.shared.services.authorization.policies import POLICIES, visible
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning import test_policies
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id


def multiplying_joins(rows) -> list[str]:
    """Tables that ``rows`` joins through a relation to many rows."""
    joins = rows.query.alias_map.values()
    return [
        join.table_name
        for join in joins
        if getattr(getattr(join, "join_field", None), "multiple", False)
    ]


class ListsWithoutDuplicatesTests(test_policies.PolicyCase):
    def test_no_rule_joins_a_relation_to_many_rows(self):
        for label, row in self.rows.items():
            for user in (self.owner, self.superuser, AnonymousUser()):
                with self.subTest(label=label, user=str(user)):
                    listed = visible(type(row)._default_manager.all(), user)
                    self.assertEqual(multiplying_joins(listed), [])
                    self.assertFalse(listed.query.distinct)
        self.assertEqual(set(self.rows), set(POLICIES))

    def test_the_guard_notices_such_a_join(self):
        shared = Conversation.objects.filter(chat_messages__creator=self.owner)
        self.assertEqual(multiplying_joins(shared), ["conversations_chatmessage"])

    def test_an_analyzer_that_ran_several_times_is_found_once(self):
        first = self.rows["analyzer.analysis"]
        runs = [first] + [
            Analysis.objects.create(
                analyzer=first.analyzer,
                analyzed_corpus=self.corpus,
                creator=self.owner,
            )
            for _ in range(2)
        ]
        query = """
            query ($runs: String) {
                analyzers(usedInAnalysisIds: $runs) { totalCount edges { node { id } } }
            }
        """
        ids = ",".join(to_global_id("AnalysisType", run.pk) for run in runs)
        found = execute_as(self.owner, query, runs=ids)["analyzers"]
        self.assertEqual((found["totalCount"], len(found["edges"])), (1, 1))

    def test_moderation_history_with_several_moderators(self):
        thread = Conversation.objects.create(
            title="Thread",
            chat_with_corpus=self.corpus,
            creator=self.owner,
            conversation_type=ConversationTypeChoices.THREAD,
        )
        for name in ("first", "second", "third"):
            CorpusModerator.objects.create(
                corpus=self.corpus,
                user=User.objects.create_user(username=name),
                assigned_by=self.owner,
                creator=self.owner,
            )
        done = ModerationAction.objects.create(
            conversation=thread,
            action_type=ModerationActionType.LOCK_THREAD,
            moderator=self.owner,
            creator=self.owner,
        )
        here = ModerationAction.objects.filter(conversation=thread)
        for user in (self.owner, User.objects.get(username="second")):
            with self.subTest(user=str(user)):
                self.assertEqual(list(moderation_history(here, user)), [done])

    def test_pages_of_a_list_without_an_order_cover_it_once(self):
        source = self.rows["annotations.annotation"]
        for number in range(7):
            Annotation.objects.create(
                raw_text=f"Clause {number}",
                document=source.document,
                corpus=self.corpus,
                creator=self.owner,
            )
        listed = BaseService.filter_visible(Annotation, self.owner).order_by()
        pages = []
        for offset in range(0, listed.count(), 3):
            page = resolve_connection_from_iterable(
                listed, {"first": 3, "offset": offset}
            )
            pages += [edge.node.pk for edge in page.edges]
        self.assertEqual(pages, sorted(listed.values_list("pk", flat=True)))
