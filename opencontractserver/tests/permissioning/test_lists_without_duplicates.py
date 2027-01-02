"""Lists return each row once without ``DISTINCT``, and their pages have an order.

``DISTINCT`` compares and sorts every row the user can read before the first page.
"""

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from config.graphql.core.relay import (
    _in_fixed_order,
    resolve_connection_from_iterable,
)
from config.graphql.filters import labelled_from_set
from opencontractserver.analyzer.models import Analysis
from opencontractserver.analyzer.services import AnalysisService
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.annotations.services import (
    AnnotationService,
    RelationshipService,
)
from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
    CorpusModerator,
    ModerationAction,
    ModerationActionType,
)
from opencontractserver.conversations.services.conversation_service import (
    ConversationService,
)
from opencontractserver.documents.models import Document, DocumentRelationship
from opencontractserver.documents.services import DocumentRelationshipService
from opencontractserver.extracts.services import ExtractService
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

    def service_lists(self, user):
        """What services build on the rules, with the filters that lead to many rows."""
        corpus, source = self.corpus.pk, self.documents[0].pk
        extract, analysis = (
            self.rows["extracts.extract"],
            self.rows["analyzer.analysis"],
        )
        relationships = RelationshipService.get_document_relationships
        in_corpus = AnnotationService.get_corpus_annotations(corpus, user)
        label_set = to_global_id("LabelSetType", self.rows["annotations.labelset"].pk)
        return {
            "annotations of a document": AnnotationService.get_document_annotations(
                source, user, corpus
            ),
            "annotations of a corpus": in_corpus,
            "labelled": in_corpus.filter(labelled_from_set(user, label_set)),
            "text": AnnotationService.search_corpus_annotation_text(
                corpus_id=corpus, user=user, phrase="text", document_id=source
            ),
            "relationships of a document": relationships(source, user, corpus),
            "on pages": relationships(source, user, corpus, pages=[1]),
            "quoted": relationships(source, user, corpus, extract_id=extract.pk),
            "quoted at both ends": relationships(
                source, user, corpus, extract_id=extract.pk, strict_extract_mode=True
            ),
            "relationships of a corpus": RelationshipService.get_corpus_relationships(
                corpus, user
            ),
            "links": DocumentRelationshipService.get_relationships_for_document(
                user, source, corpus
            ),
            "analyses": AnalysisService.get_visible_analyses(user, corpus),
            "results": AnalysisService.get_analysis_annotations(analysis, user),
            "extracts": ExtractService.get_visible_extracts(user, corpus),
            "cells": ExtractService.get_extract_datacells(extract, user),
        }

    def test_no_list_of_a_service_does_either(self):
        for user in (self.owner, self.superuser, AnonymousUser()):
            for name, listed in self.service_lists(user).items():
                with self.subTest(name, user=str(user)):
                    self.assertEqual(multiplying_joins(listed), [])
                    self.assertFalse(listed.query.distinct)

    def test_a_relationship_with_many_ends_is_listed_once(self):
        document = self.documents[0]
        common = {"document": document, "corpus": self.corpus, "creator": self.owner}
        link = Relationship.objects.create(**common)
        ends = [Annotation.objects.create(page=1, **common) for _ in range(4)]
        link.source_annotations.set(ends[:3])
        link.target_annotations.set(ends[2:])
        cell = self.rows["extracts.datacell"]
        for quoted, either, both in (
            (ends, [link], [link]),
            (ends[:2], [link], []),
            (ends[3:], [link], []),
            ([], [], []),
        ):
            cell.sources.set(quoted)
            for strict, expected in ((False, either), (True, both)):
                with self.subTest(quoted=len(quoted), strict=strict):
                    listed = RelationshipService.get_document_relationships(
                        document.pk,
                        self.owner,
                        self.corpus.pk,
                        pages=[1],
                        extract_id=cell.extract_id,
                        strict_extract_mode=strict,
                    )
                    self.assertEqual(list(listed), expected)
                    self.assertEqual(listed.count(), len(expected))

    def test_shared_parser_output_is_found_by_text(self):
        """Copies of a file share it. One of them is asked about."""
        shared = StructuralAnnotationSet.objects.create(content_hash="lists")
        Document.objects.filter(pk__in=[row.pk for row in self.documents]).update(
            structural_annotation_set=shared
        )
        heading = Annotation.objects.create(
            structural_set=shared,
            structural=True,
            raw_text="Governing law",
            creator=self.owner,
        )
        for document in (None, self.documents[0].pk):
            with self.subTest(document=document):
                found = AnnotationService.search_corpus_annotation_text(
                    corpus_id=self.corpus.pk,
                    user=self.owner,
                    phrase="governing",
                    document_id=document,
                )
                self.assertEqual(list(found), [heading])

    def test_annotations_are_listed_by_the_set_of_their_label(self):
        label = AnnotationLabel.objects.create(text="Rent", creator=self.owner)
        sets = [
            LabelSet.objects.create(title=title, creator=self.owner)
            for title in ("One", "Two")
        ]
        for label_set in sets:
            label_set.annotation_labels.add(label)
        source = self.rows["annotations.annotation"]
        Annotation.objects.filter(pk=source.pk).update(annotation_label=label)
        found = execute_as(
            self.owner,
            """query ($set: ID, $corpus: ID) { annotations(
                usesLabelFromLabelsetId: $set, corpusId: $corpus
            ) { totalCount edges { node { rawText } } } }""",
            set=to_global_id("LabelSetType", sets[0].pk),
            corpus=to_global_id("CorpusType", self.corpus.pk),
        )["annotations"]
        self.assertEqual((found["totalCount"], len(found["edges"])), (1, 1))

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
                self.assertEqual(
                    list(ConversationService.moderation_history(here, user)), [done]
                )

    def test_no_query_of_the_api_does_either(self):
        corpus = to_global_id("CorpusType", self.corpus.pk)
        source = to_global_id("DocumentType", self.documents[0].pk)
        asked = {
            "documentRelationships": f'(corpusId: "{corpus}", first: 5)',
            "bulkDocRelationships": f'(corpusId: "{corpus}", documentId: "{source}")',
            "document": f'(id: "{source}")',
        }
        connection_of_ids = "edges { node { id } }"
        selections = {
            "documentRelationships": connection_of_ids,
            "bulkDocRelationships": "id",
            "document": f"pathRecords(first: 5) {{ {connection_of_ids} }}",
        }
        for field, args in asked.items():
            listed = selections[field]
            with self.subTest(field), CaptureQueriesContext(connection) as captured:
                data = execute_as(self.owner, f"{{ {field}{args} {{ {listed} }} }}")
            self.assertTrue(data[field])
            for each in captured:
                self.assertNotIn('SELECT DISTINCT "documents_', each["sql"])

    def read_in_pages(self, field, args, size=3):
        """The IDs of the rows that a connection returns page by page."""
        found, cursor = [], ""
        while True:
            page = execute_as(
                self.owner,
                f"""{{ {field}({args}, first: {size}, after: "{cursor}") {{
                    pageInfo {{ hasNextPage endCursor }} edges {{ node {{ id }} }}
                }} }}""",
            )[field]
            found += [edge["node"]["id"] for edge in page["edges"]]
            if not page["pageInfo"]["hasNextPage"]:
                return found
            cursor = page["pageInfo"]["endCursor"]

    def test_pages_cover_rows_that_sort_alike_once(self):
        source = self.rows["annotations.annotation"]
        place = {"corpus": self.corpus, "creator": self.owner}
        for number in range(40):
            Annotation.objects.create(
                raw_text=f"Clause {number}", page=1, document=source.document, **place
            )
            DocumentRelationship.objects.create(
                source_document=self.documents[0],
                target_document=self.documents[1],
                relationship_type="NOTES",
                data={"note": number},
                **place,
            )
        now = timezone.now()
        for model in (Annotation, DocumentRelationship):
            model.objects.update(created=now, modified=now)
        corpus = f'corpusId: "{to_global_id("CorpusType", self.corpus.pk)}"'
        for field, args, sorts in (
            ("annotations", corpus, ("page", "-page", "created", "-modified")),
            ("documentRelationships", corpus, (None,)),
            ("searchAnnotationsForMention", f'{corpus}, textSearch: "Clause"', (None,)),
        ):
            for sort in sorts:
                with self.subTest(field, sort=sort):
                    order = f', orderBy: "{sort}"' if sort else ""
                    found = self.read_in_pages(field, args + order)
                    self.assertGreaterEqual(len(found), 40)
                    self.assertEqual(len(found), len(set(found)))
                    every = self.read_in_pages(field, args + order, size=100)
                    self.assertEqual(found, every)

    def test_the_key_of_a_row_settles_its_place(self):
        rows = BaseService.filter_visible(Annotation, self.owner)
        for keys, expected in (
            ((), ("pk",)),
            (("page",), ("page", "pk")),
            (("-id",), ("-id",)),
            (("page", "-pk"), ("page", "-pk")),
        ):
            with self.subTest(keys=keys):
                listed = _in_fixed_order(rows.order_by(*keys))
                self.assertEqual(listed.query.order_by, expected)
        loaded = rows.order_by("page")
        list(loaded)
        for kept in (loaded, rows.order_by("page")[:2]):
            self.assertIs(_in_fixed_order(kept), kept)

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
