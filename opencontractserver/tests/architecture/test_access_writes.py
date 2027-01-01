"""Writes that leave out a question about access are listed here, with the answer.

``opencontractserver/shared/access_write_audit.py`` says what is found, and what is not.
"""

import pytest

from opencontractserver.shared.access_write_audit import (
    cells_of_any_kind,
    public_flag_writes,
    update_waivers,
)
from opencontractserver.shared.architecture_audit import iter_production_modules
from opencontractserver.tests.architecture.listed import assert_only

_AGENTS = "opencontractserver/agents/services/agent_configuration_service.py"
_CORPUSES = "opencontractserver/corpuses/services"
_COMMANDS = "opencontractserver/corpuses/management/commands"
_ENRICHMENT = "opencontractserver/enrichment"
_GRAPHQL = "config/graphql"
_VISIBILITY = f"{_CORPUSES}/visibility.py"

# Who may replace a document although ``can_replace_document`` would say no.
REPLACES_WITHOUT_ASKING = {
    # Hands the answer of its caller on. The callers are the entries below.
    "opencontractserver/documents/versioning.py::import_document": ["whoever_wrote_it"],
    # The description of a corpus belongs to the corpus, whoever wrote the last version.
    # UPDATE on the corpus is checked before.
    f"{_CORPUSES}/corpus_service.py::update_description": ["require_update"],
}

SETS_THE_FLAG = {
    # This is ``set_public``.
    "opencontractserver/shared/access_events.py::set_public": ["update"],
    # Publishing and closing a corpus. ``Corpus.save`` records it, and the rest goes along.
    f"{_CORPUSES}/corpus_service.py::set_visibility": ["assignment"],
    f"{_VISIBILITY}::publish": ["assignment"],
    f"{_VISIBILITY}::publish_documents": ["assignment"],
    f"{_VISIBILITY}::_opened": ["update"] * 2,
    f"{_VISIBILITY}::retract": ["update"],
    f"{_VISIBILITY}::retract_documents": ["update"],
    f"{_CORPUSES}/lifecycle.py::restore_document": ["update"],
    "opencontractserver/corpuses/models.py::_propagate_public_status_to_documents": [
        "update"
    ],
    f"{_COMMANDS}/ingest_corpus.py::handle": ["assignment"],
    # A document opens with its corpus, or because the caller may publish and asked for
    # it. That is recorded.
    "opencontractserver/corpuses/models.py::add_document": ["create"],
    "opencontractserver/documents/document_service.py::create_document": ["create"] * 2,
    "opencontractserver/documents/versioning.py::add_version": ["create"],
    "opencontractserver/documents/versioning.py::import_document": ["create"],
    # They check who publishes, and record it.
    f"{_AGENTS}::create_agent": ["create"],
    f"{_AGENTS}::update_agent": ["assignment"],
    f"{_CORPUSES}/corpus_groups.py::create_group": ["create"],
    f"{_CORPUSES}/corpus_groups.py::update_group": ["assignment"],
    "opencontractserver/utils/sharing.py::make_analysis_public": [
        *["assignment"] * 3,
        *["bulk_update"] * 2,
    ],
    # Starts out private, or is closed.
    "config/graphql/corpus_mutations.py::_mutate_CreateCorpusAction": ["create"],
    "opencontractserver/corpuses/models.py::get_or_create_personal_corpus": [
        "get_or_create"
    ],
    f"{_CORPUSES}/corpus_service.py::create_fork": ["assignment"],
    "opencontractserver/tasks/fork_tasks.py::fork_corpus": ["update"],
    # Nobody reads these without their corpus or document, whatever the flag says.
    "config/graphql/badge_mutations.py::_mutate_CreateBadgeMutation": ["create"],
    f"{_CORPUSES}/folders.py::create_folder": ["create"],
    "opencontractserver/annotations/models.py::duplicate": ["create", "Annotation"],
    # An importer who may publish the corpus brings public conversations along.
    "opencontractserver/utils/import_v2.py::import_conversations": ["create"],
    # Part of the installation, for everyone who uses it.
    f"{_CORPUSES}/corpus_category_service.py::create_category": ["create"],
    "opencontractserver/annotations/label_set_seeds.py::create_default_labelset": [
        "get_or_create"
    ]
    * 2,
    "opencontractserver/corpuses/template_seeds.py::create_default_action_templates": [
        "create"
    ],
    f"{_ENRICHMENT}/services/crawl_authorities_service.py::get_or_create_analyzer": [
        "get_or_create"
    ],
    f"{_ENRICHMENT}/services/enrichment_service.py::get_or_create_analyzer": [
        "get_or_create"
    ],
    # An operator's command, told to publish what it installs.
    f"{_COMMANDS}/install_domain_pack.py::_wire": ["get_or_create"] * 2,
    f"{_COMMANDS}/install_domain_pack.py::_wire_consumer_agent": ["get_or_create"],
    # A plan. It makes no row.
    f"{_ENRICHMENT}/services/authority_pack_service.py::_corpus_plans": [
        "AuthorityPackCorpusPlan"
    ],
}

