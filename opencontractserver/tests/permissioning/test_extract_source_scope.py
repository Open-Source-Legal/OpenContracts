"""Test the permissions at each boundary of an extract result."""

from django.test import TestCase
from django.utils import timezone

from opencontractserver.analyzer.services import AnalysisService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentAnalysisRow
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService
from opencontractserver.shared.services.authorization import sources
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


class ExtractSourceScopeTests(TestCase):
    owner: User
    reader: User
    corpus: Corpus
    fields: Fieldset
    extract: Extract

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="extract_owner")
        cls.reader = User.objects.create_user(username="extract_reader")
        cls.corpus = Corpus.objects.create(title="Shared", creator=cls.owner)
        cls.fields = Fieldset.objects.create(name="Fields", creator=cls.owner)
        cls.extract = Extract.objects.create(
            name="Results", fieldset=cls.fields, creator=cls.owner, corpus=cls.corpus
        )

    def test_membership_requires_open_extract_and_both_grants(self):
        edit = ExtractService.editable_for_documents
        grant(self.reader, self.extract, [P.READ, P.UPDATE])
        with self.assertRaises(PermissionError):
            edit(self.reader, self.extract.pk)
        grant(self.reader, self.corpus, [P.READ])
        self.assertEqual(edit(self.reader, self.extract.pk), self.extract)
        for permissions in ([P.READ], [P.UPDATE]):
            grant(self.reader, self.extract, permissions)
            with self.assertRaises(PermissionError):
                edit(self.reader, self.extract.pk)
        self.extract.finished = timezone.now()
        self.extract.save(update_fields=["finished"])
        with self.assertRaises(ValueError):
            edit(self.owner, self.extract.pk)

    def test_cell_and_analysis_row_require_document_and_source(self):
        doc = Document.objects.create(creator=self.owner, title="Private")
        row = DocumentAnalysisRow.objects.create(
            document=doc, extract=self.extract, creator=self.owner
        )
        cell = Datacell.objects.create(
            creator=self.owner,
            document=doc,
            extract=self.extract,
            column=Column.objects.create(
                creator=self.owner,
                fieldset=self.fields,
                query="field",
                output_type="str",
            ),
            data_definition="str",
        )
        grant(self.reader, self.corpus, [P.READ])
        grant(self.reader, cell, [P.READ])

        def assert_visible(expected):
            rows = sources.analysis_rows(DocumentAnalysisRow.objects.all(), self.reader)
            cells = sources.datacell_details(Datacell.objects.all(), self.reader)
            self.assertEqual(rows.filter(pk=row.pk).exists(), expected)
            self.assertEqual(cells.filter(pk=cell.pk).exists(), expected)

        assert_visible(False)
        grant(self.reader, self.extract, [P.READ])
        assert_visible(False)
        grant(self.reader, doc, [P.READ])
        assert_visible(True)
        grant(self.reader, self.corpus, [])
        assert_visible(False)

    def test_malformed_source_ids_deny_access(self):
        for service in (
            ExtractService.check_extract_permission,
            AnalysisService.check_analysis_permission,
        ):
            result = service(self.owner, "invalid")  # type: ignore[arg-type]
            self.assertEqual(result, (False, None))
