"""Replacing a document's content, by upload or by restoring a version."""

import io
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from walls.shortcuts import assign_perm

from opencontractserver.annotations.models import (
    AuthorityNamespace,
    AuthorityRelationship,
)
from opencontractserver.corpuses.models import Corpus, TemporaryFileHandle
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.document_imports.services import (
    DocumentImportPermissionError,
    import_document_for_user,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.documents.versioning import import_document
from opencontractserver.enrichment.authorities import (
    AuthorityCorpusBootstrapper,
    AuthoritySection,
    find_authority_target,
)
from opencontractserver.enrichment.authority_sources import (
    AuthoritySourceRecord,
    AuthorityWeight,
    InstrumentType,
    RelationshipType,
    SourceRelationship,
    SourceStatus,
)
from opencontractserver.llms.tools.core_tools.text_document_import import (
    create_or_update_text_document,
)
from opencontractserver.notifications.models import Notification
from opencontractserver.tasks.doc_tasks import (
    mark_doc_failed_on_chain_error,
    set_doc_lock_state,
)
from opencontractserver.tasks.import_tasks import process_documents_zip
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

PATH = "/documents/Lease.txt"
RESTORE = """
    mutation ($document: String!, $corpus: String!) {
        restoreDocumentToVersion(documentId: $document, corpusId: $corpus) {
            ok message newVersionNumber
        }
    }
"""
VERSIONS = """
    query ($document: ID!, $corpus: ID!) {
        document(id: $document) {
            canRestore(corpusId: $corpus)
            versionHistory { versions { createdBy { id } } }
        }
    }
"""


class ReplacementCase(TestCase):
    """``editor`` may change the corpus, but not ``owner``'s documents in it."""

    def setUp(self):
        self.owner, self.editor, self.partner = (
            User.objects.create_user(username=name)
            for name in ("owner", "editor", "partner")
        )
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)
        set_permissions_for_obj_to_user(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.first = self.write(self.owner, "Draft")[0]

    def write(self, user, text, path=PATH, **kwargs):
        return import_document(
            corpus=self.corpus,
            path=path,
            content=text.encode(),
            user=user,
            file_type="text/plain",
            title="Lease.txt",
            **kwargs,
        )

    def share(self, user, document):
        set_permissions_for_obj_to_user(user, document, [P.READ, P.UPDATE])

    def current(self, path=PATH):
        return DocumentPath.objects.get(corpus=self.corpus, path=path, is_current=True)

    def paths(self):
        return {
            row.path: row.document.creator.username
            for row in DocumentPath.objects.filter(corpus=self.corpus, is_current=True)
        }


class ReplaceTests(ReplacementCase):
    def test_replacing_takes_update_on_the_document(self):
        for kwargs in ({}, {"skip_if_unchanged": True, "description": "Mine"}):
            with self.assertRaises(PermissionError):
                self.write(self.editor, "Draft", **kwargs)
        self.assertEqual(self.current().document, self.first)
        self.assertEqual(Document.objects.get(pk=self.first.pk).description, "")

        self.share(self.editor, self.first)
        document, status, path = self.write(self.editor, "Final")
        self.assertEqual((status, path.version_number), ("updated", 2))
        self.assertEqual(self.current().document, document)

    def test_a_version_keeps_the_owner_and_the_grants(self):
        lawyers = Group.objects.create(name="lawyers")
        assign_perm("documents.read_document", lawyers, self.first)
        self.partner.groups.add(lawyers)
        self.share(self.editor, self.first)

        document, _, path = self.write(self.editor, "Final")
        self.assertEqual((document.creator, path.creator), (self.owner, self.editor))
        for user, permission, expected in (
            (self.owner, P.DELETE, True),
            (self.editor, P.UPDATE, True),
            (self.editor, P.DELETE, False),
            (self.partner, P.READ, True),
            (self.partner, P.UPDATE, False),
        ):
            with self.subTest(user=user.username, permission=permission):
                self.assertEqual(document.user_can(user, permission), expected)

    def test_a_version_is_public_when_its_corpus_is(self):
        Document.objects.filter(pk=self.first.pk).update(is_public=True)
        self.assertFalse(self.write(self.owner, "Internal notes")[0].is_public)
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.corpus.refresh_from_db()
        self.assertTrue(self.write(self.owner, "Final")[0].is_public)

    def test_the_corpus_creator_edits_its_description(self):
        set_permissions_for_obj_to_user(self.partner, self.corpus, [P.READ, P.UPDATE])
        import_document(
            corpus=self.corpus,
            path="Readme.CAML",
            content=b"# Deals",
            user=self.partner,
            file_type="text/markdown",
            title="Readme.CAML",
        )
        result = CorpusService.update_description(self.owner, self.corpus, "# Leases")
        self.assertTrue(result.ok, result.error)
        document = self.current("Readme.CAML").document
        self.assertTrue(document.user_can(self.owner, P.CRUD))

    def test_an_authority_refresh_leaves_a_section_that_the_user_may_not_replace(self):
        """It says so, and goes on with the next one."""

        def refresh(user, text):
            return AuthorityCorpusBootstrapper().bootstrap(
                creator_id=user.pk,
                corpus_title="",
                corpus_id=self.corpus.pk,
                sections=[
                    AuthoritySection(
                        "dgcl:145", "DGCL 145", text, metadata={"n": text}
                    ),
                    AuthoritySection(f"dgcl:{user.pk}", f"DGCL {user.pk}", text),
                ],
            )

        section, _ = refresh(self.editor, "Old law")["document_ids"]
        result = refresh(self.owner, "New law")
        self.assertEqual(
            (result["documents_created"], result["documents_updated"]), (1, 0)
        )
        self.assertEqual(result["refused_keys"], ["dgcl:145"])
        self.assertEqual(result["document_ids"][0], section)
        document = self.current("/documents/DGCL_145").document
        self.assertEqual(document.pk, section)
        self.assertEqual(document.txt_extract_file.read(), b"Old law")
        self.assertEqual((document.custom_meta or {})["n"], "Old law")

        self.share(self.owner, document)
        result = refresh(self.owner, "New law")
        self.assertEqual(result["refused_keys"], [])
        document = self.current("/documents/DGCL_145").document
        self.assertEqual(document.txt_extract_file.read(), b"New law")

    def test_an_unchanged_section_of_someone_else_is_not_refused(self):
        for user in (self.editor, self.owner):
            result = AuthorityCorpusBootstrapper().bootstrap(
                creator_id=user.pk,
                corpus_title="",
                corpus_id=self.corpus.pk,
                sections=[AuthoritySection("dgcl:145", "DGCL 145", "Law")],
            )
        self.assertEqual(result["documents_skipped"], 1)
        self.assertEqual(result["refused_keys"], [])

        for user in (self.editor, self.owner):
            result = self.import_record(user, 146, "Law")
        self.assertEqual(result["documents_skipped"], 1)
        self.assertEqual(result["refused_keys"], [])

    def refresh(self, user, text, title="Lease.txt"):
        result = AuthorityCorpusBootstrapper().bootstrap(
            creator_id=user.pk,
            corpus_title="",
            corpus_id=self.corpus.pk,
            sections=[AuthoritySection("dgcl:145", title, text)],
        )
        return result["document_ids"][0]

    def test_a_section_is_not_filed_over_a_document_with_its_title(self):
        """Nor does it leave its key there, also when both say the same."""
        for text in ("Draft", "Law"):
            with self.subTest(text=text):
                section = self.refresh(self.editor, text)
                self.assertNotEqual(section, self.first.pk)
                self.assertEqual(self.current().document, self.first)
                self.first.refresh_from_db()
                self.assertNotIn("canonical_key", self.first.custom_meta or {})
                self.assertEqual(self.first.txt_extract_file.read(), b"Draft")
        # The second time it found its own, by the key.
        self.assertEqual(
            self.paths(), {PATH: "owner", "/documents/Lease_1.txt": "editor"}
        )

    def test_a_section_that_lost_its_key_is_found_by_its_title(self):
        section = self.refresh(self.editor, "Law", "DGCL 145")
        Document.objects.filter(pk=section).update(custom_meta={})
        self.assertEqual(self.refresh(self.editor, "Law", "DGCL 145"), section)
        document = Document.objects.get(pk=section)
        self.assertEqual((document.custom_meta or {})["canonical_key"], "dgcl:145")

    def test_a_markdown_source_is_found_by_its_key(self):
        """A second document with the key would leave citations with the old text."""
        markdown = {"mime_type": "text/markdown"}
        (source,) = self.import_record(self.editor, 145, "Old", **markdown)[
            "document_ids"
        ]
        result = self.import_record(self.owner, 145, "New", **markdown)
        self.assertEqual(result["refused_keys"], ["dgcl:145"])
        self.assertEqual(result["document_ids"], [source])

        result = self.import_record(self.editor, 145, "New", **markdown)
        self.assertEqual(result["documents_updated"], 1)
        keyed = DocumentPath.objects.live(corpus=self.corpus).filter(
            document__custom_meta__canonical_key="dgcl:145"
        )
        self.assertEqual(keyed.get().document_id, result["document_ids"][0])

    def test_the_article_of_a_corpus_is_no_source(self):
        title = "Readme.CAML"
        CorpusService.update_description(self.owner, self.corpus, "Welcome")
        article = self.current(title).document_id
        self.assertNotEqual(self.refresh(self.owner, "Law", title), article)
        self.assertEqual(self.current(title).document_id, article)

    def test_a_source_that_says_something_else_about_the_same_text_is_refused(self):
        """When it was fetched is no change."""
        fetched = datetime(2026, 1, 5, tzinfo=timezone.utc)
        self.import_record(self.editor, 145, "Law", retrieved_at=fetched)
        for changed, refused in (
            ({"retrieved_at": fetched + timedelta(days=1)}, []),
            ({"status": SourceStatus.SUPERSEDED}, ["dgcl:145"]),
            ({"title": "DGCL 145 (repealed)"}, ["dgcl:145"]),
        ):
            with self.subTest(changed=changed):
                record = {"retrieved_at": fetched, **changed}
                result = self.import_record(self.owner, 145, "Law", **record)
                self.assertEqual(result["refused_keys"], refused)
                self.assertEqual(result["documents_skipped"], int(not refused))
        document = Document.objects.get(pk=result["document_ids"][0])
        self.assertEqual((document.custom_meta or {})["status"], "CURRENT")

    def make_editor_an_authority_administrator(self):
        """Only such a person changes links between authorities. It opens no documents."""
        User.objects.filter(pk=self.editor.pk).update(is_superuser=True)

    def test_a_refused_section_keeps_its_relationships(self):
        self.make_editor_an_authority_administrator()
        first, second = "dgcl:1", "dgcl:2"
        for user, text, targets, refused, kept in (
            (self.editor, "Old", [first], [], {first}),
            (self.owner, "New", [second], ["dgcl:145"], {first}),
            (self.owner, "Old", [second], ["dgcl:145"], {first}),
            (self.owner, "Old", [], ["dgcl:145"], {first}),
            (self.owner, "Old", [first], [], {first}),
            (self.editor, "Old", [], [], set()),
        ):
            with self.subTest(user=user.username, text=text, targets=targets):
                result = self.import_section(user, text, targets=targets)
                self.assertEqual(result["refused_keys"], refused)
                self.assertEqual(self.targets(), kept)
        # Nothing is left to do.
        result = self.import_section(self.editor, "Old")
        self.assertEqual(result["documents_skipped"], 1)

    def test_relationships_from_elsewhere_stay_with_what_is_unchanged(self):
        self.make_editor_an_authority_administrator()
        for bring_in in (self.import_section, self.import_record_145):
            with self.subTest(bring_in=bring_in.__name__):
                bring_in(self.editor, "Law")
                AuthorityRelationship.objects.create(
                    source_key="dgcl:145",
                    relationship_type=RelationshipType.AMENDS,
                    target_key="dgcl:1",
                    source="provider",
                    origin="provider",
                )
                result = bring_in(self.owner, "Law")
                self.assertEqual(result["refused_keys"], [])
                self.assertEqual(self.targets(), {"dgcl:1"})
                bring_in(self.editor, "Law")
                self.assertEqual(self.targets(), set())

    def test_a_new_heading_is_a_change(self):
        (pk,) = self.import_section(self.editor, "Law")["document_ids"]
        document = Document.objects.get(pk=pk)
        for user, refused, title in (
            (self.owner, ["dgcl:145"], "DGCL 145"),
            (self.editor, [], "Indemnification"),
            (self.owner, [], "Indemnification"),
        ):
            with self.subTest(user=user.username, refused=refused):
                result = self.import_section(user, "Law", heading="Indemnification")
                self.assertEqual(result["refused_keys"], refused)
                self.assertEqual(result["document_ids"], [pk])
                document.refresh_from_db()
                self.assertEqual(document.title, title)

    def test_new_text_is_a_change_whatever_hash_a_curator_keeps(self):
        (pk,) = self.import_record(self.editor, 145, "Law")["document_ids"]
        document = Document.objects.get(pk=pk)
        document.custom_meta = {
            **(document.custom_meta or {}),
            "authority_curator_fields": ["content_hash"],
        }
        document.save()
        for text, refused in (("Law", []), ("New law", ["dgcl:145"])):
            with self.subTest(text=text):
                result = self.import_record(self.owner, 145, text)
                self.assertEqual(result["refused_keys"], refused)

    def test_of_two_documents_with_a_key_the_one_that_is_cited_decides(self):
        cited, _ = self.write_two_with_one_key()
        self.assertEqual(find_authority_target("dgcl:145", self.owner), cited)
        for bring_in in (self.import_section, self.import_record_145):
            with self.subTest(bring_in=bring_in.__name__):
                result = bring_in(self.owner, "New law")
                self.assertEqual(result["refused_keys"], ["dgcl:145"])
                self.assertEqual(result["document_ids"], [cited.pk])
        result = self.import_section(self.editor, "New law")
        self.assertEqual(result["documents_updated"], 1)
        target = find_authority_target("dgcl:145", self.editor)
        assert target is not None
        self.assertEqual(result["document_ids"], [target.pk])
        self.assertEqual(target.txt_extract_file.read(), b"New law")

    def test_a_document_that_the_importer_cannot_cite_does_not_decide(self):
        for bring_in in (self.import_section, self.import_record_145):
            with self.subTest(bring_in=bring_in.__name__):
                hidden, other = self.write_two_with_one_key(hide_first=True)
                self.assertEqual(find_authority_target("dgcl:145", self.owner), other)
                result = bring_in(self.owner, "New law")
                self.assertEqual(result["refused_keys"], [])
                target = find_authority_target("dgcl:145", self.owner)
                assert target is not None
                self.assertEqual(result["document_ids"], [target.pk])
                self.assertEqual(target.version_tree_id, other.version_tree_id)
                hidden.refresh_from_db()
                self.assertTrue(hidden.is_current)
                for document in (hidden, target):
                    Document.objects.filter(pk=document.pk).update(custom_meta={})

    def write_two_with_one_key(self, hide_first=False):
        """The older one is the editor's, the newer one the owner's."""
        AuthorityNamespace.objects.update_or_create(
            prefix="dgcl",
            defaults={"authority_corpus": self.corpus, "is_global": False},
        )
        pair = []
        for user, hidden in ((self.editor, hide_first), (self.owner, False)):
            path = f"/documents/{Document.objects.count()}.txt"
            document = self.write(user, "Law", path)[0]
            document.custom_meta = {"canonical_key": "dgcl:145"}
            document.is_public = not hidden
            document.save()
            pair.append(document)
        return pair

    def import_record_145(self, user, text):
        return self.import_record(user, 145, text)

    def import_section(self, user, text, heading="DGCL 145", targets=()):
        links = tuple(
            SourceRelationship(target, RelationshipType.AMENDS) for target in targets
        )
        return AuthorityCorpusBootstrapper().bootstrap(
            creator_id=user.pk,
            corpus_title="",
            corpus_id=self.corpus.pk,
            sections=[AuthoritySection("dgcl:145", heading, text, relationships=links)],
        )

    @staticmethod
    def targets():
        found = AuthorityRelationship.objects.filter(source_key="dgcl:145")
        return set(found.values_list("target_key", flat=True))

    def import_record(self, user, number, text, **fields):
        given: dict[str, Any] = {
            "canonical_key": f"dgcl:{number}",
            "title": f"DGCL {number}",
            "source_url": f"https://example.gov/{number}",
            "source_identifier": str(number),
            "publisher": "Example Authority",
            "jurisdiction": "us-test",
            "authority_type": "regulation",
            "instrument_type": InstrumentType.REGULATION,
            "issued_date": None,
            "effective_from": None,
            "effective_until": None,
            "status": SourceStatus.CURRENT,
            "authority_weight": AuthorityWeight.CONTROLLING,
            "parent_key": None,
            "version_label": None,
            "content": text.encode(),
            "mime_type": "text/plain",
            "corpus_slug": "deals",
            **fields,
        }
        record = AuthoritySourceRecord(**given)
        return AuthorityCorpusBootstrapper().bootstrap(
            creator_id=user.pk,
            corpus_title="",
            corpus_id=self.corpus.pk,
            sections=[record],
        )

    def file_record(self, user, number, text):
        """Import one rich record. Returns what was done and the path of the document."""
        result = self.import_record(user, number, text)
        (pk,) = result["document_ids"]
        path = DocumentPath.objects.live(corpus=self.corpus, document=pk).get().path
        return result["documents_created"], result["documents_updated"], path

    def test_a_source_record_is_filed_next_to_the_document_of_someone_else(self):
        path = "/documents/authorities/dgcl_145--145.txt"
        filed = self.write(self.owner, "Draft", path)[0]
        beside = "/documents/authorities/dgcl_145--145_1.txt"
        self.assertEqual(self.file_record(self.editor, 145, "Law"), (1, 0, beside))
        # After that it is found by its key.
        self.assertEqual(self.file_record(self.editor, 145, "New law"), (0, 1, beside))
        self.assertEqual(self.file_record(self.owner, 145, "Newer law"), (0, 0, beside))
        self.assertEqual(
            self.import_record(self.owner, 145, "Newer law")["refused_keys"],
            ["dgcl:145"],
        )
        document = self.current(beside).document
        self.assertEqual(document.txt_extract_file.read(), b"New law")
        self.assertEqual(self.current(path).document, filed)
        self.assertEqual(filed.txt_extract_file.read(), b"Draft")

    def test_a_source_record_replaces_a_document_at_its_path_that_the_user_may(self):
        path = "/documents/authorities/dgcl_146--146.txt"
        self.write(self.owner, "Draft", path)
        self.assertEqual(self.file_record(self.owner, 146, "Law"), (0, 1, path))

    @pytest.mark.usefixtures("enable_doc_processing_signals")
    def test_a_version_is_processed_for_whoever_added_it(self):
        self.share(self.editor, self.first)
        for inactive, expected in (
            (self.owner, self.editor),
            (self.editor, self.owner),
        ):
            User.objects.update(is_active=True)
            with patch("opencontractserver.documents.signals.chain") as chain:
                with self.captureOnCommitCallbacks(execute=True):
                    self.write(self.editor, "Final")
                    User.objects.filter(pk=inactive.pk).update(is_active=False)
            users = {step["kwargs"].get("user_id") for step in chain.call_args.args}
            self.assertEqual(users - {None}, {expected.pk})

    def test_whoever_added_a_version_hears_how_it_went(self):
        self.share(self.editor, self.first)
        for finish, kwargs in (
            (set_doc_lock_state, {"locked": False}),
            (mark_doc_failed_on_chain_error, {}),
        ):
            document = self.write(self.editor, "Final", backend_lock=True)[0]
            Notification.objects.all().delete()
            finish(doc_id=document.pk, **kwargs)
            told = Notification.objects.values_list("recipient", flat=True)
            self.assertCountEqual(told, [self.owner.pk, self.editor.pk])


class ImportByNameTests(ReplacementCase):
    """A name someone else's document has gets a path of its own."""

    def upload(self, user, **kwargs):
        result = import_document_for_user(
            user=user,
            file_bytes=b"Uploaded",
            filename="Lease.txt",
            title="Lease.txt",
            description="",
            add_to_corpus_id=self.corpus.pk,
            **kwargs,
        )
        self.assertIsNone(result.error)
        return result

    def test_upload(self):
        self.assertEqual(self.upload(self.editor).status, "created")
        self.assertEqual(self.upload(self.editor).status, "updated")
        self.assertEqual(
            self.paths(), {PATH: "owner", "/documents/Lease_1.txt": "editor"}
        )
        self.assertEqual(self.upload(self.owner).status, "updated")

    @override_settings(USAGE_CAPPED_USER_DOC_CAP_COUNT=2)
    def test_a_version_counts_against_whoever_adds_it(self):
        self.share(self.editor, self.first)
        self.upload(self.editor)
        self.upload(self.editor)
        with self.assertRaises(DocumentImportPermissionError):
            self.upload(self.editor)
        for user, count in ((self.owner, 1), (self.editor, 2)):
            data = execute_as(user, "{ me { totalDocumentsUploaded } }")
            self.assertEqual(data["me"]["totalDocumentsUploaded"], count)

    def test_a_slug_does_not_reveal_the_owners_documents(self):
        self.share(self.editor, self.first)
        Document.objects.create(title="M", creator=self.owner, slug="secret-merger")
        document = self.upload(self.editor, slug="secret-merger").document
        self.assertNotEqual(document.slug, "secret-merger")
        with self.assertRaisesMessage(AssertionError, "it could not be saved"):
            self.corpus.remove_document(path=PATH, user=self.owner)
            self.upload(self.owner, slug="secret-merger")

    def test_an_update_does_not_widen_the_uploaders_rights(self):
        self.share(self.editor, self.first)
        document = self.upload(self.editor).document
        self.assertFalse(document.user_can(self.editor, P.DELETE))

    def test_zip(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("Lease.txt", "Zipped")
        handle = TemporaryFileHandle.objects.create()
        handle.file = ContentFile(archive.getvalue(), name="bundle.zip")
        handle.save()
        result = process_documents_zip.apply(
            args=(handle.pk, self.editor.pk, "job"),
            kwargs={"corpus_id": self.corpus.pk},
        ).get()
        self.assertEqual((result["processed_files"], result["errors"]), (1, []))
        self.assertEqual(
            self.paths(), {PATH: "owner", "/documents/Lease_1.txt": "editor"}
        )

    def test_agent_tool(self):
        def save(user):
            return create_or_update_text_document(
                corpus_id=self.corpus.pk,
                title="Summary",
                content="Text",
                author_id=user.pk,
            )["status"]

        self.assertEqual(
            [save(user) for user in (self.owner, self.editor) * 2],
            ["created", "created", "updated", "updated"],
        )


class RestoreTests(ReplacementCase):
    def setUp(self):
        super().setUp()
        self.second = self.write(self.owner, "Final")[0]

    def restore(self, user, document=None):
        return execute_as(
            user,
            RESTORE,
            document=to_global_id("DocumentType", (document or self.first).pk),
            corpus=to_global_id("CorpusType", self.corpus.pk),
        )["restoreDocumentToVersion"]

    def details(self, user, document=None):
        return execute_as(
            user,
            VERSIONS,
            document=to_global_id("DocumentType", (document or self.second).pk),
            corpus=to_global_id("CorpusType", self.corpus.pk),
        )["document"]

    def test_restoring_takes_update_on_the_current_document(self):
        self.share(self.editor, self.first)
        self.assertFalse(self.restore(self.editor)["ok"])
        self.assertFalse(self.details(self.editor, self.first)["canRestore"])
        self.assertEqual(self.current().document, self.second)

        self.share(self.editor, self.second)
        self.assertTrue(self.details(self.editor)["canRestore"])
        result = self.restore(self.editor)
        self.assertEqual((result["ok"], result["newVersionNumber"]), (True, 3))

        path = self.current()
        self.assertEqual(path.creator, self.editor)
        self.assertEqual(path.document.creator, self.owner)
        self.assertEqual(path.document.parent, self.second)
        self.assertEqual(path.document.txt_extract_file.read(), b"Draft")
        self.assertFalse(path.document.user_can(self.editor, P.DELETE))

    def test_restoring_takes_read_on_the_earlier_version(self):
        self.share(self.editor, self.second)
        self.assertFalse(self.restore(self.editor)["ok"])

    def test_restoring_takes_update_on_the_corpus(self):
        for document in (self.first, self.second):
            self.share(self.partner, document)
        self.assertFalse(self.restore(self.partner)["ok"])
        set_permissions_for_obj_to_user(self.partner, self.corpus, [P.READ, P.UPDATE])
        self.assertTrue(self.restore(self.partner)["ok"])

    def test_a_version_from_an_earlier_release_is_still_the_owners(self):
        """It belonged to its uploader, who was the only one with a grant."""
        Document.objects.filter(pk=self.second.pk).update(creator=self.editor)
        set_permissions_for_obj_to_user(self.editor, self.second, [P.CRUD])

        self.assertTrue(self.details(self.owner, self.first)["canRestore"])
        self.assertTrue(self.restore(self.owner)["ok"])
        document = self.current().document
        self.assertEqual(document.creator, self.owner)
        self.assertTrue(document.user_can(self.editor, P.UPDATE))

    def test_history_names_who_added_each_version(self):
        self.share(self.editor, self.second)
        self.write(self.editor, "Signed")
        versions = self.details(self.owner)["versionHistory"]["versions"]
        self.assertEqual(
            [version["createdBy"]["id"] for version in versions],
            [
                to_global_id("UserType", user.pk)
                for user in (self.owner, self.owner, self.editor)
            ],
        )
