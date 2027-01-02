"""What a service refuses and does by itself, without the GraphQL mutation in front of it."""

from typing import Any
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.serializers import ValidationError

from config.graphql.serializers import CorpusSerializer
from opencontractserver.annotations.models import AuthorityFrontier, LabelSet
from opencontractserver.corpuses.models import Corpus, CorpusCategory
from opencontractserver.corpuses.services import CorpusCategoryService
from opencontractserver.documents.models import Document, IngestionSource
from opencontractserver.documents.services import IngestionSourceService
from opencontractserver.enrichment.services.authority_permissions import DENIED
from opencontractserver.enrichment.services.enrichment_runs import EnrichmentRunService
from opencontractserver.extracts.models import Column, Fieldset
from opencontractserver.extracts.services import ExtractService
from opencontractserver.shared.access_events import set_public
from opencontractserver.shared.services.records import RecordService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.users.models import UserExport
from opencontractserver.users.services.exports import UserExportService
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

User = get_user_model()
DISCOVER = "opencontractserver.tasks.corpus_tasks.discover_selected_authorities.delay"


class ServicesAskTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("asks-owner")
        self.other = User.objects.create_user("asks-other")
        self.admin = User.objects.create_superuser("asks-admin", password="x")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)

    def change_corpus(self, **data: Any) -> Any:
        return RecordService.update(
            self.owner, Corpus, self.corpus.pk, CorpusSerializer, data
        )

    def test_a_label_set_to_attach_has_to_be_readable(self):
        private = LabelSet.objects.create(title="Private", creator=self.other)
        with self.assertRaises(ValidationError):
            self.change_corpus(label_set=private.pk)
        with self.assertRaises(ValidationError):
            RecordService.create(
                self.owner, CorpusSerializer, {"title": "New", "label_set": private.pk}
            )
        self.corpus.refresh_from_db()
        self.assertIsNone(self.corpus.label_set)
        self.assertFalse(Corpus.objects.filter(title="New").exists())

    def test_a_changed_row_comes_back_as_it_is_now(self):
        own = LabelSet.objects.create(title="Own", creator=self.owner)
        changed = self.change_corpus(title="Leases", label_set=own.pk)
        self.assertEqual((changed.title, changed.label_set), ("Leases", own))

    def test_a_public_corpus_gets_no_private_label_set(self):
        """That takes more than READ, and the serializer has to know who asks."""
        private = LabelSet.objects.create(title="Shared", creator=self.other)
        grant(self.owner, private, [PermissionTypes.READ])
        set_public(Corpus.objects.filter(pk=self.corpus.pk), True)
        with self.assertRaises(ValidationError):
            self.change_corpus(label_set=private.pk)
        own = LabelSet.objects.create(title="Own", creator=self.owner)
        self.assertEqual(self.change_corpus(label_set=own.pk).label_set, own)

    def test_a_corpus_with_documents_keeps_its_embedder(self):
        embedder = settings.DEFAULT_EMBEDDER
        self.assertEqual(
            self.change_corpus(preferred_embedder=embedder).preferred_embedder, embedder
        )
        self.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )
        self.change_corpus(preferred_embedder=embedder)
        with self.assertRaises(ValidationError):
            self.change_corpus(preferred_embedder=None)

    def test_only_administrators_change_a_category(self):
        category = CorpusCategory.objects.create(name="Tax", creator=self.admin)
        for person, name in ((self.owner, "Tax"), (self.admin, "Trade")):
            result = CorpusCategoryService.update_category(
                person, CorpusCategory.objects.get(pk=category.pk), name="Trade"
            )
            self.assertEqual(result.ok, person is self.admin)
            category.refresh_from_db()
            self.assertEqual(category.name, name)

    @override_settings(USAGE_CAPPED_USER_CAN_EXPORT_CORPUS=False)
    def test_an_account_with_a_cap_exports_nothing(self):
        User.objects.filter(pk=self.owner.pk).update(is_usage_capped=True)
        self.owner.refresh_from_db()
        with self.assertRaises(PermissionError):
            UserExportService.start(
                self.owner,
                self.corpus.pk,
                export_format="OPEN_CONTRACTS",
                post_processors=[],
                input_kwargs={},
                analysis_pks=[],
            )
        self.assertFalse(UserExport.objects.exists())

    def test_a_name_that_is_taken_undoes_nothing_else(self):
        for _ in range(2):
            result = IngestionSourceService.create(
                self.owner, name="Mail", source_type="MANUAL"
            )
        self.assertFalse(result.ok)
        second = IngestionSourceService.create(
            self.owner, name="Site", source_type="MANUAL"
        ).value
        assert second is not None
        self.assertFalse(
            IngestionSourceService.update(self.owner, second.pk, name="Mail").ok
        )
        names = IngestionSource.objects.values_list("name", flat=True)
        self.assertCountEqual(names, ["Mail", "Site"])

    def test_a_schema_is_changed_by_whoever_may_change_it(self):
        schema = Fieldset.objects.create(name="Terms", creator=self.owner)
        column = Column.objects.create(
            fieldset=schema,
            name="Rent",
            query="Rent?",
            output_type="str",
            creator=self.owner,
        )
        refused = ExtractService.update_fieldset(self.other, schema.pk, name="Mine")
        self.assertEqual(refused.error, ExtractService.FIELDSET_NOT_FOUND)
        with self.assertRaises(Column.DoesNotExist):
            ExtractService.update_column(self.other, column.pk, name="Mine")

        renamed = ExtractService.update_fieldset(self.owner, schema.pk, name="Lease")
        self.assertEqual(renamed.value, schema)
        found = ExtractService.update_column(self.owner, column.pk, query="How much?")
        self.assertEqual((found.name, found.query), ("Rent", "How much?"))
        schema.refresh_from_db()
        self.assertEqual(schema.name, "Lease")

    def test_enrichment_takes_what_an_analysis_takes(self):
        refused = EnrichmentRunService.start(self.other, self.corpus.pk, crawl=True)
        self.assertEqual(refused.error, DENIED)
        nothing = EnrichmentRunService.start(self.owner, self.corpus.pk, enrich=False)
        self.assertEqual(nothing.error, EnrichmentRunService.NOTHING_CHOSEN)
        too_deep = EnrichmentRunService.start(
            self.owner,
            self.corpus.pk,
            enrich=False,
            crawl=True,
            crawl_bounds={"max_depth": 10_000},
        )
        self.assertIn("max_depth must be between", too_deep.error)

    def test_authority_administrators_start_a_discovery(self):
        row = AuthorityFrontier.objects.create(canonical_key="usc:1")
        with patch(DISCOVER) as queued:
            self.assertEqual(
                EnrichmentRunService.discover(self.owner, [row.pk]).error, DENIED
            )
            queued.assert_not_called()
            result = EnrichmentRunService.discover(self.admin, [row.pk, row.pk])
        self.assertEqual(result.value, 1)
        queued.assert_called_once_with(frontier_ids=[row.pk], creator_id=self.admin.pk)
