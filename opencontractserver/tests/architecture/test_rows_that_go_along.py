"""Whoever deletes or copies a row reaches others. Somebody has to ask about those too.

Every place that deletes or copies says here what asks about the rest, and every relation
by which the database deletes says why whoever deletes the one may delete the other.
``tests/permissioning/test_rows_that_go_along.py`` has the cases themselves.
"""

from functools import partial
from typing import Any

import pytest
from django.apps import apps
from django.db.models import CASCADE
from django.db.models.deletion import get_candidate_relations_to_delete

from opencontractserver.shared.access_write_audit import copies, deletes
from opencontractserver.shared.architecture_audit import (
    iter_authorization_consumers,
    iter_production_modules,
)
from opencontractserver.shared.services.authorization.deletion import (
    TREES_OF_A_SERVICE,
    _tree_field,
)
from opencontractserver.shared.services.authorization.policies import (
    DECIDED_ELSEWHERE,
    POLICIES,
)
from opencontractserver.tests.architecture.listed import ROOT, assert_only

_GRAPHQL = "config/graphql"
_SERVER = "opencontractserver"
_ENRICHMENT = f"{_SERVER}/enrichment"

# Nothing goes along with a row of these models, which ``test_these_rows_go_alone`` checks.
ALONE = {
    f"{_SERVER}/badges/services/badge_service.py::revoke": "badges.UserBadge",
    f"{_SERVER}/documents/services/relationships.py"
    "::delete": "documents.DocumentRelationship",
    f"{_SERVER}/documents/services/relationships.py"
    "::delete_all": "documents.DocumentRelationship",
    f"{_SERVER}/extracts/services/metadata.py"
    "::delete_document_value": "extracts.Datacell",
    f"{_SERVER}/documents/services/ingestion_sources.py"
    "::delete": "documents.IngestionSource",
    f"{_SERVER}/conversations/services/moderators.py"
    "::dismiss": "conversations.CorpusModerator",
    f"{_SERVER}/conversations/services/votes.py"
    "::take_back_from_message": "conversations.MessageVote",
    f"{_SERVER}/conversations/services/votes.py"
    "::take_back_from_thread": "conversations.ConversationVote",
    f"{_SERVER}/corpuses/services/votes.py::remove_vote": "corpuses.CorpusVote",
    f"{_SERVER}/agents/services/agent_configuration_service.py"
    "::delete_agent": "agents.AgentConfiguration",
    f"{_SERVER}/corpuses/services/corpus_category_service.py"
    "::delete_category": "corpuses.CorpusCategory",
    f"{_SERVER}/corpuses/services/corpus_groups.py"
    "::delete_group": "corpuses.CorpusGroup",
    f"{_SERVER}/notifications/services/notification_service.py"
    "::delete_for_user": "notifications.Notification",
    f"{_SERVER}/tasks/badge_tasks.py::revoke_badges_by_criteria": "badges.UserBadge",
    f"{_ENRICHMENT}/services/authority_frontier_service.py"
    "::delete_rows": "annotations.AuthorityFrontier",
    f"{_ENRICHMENT}/services/authority_mapping_service.py"
    "::delete": "annotations.AuthorityKeyEquivalence",
    f"{_ENRICHMENT}/services/authority_namespace_service.py"
    "::delete": "annotations.AuthorityNamespace",
    # For authority administrators (``authorities.py::_sync_relationships``), and a pack
    # that one of them installs.
    f"{_ENRICHMENT}/services/authority_relationship_service.py"
    "::upsert_for_source": "annotations.AuthorityRelationship",
    f"{_ENRICHMENT}/services/authority_relationship_service.py"
    "::load_declarations": "annotations.AuthorityRelationship",
    # The links that the enrichment itself has drawn and no longer finds.
    f"{_ENRICHMENT}/writer.py"
    "::_reconcile_document_graph": "documents.DocumentRelationship",
}

