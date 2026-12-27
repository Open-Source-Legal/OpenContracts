"""An archive adds its contents to a corpus that was there before, not its settings."""

import io
import json
import zipfile
from typing import Any, ClassVar

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusDocumentService, CorpusService
from opencontractserver.corpuses.services.description_cache import (
    refresh_description_cache_for_corpus,
)
from opencontractserver.documents.models import Document
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
from opencontractserver.tests._corpus_fixture import _MINIMAL_PDF_BYTES
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

SETTINGS = (
    "title",
    "description",
    "description_preview",
    "readme_caml_document_id",
    "label_set_id",
    "allow_comments",
    "post_processors",
    "preferred_embedder",
    "corpus_agent_instructions",
    "document_agent_instructions",
)


class ImportIntoAnExistingCorpusTests(TestCase):
    owner: ClassVar[Any]
    editor: ClassVar[Any]
    archive: ClassVar[bytes]

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner", is_usage_capped=False)
        cls.editor = get_user_model().objects.create_user(
            "editor", is_usage_capped=False
        )
        source = cls.make_corpus(
            "Source",
            allow_comments=False,
            post_processors=["source.processor"],
            corpus_agent_instructions="Instructions of the source",
            document_agent_instructions="Instructions of the source",
        )
        cls.write_article(source, "# Source\n\nAbout the source.")
        party = cls.add_label(source, "Party")
        lease, *_ = source.add_document(
            document=Document.objects.create(
                title="Lease",
                creator=cls.owner,
                file_type="application/pdf",
                page_count=1,
                pdf_file=ContentFile(_MINIMAL_PDF_BYTES, "lease.pdf"),
                txt_extract_file=ContentFile(b"lease", "lease.txt"),
                pawls_parse_file=ContentFile(b"[]", "lease.json"),
            ),
            user=cls.owner,
        )
        Annotation.objects.create(
            document=lease,
            corpus=source,
            annotation_label=party,
            raw_text="Acme",
            creator=cls.owner,
        )
        with build_corpus_v2_zip(source.pk, cls.owner) as archive:
            cls.archive = archive.read()

    @classmethod
    def make_corpus(cls, title, **fields) -> Corpus:
        labels = LabelSet.objects.create(title=f"Labels: {title}", creator=cls.owner)
        corpus = Corpus.objects.create(
            title=title, creator=cls.owner, label_set=labels, **fields
        )
        labels.corpus = corpus
        labels.save()
        return corpus

    @classmethod
    def add_label(cls, corpus, text) -> AnnotationLabel:
        label = AnnotationLabel.objects.create(
            text=text, label_type=TOKEN_LABEL, creator=cls.owner
        )
        corpus.label_set.annotation_labels.add(label)
        return label

    @classmethod
    def write_article(cls, corpus, text):
        assert CorpusService.update_description(cls.owner, corpus, text).ok
        refresh_description_cache_for_corpus(corpus.pk)

    def settings_of(self, corpus) -> dict[str, Any]:
        return Corpus.objects.values(*SETTINGS).get(pk=corpus.pk)

    def import_into(self, corpus, user=None, **options):
        return import_corpus_v2_from_bytes(
            ContentFile(self.archive), (user or self.owner).pk, corpus.pk, **options
        )

    def titles_in(self, corpus) -> list[str | None]:
        documents = CorpusDocumentService.get_corpus_documents(
            self.owner, corpus, include_caml=True
        )
        return list(documents.order_by("title").values_list("title", flat=True))

    def test_settings_stay_and_contents_arrive(self):
        target = self.make_corpus(
            "Target",
            post_processors=["target.processor"],
            corpus_agent_instructions="Instructions of the target",
        )
        self.write_article(target, "# Target\n\nAbout the target.")
        before = self.settings_of(target)
        self.assertIn("About the target", before["description"])

        self.assertEqual(self.import_into(target), target.pk)

        self.assertEqual(self.settings_of(target), before)
        # One article, because a second one could become the front page.
        self.assertEqual(self.titles_in(target), ["Lease", "Readme.CAML"])
        imported = Annotation.objects.get(corpus=target, raw_text="Acme")
        assert imported.annotation_label is not None
        self.assertEqual(imported.annotation_label.text, "Party")

    def test_labels_are_reused_and_the_missing_ones_added(self):
        target = self.make_corpus("Target")
        own = self.add_label(target, "Party")
        rent = self.add_label(target, "Rent")
        self.import_into(target)
        labels = LabelSet.objects.get(pk=target.label_set_id).annotation_labels
        self.assertLessEqual({own, rent}, set(labels.all()))
        self.assertEqual(
            Annotation.objects.get(corpus=target, raw_text="Acme").annotation_label,
            own,
        )

    def test_a_description_without_an_article_stays(self):
        target = self.make_corpus("Target", description="Leases of 2026")
        before = self.settings_of(target)
        self.import_into(target)
        self.assertEqual(self.settings_of(target), before)
        self.assertEqual(self.titles_in(target), ["Lease"])

    def test_a_corpus_without_an_article_or_labels_gets_them(self):
        target = Corpus.objects.create(title="Target", creator=self.owner)
        self.import_into(target)
        after = Corpus.objects.get(pk=target.pk)
        self.assertEqual(after.title, "Target")
        self.assertIn("About the source", after.description)
        assert after.label_set is not None
        self.assertTrue(after.label_set.annotation_labels.filter(text="Party").exists())

    def test_without_an_article_the_archive_can_still_describe_the_corpus(self):
        source = self.make_corpus("Plain", description="Leases of A_B_C Ltd")
        with build_corpus_v2_zip(source.pk, self.owner) as archive:
            contents = archive.read()
        with zipfile.ZipFile(io.BytesIO(contents)) as archive:
            data = json.loads(archive.read("data.json"))
        for version in ("1.0", "2.0"):
            with self.subTest(version=version):
                older = io.BytesIO()
                with zipfile.ZipFile(older, "w") as archive:
                    archive.writestr(
                        "data.json", json.dumps({**data, "version": version})
                    )
                target = self.make_corpus(version)
                imported = import_corpus_v2_from_bytes(
                    ContentFile(older.getvalue()), self.owner.pk, target.pk
                )
                self.assertEqual(imported, target.pk)
                target.refresh_from_db()
                self.assertEqual(target.description, "Leases of A_B_C Ltd")
                self.assertEqual(target.description_preview, "Leases of A_B_C Ltd")
        for name, described, adopt, expected in (
            ("empty", "", False, "Leases of A_B_C Ltd"),
            ("described", "Leases of 2026", False, "Leases of 2026"),
            ("placeholder", "", True, "Leases of A_B_C Ltd"),
        ):
            with self.subTest(target=name):
                target = self.make_corpus(name, description=described)
                imported = import_corpus_v2_from_bytes(
                    ContentFile(contents),
                    self.owner.pk,
                    target.pk,
                    adopt_settings=adopt,
                )
                self.assertEqual(imported, target.pk)
                self.assertEqual(self.settings_of(target)["description"], expected)
                if name == "empty":
                    target.refresh_from_db()
                    self.assertEqual(target.description_preview, expected)

    def test_a_corpus_made_for_the_archive_takes_over_its_settings(self):
        """The placeholder of an upload and the shell of a fork."""
        target = Corpus.objects.create(title="New Import", creator=self.owner)
        self.import_into(target, adopt_settings=True)
        after = Corpus.objects.get(pk=target.pk)
        self.assertEqual(after.title, "Source")
        self.assertFalse(after.allow_comments)
        self.assertEqual(after.post_processors, ["source.processor"])
        self.assertEqual(after.corpus_agent_instructions, "Instructions of the source")
        self.assertIn("About the source", after.description)

    def test_an_import_cannot_go_around_the_rules_for_a_shared_label_set(self):
        """It used to put a new label set in its place."""
        shared = LabelSet.objects.create(title="Firm-wide", creator=self.owner)
        target = Corpus.objects.create(
            title="Target", creator=self.owner, label_set=shared
        )
        set_permissions_for_obj_to_user(
            self.editor, target, [P.READ, P.CREATE, P.UPDATE]
        )
        before = self.settings_of(target)
        self.assertIsNone(self.import_into(target, self.editor))
        self.assertEqual(self.settings_of(target), before)
        self.assertEqual(self.titles_in(target), [])
        self.assertFalse(shared.annotation_labels.exists())
