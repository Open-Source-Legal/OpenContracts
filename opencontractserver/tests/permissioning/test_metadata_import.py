"""Importing into a corpus leaves the metadata schema and the values it has."""

from typing import Any, ClassVar

from django.core.files.base import ContentFile
from django.test import TestCase

from opencontractserver.annotations.models import AuthorityNamespace
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, PendingCorpusImport
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
from opencontractserver.tests._corpus_fixture import _MINIMAL_PDF_BYTES
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class MetadataImportTests(TestCase):
    owner: ClassVar[Any]
    editor: ClassVar[Any]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner")
        cls.editor = User.objects.create_user(username="editor")

    def setUp(self):
        self.target = Corpus.objects.create(title="Target", creator=self.owner)
        self.grant(P.READ, P.CREATE, P.UPDATE)
        self.source = Corpus.objects.create(title="Source", creator=self.editor)
        self.add_schema(self.source, "Imported", self.editor)

    def grant(self, *permissions):
        set_permissions_for_obj_to_user(self.editor, self.target, list(permissions))

    def add_schema(self, corpus, name, creator) -> Fieldset:
        schema = Fieldset.objects.create(
            name=name, description="", corpus=corpus, creator=creator
        )
        self.add_column(schema, f"{name} column")
        return schema

    def add_column(self, schema, name, data_type="STRING", **rules) -> Column:
        return Column.objects.create(
            name=name,
            fieldset=schema,
            data_type=data_type,
            output_type="string",
            validation_config=rules,
            is_manual_entry=True,
            creator=schema.creator,
        )

    def add_value(self, schema) -> Datacell:
        document = self.target.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )[0]
        return Datacell.objects.create(
            column=schema.columns.get(),
            document=document,
            data={"value": "Acme"},
            data_definition="string",
            creator=self.owner,
        )

    def run_import(self) -> str:
        """Export the source corpus, import it into the target, return its schema."""
        with build_corpus_v2_zip(self.source.pk, self.editor) as archive:
            imported = import_corpus_v2_from_bytes(
                archive, self.editor.pk, self.target.pk
            )
        self.assertEqual(imported, self.target.pk)
        return Corpus.objects.get(pk=self.target.pk).metadata_schema.name

    def test_an_editor_cannot_replace_the_schema(self):
        value = self.add_value(self.add_schema(self.target, "Existing", self.owner))
        self.assertEqual(self.run_import(), "Existing")
        self.assertTrue(Datacell.objects.filter(pk=value.pk).exists())
        self.assertTrue(Column.objects.filter(pk=value.column_id).exists())

    def test_with_delete_the_schema_stays_too(self):
        value = self.add_value(self.add_schema(self.target, "Existing", self.owner))
        self.grant(P.READ, P.CREATE, P.UPDATE, P.DELETE)
        self.assertEqual(self.run_import(), "Existing")
        self.assertTrue(Datacell.objects.filter(pk=value.pk).exists())

    def test_values_go_to_the_columns_that_the_corpus_has(self):
        source = self.source.metadata_schema
        lease = self.source.add_document(
            document=Document.objects.create(
                title="Lease",
                creator=self.editor,
                txt_extract_file=ContentFile(b"lease", "lease.txt"),
                pdf_file=ContentFile(_MINIMAL_PDF_BYTES, "lease.pdf"),
                pawls_parse_file=ContentFile(b"[]", "lease.json"),
            ),
            user=self.editor,
        )[0]
        for name, value in (
            ("Tenant", "Acme"),
            ("Region", "Elsewhere"),
            ("Rent", "100"),
            ("Notes", "Unknown to the target"),
        ):
            Datacell.objects.create(
                column=self.add_column(source, name),
                document=lease,
                data={"value": value},
                data_definition="string",
                creator=self.editor,
            )
        existing = self.add_schema(self.target, "Existing", self.owner)
        self.add_column(existing, "Tenant")
        self.add_column(existing, "Region", max_length=2)
        self.add_column(existing, "Rent", "INTEGER")
        columns = set(existing.columns.all())

        self.assertEqual(self.run_import(), "Existing")

        self.assertEqual(set(existing.columns.all()), columns)
        values = Datacell.objects.filter(column__in=columns)
        self.assertEqual(
            [(cell.column.name, cell.data, cell.document.title) for cell in values],
            [("Tenant", {"value": "Acme"}, "Lease")],
        )

    def add_lease_of_a_pack(self, **custom_meta) -> tuple[Any, Document]:
        """Its administrator and, in the source corpus, a document for the target."""
        admin = User.objects.create_superuser(username="librarian")
        set_permissions_for_obj_to_user(
            admin, self.target, [P.READ, P.CREATE, P.UPDATE]
        )
        AuthorityNamespace.objects.create(
            prefix="lease",
            display_name="Leases",
            authority_corpus=self.target,
            is_global=False,
        )
        lease = self.source.add_document(
            document=Document.objects.create(
                title="Lease",
                creator=self.editor,
                custom_meta={"canonical_key": "lease:1", **custom_meta},
                txt_extract_file=ContentFile(b"lease", "lease.txt"),
                pdf_file=ContentFile(_MINIMAL_PDF_BYTES, "lease.pdf"),
                pawls_parse_file=ContentFile(b"[]", "lease.json"),
            ),
            user=self.editor,
        )[0]
        return admin, lease

    def test_what_a_pack_refuses_leaves_no_schema_and_no_work_behind(self):
        admin, _ = self.add_lease_of_a_pack(relationships="not a list")
        with build_corpus_v2_zip(self.source.pk, self.editor) as archive:
            imported = import_corpus_v2_from_bytes(
                archive, admin.pk, self.target.pk, reingest_and_remap=True
            )
        self.assertIsNone(imported)
        self.assertFalse(Fieldset.objects.filter(corpus=self.target).exists())
        self.assertEqual(
            PendingCorpusImport.objects.get().status,
            PendingCorpusImport.Status.ENUMERATING,
        )

    def test_a_pack_corpus_without_a_schema_takes_the_one_of_the_archive(self):
        """The import adds typed columns to such a corpus, but not before it looked.

        Those take over what the archive has no value for.
        """
        admin, lease = self.add_lease_of_a_pack(
            status="in force", publisher="Registry", version_label="first"
        )
        for name, value in (
            ("Tenant", "Acme"),
            ("status", "repealed"),
            ("publisher", None),
        ):
            Datacell.objects.create(
                column=self.add_column(self.source.metadata_schema, name),
                document=lease,
                data={"value": value},
                data_definition="string",
                creator=self.editor,
            )
        # The archive has this column, but it does not take a text.
        self.add_column(self.source.metadata_schema, "version_label", "INTEGER")
        with build_corpus_v2_zip(self.source.pk, self.editor) as archive:
            self.assertEqual(
                import_corpus_v2_from_bytes(archive, admin.pk, self.target.pk),
                self.target.pk,
            )
        cells = Datacell.objects.filter(column__fieldset__corpus=self.target)
        self.assertEqual(
            {cell.column.name: (cell.data or {}).get("value") for cell in cells},
            {
                "Tenant": "Acme",
                "canonical_key": "lease:1",
                "publisher": "Registry",
                "status": "repealed",
            },
        )

    def test_an_editor_can_add_the_first_schema(self):
        self.assertEqual(self.run_import(), "Imported")

    def test_an_editor_can_replace_a_schema_without_columns(self):
        Fieldset.objects.create(
            name="Empty", description="", corpus=self.target, creator=self.owner
        )
        self.assertEqual(self.run_import(), "Imported")