# What asks about the rows that go along, where the function does not do it itself.
ASKED_ELSEWHERE = {
    f"{_SERVER}/corpuses/services/folders.py::delete_folder": (
        "folder_that_has_to_stay, for every folder below. The documents go to the trash."
    ),
    f"{_SERVER}/corpuses/services/lifecycle.py::empty_corpus": (
        "folder_that_has_to_stay, for every folder of the corpus."
    ),
    f"{_SERVER}/corpuses/services/corpus_service.py::delete_corpus": (
        "deletion_error, for the corpus and for its memory."
    ),
    f"{_SERVER}/documents/document_service.py::delete_documents": (
        "deletable, for each of them and its later versions."
    ),
    f"{_SERVER}/utils/cleanup.py::delete_analysis_and_annotations": (
        "AnalysisLifecycleService.deletable. The task asks again before it starts."
    ),
    f"{_SERVER}/tasks/import_tasks_v2.py::_import_corpus": (
        "Uploads of the same import, which became copies in the corpus."
    ),
    f"{_SERVER}/utils/import_v2.py::import_metadata_schema": (
        "A schema without a column, so nothing hangs on it."
    ),
    f"{_SERVER}/utils/extraction_grounding.py::discard_unreferenced_grounding": (
        "What a run made for its cells, and only if nothing refers to it any more."
    ),
    f"{_SERVER}/utils/subtree_groups.py::build_subtree_groups_for_document": (
        "The parser replaces what it has made before."
    ),
    f"{_SERVER}/documents/signals.py::_gc_orphan_structural_set": (
        "Parser output that no document uses any more."
    ),
    f"{_SERVER}/document_imports/services.py::_delete_session_parts": (
        "The pieces of an upload, which are its own."
    ),
    f"{_SERVER}/document_imports/services.py::purge_stale_chunked_uploads": (
        "Uploads that nobody finished."
    ),
    f"{_SERVER}/utils/celery_tasks.py::discards_archive": "The file of one task.",
    # Nobody's rows: credentials of the installation, and what it starts with.
    f"{_SERVER}/users/tasks.py::sync_remote_user": "Tokens of the installation.",
    f"{_SERVER}/users/tasks.py::ensure_valid_auth0_token": (
        "Tokens of the installation."
    ),
    f"{_SERVER}/annotations/label_set_seeds.py::reverse_migration": "A migration.",
    f"{_SERVER}/corpuses/template_seeds.py::reverse_migration": "A migration.",
    f"{_ENRICHMENT}/_namespace_seed.py::unseed": "A migration.",
    f"{_SERVER}/lite/recovery.py::_discard_uploaded_archives": "After a crash.",
    f"{_SERVER}/lite/recovery.py::_discard_partial_parse": "After a crash.",
}

# Another ``delete()`` in any of these functions is a new one to read.
DELETES_TWICE = {
    f"{_SERVER}/users/tasks.py::sync_remote_user",
    f"{_SERVER}/users/tasks.py::ensure_valid_auth0_token",
    f"{_SERVER}/corpuses/services/corpus_service.py::delete_corpus",
    f"{_SERVER}/utils/cleanup.py::delete_analysis_and_annotations",
    f"{_SERVER}/annotations/label_set_seeds.py::reverse_migration",
    f"{_SERVER}/corpuses/template_seeds.py::reverse_migration",
}

# Why whoever gets the copy may read the original, where the function does not ask itself.
COPIES = {
    f"{_SERVER}/corpuses/models.py::add_document": (
        "CorpusDocumentService.add_document_to_corpus and the imports ask for READ."
    ),
    f"{_SERVER}/corpuses/services/corpus_service.py::create_fork": (
        "forkCorpus asks for READ. What is in the corpus comes by way of an export."
    ),
    f"{_SERVER}/annotations/models.py::duplicate": (
        "Parser output, for a document that gets a set of its own."
    ),
    f"{_SERVER}/llms/tools/core_tools/annotations.py"
    "::duplicate_annotations_with_label": (
        "pydantic_ai_tools.py::_check_target_permissions, for each of them."
    ),
    f"{_SERVER}/annotations/services/version_review.py::_create_successor": (
        "The review is for whoever may change the document, and the copy is of a row "
        "that it shows (``_human_visible``)."
    ),
    f"{_SERVER}/documents/versioning.py::_carry_document_relationships": (
        "The same link, to the new version of the document. Who reads it stays the same."
    ),
    # A new entry in the history of a path, in the same corpus.
    f"{_SERVER}/corpuses/models.py::remove_document": "The same path.",
    f"{_SERVER}/corpuses/services/lifecycle.py::restore_document": "The same path.",
    f"{_SERVER}/corpuses/services/lifecycle.py::bulk_soft_delete_documents": (
        "The same path."
    ),
    f"{_SERVER}/corpuses/services/paths.py::reconcile_paths_after_folder_change": (
        "The same path."
    ),
    f"{_SERVER}/documents/versioning.py::add_version": "The same path.",
    # Made of an answer that the service has given, and not of rows.
    f"{_GRAPHQL}/corpus_memory_api.py::_change": "CorpusMemoryService.list_history",
    # A wall limited to more, and the matter that it was around (``hand_down``).
    f"{_SERVER}/shared/services/authorization/wall_cover.py::_wall_to_name_more": (
        "A wall, for nobody to read."
    ),
}

