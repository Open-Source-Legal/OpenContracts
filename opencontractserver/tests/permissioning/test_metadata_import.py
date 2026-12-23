"""Importing into a corpus must not delete metadata the importer may not delete."""

from typing import Any, ClassVar

from django.test import TestCase

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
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
        Column.objects.create(
            name=f"{name} column",
            fieldset=schema,
            data_type="STRING",
            output_type="string",
            is_manual_entry=True,
            creator=creator,
        )
        return schema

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

    def test_with_delete_the_schema_is_replaced(self):
        value = self.add_value(self.add_schema(self.target, "Existing", self.owner))
        self.grant(P.READ, P.CREATE, P.UPDATE, P.DELETE)
        self.assertEqual(self.run_import(), "Imported")
        self.assertFalse(Datacell.objects.filter(pk=value.pk).exists())

    def test_an_editor_can_add_the_first_schema(self):
        self.assertEqual(self.run_import(), "Imported")

    def test_an_editor_can_replace_a_schema_without_columns(self):
        Fieldset.objects.create(
            name="Empty", description="", corpus=self.target, creator=self.owner
        )
        self.assertEqual(self.run_import(), "Imported")
