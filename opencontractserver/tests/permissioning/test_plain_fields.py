"""What a type of the API shows of its row without a resolver.

A field that leads to another row asks whether the viewer can read that
(``config/graphql/core/relay.py::resolve_visible_fk``). It does without where whoever reads
the row reads the other one as well, which these tests check, or where the row shows the
other one by rule. For JSON, a list says what is in it.

This is about the types that stand for a model, and not about those that a resolver puts
together. A new field without a resolver fails here until it is in one of the lists.
"""

from collections.abc import Iterator

from django.db import transaction
from django.test import override_settings
from graphql import GraphQLObjectType, get_named_type
from walls import barriers

from config.graphql.core.relay import _TYPE_REGISTRY
from config.graphql.schema import schema
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.services.authorization.corpuses import covered_documents
from opencontractserver.shared.services.authorization.policies import can
from opencontractserver.tests.permissioning.test_policies import PolicyCase
from opencontractserver.tests.permissioning.test_row_walls import permission, stored
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

# Whoever reads the row reads these as well.
READ_WITH_THE_ROW = {
    "CorpusActionExecutionType": {"corpus"},
    "CorpusActionType": {"corpus"},
    "CorpusFolderType": {"corpus"},
    "CorpusReferenceType": {"corpus", "sourceAnnotation"},
    "DatacellType": {"document"},
    "DocumentAnalysisRowType": {"document"},
    "DocumentPathType": {"corpus", "document"},
    "DocumentRelationshipType": {"sourceDocument", "targetDocument"},
    "DocumentSummaryRevisionType": {"corpus", "document"},
    "NoteRevisionType": {"note"},
    "ResearchReportType": {"corpus"},
}
# A row shows its label to whoever reads it, and an award shows its badge
# (docs/permissioning/consolidated_permissioning_guide.md).
SHOWN_BY_RULE = {
    "AnnotationType": {"annotationLabel"},
    "DocumentRelationshipType": {"annotationLabel"},
    "RelationshipType": {"relationshipLabel"},
    "UserBadgeType": {"badge"},
}
# What it says is part of the row, like its text, or about what the row takes READ on. A
# message has its sources in there. Whoever shares a conversation shares those too.
JSON = {
    "AgentConfigurationType": {"badgeConfig"},
    "AnalyzerType": {"inputSchema"},
    "AnnotationType": {"data", "json"},
    "AuthorityFrontierNode": {"candidateSources"},
    "BadgeType": {"criteriaConfig"},
    "ColumnType": {"defaultValue", "validationConfig"},
    "CorpusFolderType": {"tags"},
    "CorpusReferenceType": {"normalizedData"},
    "CorpusType": {"postProcessors"},
    "DatacellType": {"correctedData", "data"},
    "DocumentPathType": {"ingestionMetadata"},
    "DocumentType": {"customMeta"},
    "ExtractType": {"modelConfig"},
    "IngestionSourceType": {"config"},
    "MessageType": {"data"},
    "ResearchReportType": {
        "citations",
        "findings",
        "memory",
        "modelUsage",
        "toolCallLog",
        "warnings",
    },
    "UserExportType": {"inputKwargs", "postProcessors"},
    "UserFeedbackType": {"metadata"},
}
_JSON_TYPES = {"GenericScalar", "JSONString"}


def models():
    return {
        name: entry.model
        for name, entry in _TYPE_REGISTRY.items()
        if entry.model is not None
    }


def plain_fields() -> Iterator[tuple[str, str, str, str]]:
    """Fields without a resolver on types that stand for a row: the type, the field, the
    attribute that it reads, and the type that it returns."""
    for name in models():
        kind = schema._schema.type_map[name]
        assert isinstance(kind, GraphQLObjectType)
        for field in kind.extensions["strawberry-definition"].fields:
            shown = schema.config.name_converter.get_graphql_name(field)
            if field.base_resolver is None and shown in kind.fields:
                returned = get_named_type(kind.fields[shown].type).name
                yield name, shown, field.python_name, returned


class PlainFieldTests(PolicyCase):
    def test_each_of_them_is_listed(self):
        rows: dict[str, set[str]] = {}
        stored_json: dict[str, set[str]] = {}
        # Not people: ``UserType`` decides field by field what it shows of a person.
        targets = models().keys() - {"UserType"}
        for name, shown, _, returned in plain_fields():
            if returned in targets:
                rows.setdefault(name, set()).add(shown)
            elif returned in _JSON_TYPES:
                stored_json.setdefault(name, set()).add(shown)
        listed = {
            name: READ_WITH_THE_ROW.get(name, set()) | SHOWN_BY_RULE.get(name, set())
            for name in READ_WITH_THE_ROW.keys() | SHOWN_BY_RULE.keys()
        }
        self.assertEqual(rows, listed, "give it a resolver (resolve_visible_fk)")
        self.assertEqual(stored_json, JSON, "say what is in it, or filter it")

    def reads(self, user, target) -> bool:
        """READ on it, or for a document on a corpus that has it."""
        if isinstance(target, Document):
            if covered_documents(user).filter(pk=target.pk).exists():
                return True
        return can(user, stored(target), P.READ)

    def test_whoever_reads_the_row_reads_what_it_points_to(self):
        """Also people who did not make either of them."""
        for shared in (
            *self.documents,
            self.rows["extracts.extract"],
            self.former_rows["extracts.extract"],
        ):
            set_permissions_for_obj_to_user(self.colleague, shared, [P.READ])
        others: dict[str, set[str]] = {}
        for name, shown, attribute, row in self.pointing_rows():
            target = getattr(row, attribute)
            for public in (False, True):
                with transaction.atomic():
                    corpuses = Corpus.objects.filter(pk=self.corpus.pk)
                    corpuses.update(is_public=public)
                    for person, user in self.users().items():
                        if not can(user, stored(row), P.READ):
                            continue
                        if user != getattr(target, "creator", None):
                            others.setdefault(name, set()).add(shown)
                        with self.subTest(
                            f"{name}.{shown}", user=person, public=public
                        ):
                            self.assertTrue(self.reads(user, target))
                    transaction.set_rollback(True)
        self.assertEqual(others, READ_WITH_THE_ROW, "tried as its creator only")

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_what_it_points_to_closes_the_row(self):
        for name, shown, attribute, row in self.pointing_rows():
            target = getattr(row, attribute)
            with transaction.atomic():
                barriers.hold("Closed", [target], [permission(target, P.READ)])
                for person, user in self.users().items():
                    with self.subTest(f"{name}.{shown}", user=person):
                        self.assertFalse(can(user, stored(row), P.READ))
                transaction.set_rollback(True)

    def pointing_rows(self):
        for name, shown, attribute, _ in plain_fields():
            if shown in READ_WITH_THE_ROW.get(name, ()):
                label = models()[name]._meta.label_lower
                for rows in (self.rows, self.former_rows):
                    yield name, shown, attribute, stored(rows[label])