_CELL_TASK = "opencontractserver/tasks/data_extract_tasks.py"
CELLS_OF_ANY_KIND = {
    # The connections of GraphQL show both kinds. ``DatacellType`` leaves out the cells
    # that the viewer may not read.
    f"{_GRAPHQL}/annotation_types.py::referencing_cells": ["referencing_cells"],
    f"{_GRAPHQL}/document_types.py::extracted_datacells": ["extracted_datacells"],
    f"{_GRAPHQL}/extract_types.py::extracted_datacells": ["extracted_datacells"] * 2,
    f"{_GRAPHQL}/extract_queries.py::q_datacells": ["Datacell"],
    f"{_GRAPHQL}/user_types.py::approved_cells": ["approved_cells"],
    f"{_GRAPHQL}/user_types.py::rejected_cells": ["rejected_cells"],
    # The cell that the task was queued for, and no other.
    f"{_CELL_TASK}::_start_cell": ["Datacell"],
    f"{_CELL_TASK}::_save_record": ["Datacell"],
    f"{_CELL_TASK}::_fail_cell": ["Datacell"],
    # The cells that the benchmark has just made.
    "opencontractserver/benchmarks/runner.py::_evaluate": ["Datacell"],
    # A column takes all of its values along, so it asks about both kinds.
    "opencontractserver/shared/services/authorization/deletion.py"
    "::column_reaches_beyond": ["Datacell"] * 2,
}


def test_replacing_a_document_unasked_is_a_decision():
    assert_only(
        REPLACES_WITHOUT_ASKING,
        iter_production_modules(),
        update_waivers,
        "Leave the check in, or list the call with the check that stands in for it",
    )


def test_opening_a_row_by_hand_is_a_decision():
    assert_only(
        SETS_THE_FLAG,
        iter_production_modules(),
        public_flag_writes,
        "Use access_events.set_public, which records it, or list the write with who may "
        "do it",
    )


def test_cells_are_asked_for_with_or_without_an_extract():
    assert_only(
        CELLS_OF_ANY_KIND,
        iter_production_modules(),
        cells_of_any_kind,
        "Filter on extract, or on extract__isnull=True for metadata",
    )


CELLS = ["Datacell"]


def found(scan, source):
    return [what for *_, what in scan(source)]


@pytest.mark.parametrize(
    "source, expected",
    [
        ("import_document(corpus, require_update=False)", ["require_update"]),
        ("import_document(corpus, require_update=mine)", ["require_update"]),
        ("import_document(**{'require_update': False})", ["require_update"]),
        ("options = {'require_update': False}", ["require_update"]),
        ("can_replace_document(u, p, whoever_wrote_it=True)", ["whoever_wrote_it"]),
        ("import_document(corpus, require_update=True)", []),
        ("can_replace_document(u, p, whoever_wrote_it=False)", []),
        ("import_document(corpus)", []),
    ],
)
def test_the_guard_sees_waivers(source, expected):
    assert found(update_waivers, source) == expected


@pytest.mark.parametrize(
    "source, expected",
    [
        ("corpus.is_public = True", ["assignment"]),
        ("corpus.title, corpus.is_public = title, True", ["assignment"]),
        ("setattr(corpus, 'is_public', True)", ["setattr"]),
        ("rows.update(is_public=True)", ["update"]),
        ("await rows.aupdate(is_public=True)", ["aupdate"]),
        ("Corpus.objects.create(is_public=flag)", ["create"]),
        ("Corpus(is_public=flag)", ["Corpus"]),
        ("rows.get_or_create(pk=1, defaults={'is_public': True})", ["get_or_create"]),
        ("Corpus.objects.create(**{'is_public': True})", ["create"]),
        ("rows.update(**dict(is_public=True))", ["update"]),
        ("Corpus.objects.bulk_update(rows, ['is_public'])", ["bulk_update"]),
        ("Corpus.objects.bulk_update(rows, fields=['is_public'])", ["bulk_update"]),
        ("if corpus.is_public: pass", []),
        ("getattr(corpus, 'is_public')", []),
        ("Corpus.objects.filter(is_public=True)", []),
        ("Q(is_public=True)", []),
        ("Count('pk', filter=Q(is_public=True))", []),
        ("CorpusType(is_public=corpus.is_public)", []),
        ("{'is_public': corpus.is_public}", []),
        ("rows.update(title=title)", []),
        ("create_folder(is_public=True)", []),  # That function is scanned as well.
        ("set_public(rows, True)", []),
    ],
)
def test_the_guard_sees_flag_writes(source, expected):
    assert found(public_flag_writes, source) == expected


@pytest.mark.parametrize(
    "source, expected",
    [
        ("Datacell.objects.filter(document=document)", ["Datacell"]),
        ("Datacell.objects.filter(document=document).first()", ["Datacell"]),
        ("models.Datacell.all_objects.get(pk=pk)", ["Datacell"]),
        ("Datacell.objects.create(column=column, document=document)", ["Datacell"]),
        ("list(Datacell.objects.all())", ["Datacell"]),
        ("document.extracted_datacells.all()", ["extracted_datacells"]),
        ("annotation.referencing_cells.count()", ["referencing_cells"]),
        ("show(document.extracted_datacells)", ["extracted_datacells"]),
        ("getattr(self, 'extracted_datacells', None)", ["extracted_datacells"]),
        ("getattr(self, 'approved_cells').all().first()", ["approved_cells"]),
        # What the second query asks says nothing about the first.
        ("Datacell.objects.all().union(Datacell.objects.filter(extract=1))", CELLS),
        ("Datacell.objects.filter(extract=1).union(Datacell.objects.all())", CELLS),
        ("Datacell.objects.filter(document=document, extract=extract)", []),
        ("Datacell.objects.filter(column=column).filter(extract_id=pk)", []),
        ("Datacell.objects.filter(extract__isnull=True, **lookups)", []),
        ("Datacell.objects.filter(Q(extract__corpus=corpus))", []),
        ("document.extracted_datacells.filter(extract__isnull=True)", []),
        ("getattr(self, 'approved_cells').filter(extract=extract).count()", []),
        ("document.extracted_datacells.none()", []),
        ("Datacell.objects.none()", []),
        ("getattr(self, 'conversations', None)", []),
        ("Column.objects.filter(fieldset=fieldset)", []),
    ],
)
def test_the_guard_sees_cells_of_any_kind(source, expected):
    assert found(cells_of_any_kind, source) == expected