# By these relations the database deletes one row with another: why whoever may delete the
# first may delete the second, or what asks. Left out are the creator of a row, which goes
# with an account, and what ``PARTS`` names. A legal hold counts for all of them
# (``deletion.py::reaching_a_hold``).
GOES_ALONG = {
    "analyzer.Analysis": {
        "annotations.Annotation.analysis": "The results are a part of the run.",
        "annotations.Relationship.analysis": "The results are a part of the run.",
        "documents.DocumentAnalysisRow.analysis": "The results are a part of the run.",
        "notifications.Notification.analysis": "It says that the run is over.",
    },
    "analyzer.Analyzer": {
        "analyzer.Analysis.analyzer": "Nobody deletes an analyzer in the app.",
    },
    "analyzer.GremlinEngine": {
        "analyzer.Analyzer.host_gremlin": "Nobody deletes an engine in the app.",
    },
    "annotations.Annotation": {
        "annotations.Annotation.parent": (
            "Both come from one import or one run, so the same document and corpus decide."
        ),
        "annotations.CorpusReference.source_annotation": (
            "It says what the annotation cites. Nobody has rights of their own to it."
        ),
    },
    "annotations.AnnotationLabel": {
        "annotations.Annotation.annotation_label": "labels.py::label_reaches_beyond",
        "annotations.Relationship.relationship_label": "labels.py::label_reaches_beyond",
        "documents.DocumentRelationship.annotation_label": (
            "labels.py::label_reaches_beyond"
        ),
    },
    "annotations.StructuralAnnotationSet": {
        "annotations.Annotation.structural_set": "Goes when no document uses it.",
        "annotations.Relationship.structural_set": "Goes when no document uses it.",
    },
    "badges.Badge": {
        "badges.UserBadge.badge": "An award is nothing without its badge.",
    },
    "conversations.ChatMessage": {
        "conversations.ChatMessage.parent_message": (
            "Deleting a message only marks it (``soft_delete_message``)."
        ),
        "conversations.MessageVote.message": "See ``parent_message``.",
        "conversations.ModerationAction.message": "See ``parent_message``.",
        "corpuses.CorpusActionExecution.message": "See ``parent_message``.",
        "notifications.Notification.message": "See ``parent_message``.",
    },
    "conversations.Conversation": {
        "conversations.ChatMessage.conversation": (
            "Deleting a thread only marks it (``soft_delete_thread``)."
        ),
        "conversations.ConversationVote.conversation": "See ``ChatMessage``.",
        "conversations.ModerationAction.conversation": "See ``ChatMessage``.",
        "corpuses.CorpusActionExecution.conversation": "See ``ChatMessage``.",
        "notifications.Notification.conversation": "See ``ChatMessage``.",
    },
    "corpuses.CorpusAction": {
        "agents.AgentActionResult.corpus_action": "The results are a part of it.",
        "corpuses.CorpusActionExecution.corpus_action": "The log is a part of it.",
    },
    "corpuses.CorpusFolder": {
        "corpuses.CorpusFolder.parent": "folder_rules.py::folder_that_has_to_stay",
    },
    "documents.DocumentPath": {
        "documents.DocumentPath.parent": "The history of one path.",
    },
    "extracts.Column": {
        "extracts.Datacell.column": "deletion.py::column_reaches_beyond",
    },
    "extracts.Extract": {
        "annotations.Annotation.created_by_extract": "What the cells quote.",
        "documents.DocumentAnalysisRow.extract": "The results are a part of the run.",
        "extracts.Datacell.extract": "The results are a part of the run.",
    },
    "extracts.Fieldset": {
        "extracts.Column.fieldset": (
            "Nobody deletes a schema in the app, and an extract protects its own."
        ),
    },
}
# Whoever deletes one of these deletes everything in it. That is what the right is for.
WHOLE = {"corpuses.corpus", "documents.document", "users.user"}
# Parts of a row that are nobody's by themselves: vectors, earlier versions, decisions.
PARTS = {
    "annotations.annotationversiondecision",
    "annotations.embedding",
    "annotations.noterevision",
    *(label for label in DECIDED_ELSEWHERE if label.startswith("worker_uploads.")),
}


def _model_names() -> frozenset[str]:
    return frozenset(model.__name__ for model in apps.get_models())


def _going_along(model) -> set[str]:
    """``app.Model.field`` for what the database deletes with a row of ``model``."""
    relation: Any
    found = set()
    for relation in get_candidate_relations_to_delete(model._meta):
        child = relation.related_model
        if (
            relation.on_delete is CASCADE
            and not child._meta.auto_created
            and not child.__name__.endswith("ObjectPermission")
            and child._meta.label_lower not in PARTS
        ):
            found.add(f"{child._meta.label}.{relation.field.name}")
    return found


def test_every_delete_says_what_asks_about_the_rest():
    assert_only(
        {
            where: ["delete"] * (2 if where in DELETES_TWICE else 1)
            for where in (*ALONE, *ASKED_ELSEWHERE)
        },
        iter_authorization_consumers(),
        deletes,
        "Ask BaseService.require_deletable about the rows that go along, or say here what "
        "does",
    )


@pytest.mark.parametrize("label", sorted(set(ALONE.values())))
def test_these_rows_go_alone(label):
    assert not _going_along(apps.get_model(label)), (
        f"Deleting a {label} deletes these as well now. Ask about them where "
        f"{[where for where, model in ALONE.items() if model == label]} deletes it"
    )


def test_every_copy_says_who_may_read_the_original():
    scan = partial(copies, models=_model_names())
    found = {
        f"{path.relative_to(ROOT).as_posix()}::{function}": line
        for path in iter_production_modules()
        if "management" not in path.parts and "benchmarks" not in path.parts
        for line, function, _row in scan(path.read_text(encoding="utf-8"))
    }
    new = [f"{where}:{found[where]}" for where in sorted(found.keys() - COPIES.keys())]
    assert not new, (
        "Copy only what BaseService.filter_visible leaves, or say here who asks: "
        f"{new}"
    )
    assert (
        not COPIES.keys() - found.keys()
    ), f"Take these out of COPIES: {sorted(COPIES.keys() - found.keys())}"


def test_every_relation_that_deletes_says_why():
    """A new one fails here until somebody has thought about the rows of other people."""
    found = {}
    for label in {*POLICIES, *DECIDED_ELSEWHERE} - WHOLE:
        model = apps.get_model(label)
        if model._meta.label_lower in PARTS or not (along := _going_along(model)):
            continue
        if label in POLICIES:
            found[model._meta.label] = along
    assert found == {label: set(along) for label, along in GOES_ALONG.items()}


def test_rows_below_others_are_known():
    trees = {
        model._meta.label
        for model in apps.get_models()
        if f"{model._meta.label}."
        in {name[: len(model._meta.label) + 1] for name in _going_along(model)}
    }
    followed = {label for label in trees if _tree_field(label)}
    assert followed == {"annotations.Annotation", "conversations.ChatMessage"}
    assert trees - followed == TREES_OF_A_SERVICE.keys()


@pytest.mark.parametrize(
    "source, expected",
    [
        ("def f(row):\n row.delete()", ["f"]),
        ("def f(rows):\n rows.filter(a=1).delete()", ["f"]),
        ("def f(row, user):\n ask.require_deletable(row, user)\n row.delete()", []),
        (
            "def f(rows):\n if cls.require_all_deletable(rows, u): return\n rows.delete()",
            [],
        ),
        ("def f(cache):\n cache.delete('key')", []),
        ("def f():\n def g():\n  row.delete()", ["f"]),
    ],
)
def test_the_guard_sees_deletes(source, expected):
    assert [function for _line, function, _what in deletes(source)] == expected


COPY = "Column.objects.create(name=c.name, query=c.query, limit=c.limit)"


@pytest.mark.parametrize(
    "source, expected",
    [
        (f"def f(s):\n for c in s.columns.all():\n  {COPY}", ["c"]),
        ("def f(c, o):\n Column(name=o.get('n', c.name), query=c.query, x=c.x)", ["c"]),
        ("def f(row):\n row.pk = None\n row.save()", ["row"]),
        (f"def f(s, u):\n for c in B.filter_visible(Column, u):\n  {COPY}", []),
        ("def f(c):\n Column(name=c.name, query=c.query)", []),
        ("def f(c):\n Payload(name=c.name, query=c.query, x=c.x)", []),
    ],
)
def test_the_guard_sees_copies(source, expected):
    found = copies(source, frozenset({"Column"}))
    assert [row for _line, _function, row in found] == expected
