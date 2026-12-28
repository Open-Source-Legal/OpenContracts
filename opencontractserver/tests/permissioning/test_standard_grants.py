"""Check the shared predicates directly, before consumers switch to them."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Group
from django.db import OperationalError, connection, transaction
from django.test import TestCase, TransactionTestCase
from walls.shortcuts import assign_perm

from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.request_memo import answering
from opencontractserver.shared.services.authorization import policies, standard
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class StandardGrantsTests(TestCase):
    owner: User
    reader: User
    corpus: Corpus

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="grant_owner")
        cls.reader = User.objects.create_user(username="grant_reader")
        cls.corpus = Corpus.objects.create(creator=cls.owner, title="Private")

    def matches(self, actor, action=P.READ, *, groups=True):
        scope = standard.authorized(Corpus, actor, action, include_groups=groups)
        return Corpus.objects.filter(scope, pk=self.corpus.pk).exists()

    def test_group_grants_are_action_specific_and_optional(self):
        group = Group.objects.create(name="contributors")
        self.reader.groups.add(group)
        assign_perm("read_corpus", group, self.corpus)
        self.assertTrue(self.matches(self.reader))
        self.assertFalse(self.matches(self.reader, groups=False))
        self.assertFalse(self.matches(self.reader, P.UPDATE))
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.UPDATE])
        self.assertTrue(self.matches(self.reader, P.UPDATE))
        # Without the group nothing is left that gives READ.
        self.assertFalse(self.matches(self.reader, P.UPDATE, groups=False))
        self.assertFalse(self.matches(self.reader, groups=False))
        self.assertTrue(self.matches(self.owner, P.UPDATE))

    def test_public_only_contributes_read(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        for actor in (None, AnonymousUser(), self.reader):
            with self.subTest(actor=actor):
                self.assertTrue(self.matches(actor))
                self.assertFalse(self.matches(actor, P.UPDATE))

    def test_tree_fallback_retains_only_public_and_creator_access(self):
        with patch.object(standard, "grant_ids", side_effect=RuntimeError("lookup")):
            with self.assertRaises(RuntimeError):
                standard.readable(Corpus, self.reader)
            for user in (self.owner, self.reader):
                with self.assertLogs(standard.logger, level="ERROR"):
                    scope = standard.readable_tree(Corpus, user)
                visible = Corpus.objects.filter(scope, pk=self.corpus.pk).exists()
                self.assertEqual(visible, user == self.owner)

    def test_publication_uses_the_configured_group(self):
        self.assertFalse(policies.is_published(self.corpus))
        group, _ = Group.objects.get_or_create(name=settings.DEFAULT_PERMISSIONS_GROUP)
        assign_perm("read_corpus", group, self.corpus)
        self.assertTrue(policies.is_published(self.corpus))

    def test_document_membership_and_parent_rights_after_revocation(self):
        from types import SimpleNamespace

        from opencontractserver.annotations.models import Annotation, Note
        from opencontractserver.documents.models import Document, DocumentPath
        from opencontractserver.shared.services.authorization import (
            annotations as policy,
        )

        doc = Document.objects.create(creator=self.owner, title="Member")
        parent = dict(creator=self.owner, corpus=self.corpus, document=doc)
        path = DocumentPath.objects.create(**parent, path="/doc", version_number=1)
        row = Annotation.objects.create(**parent)
        note = Note.objects.create(**parent, title="Note")
        user = self.reader
        self.enterContext(answering(SimpleNamespace()))
        grant = set_permissions_for_obj_to_user
        grant(user, self.corpus, [P.CRUD])
        args = user, doc.pk, self.corpus.pk
        self.assertEqual(policy.parent_rights(*args), policy.Rights(read=True))
        self.assertFalse(policy.creation_paths(user, self.corpus.pk).exists())
        self.assertFalse(policy.can_access_note(user, note, P.UPDATE))
        self.assertTrue(policy.can_access_note(user, note, P.READ))
        path.is_deleted = True
        path.save()
        self.assertEqual(policy.parent_rights(*args), policy.Rights())
        path.is_deleted = False
        path.save()
        grant(user, doc, [P.CRUD])
        self.assertTrue(policy.creation_paths(user, self.corpus.pk).exists())
        self.assertTrue(policy.can_access_note(user, note, P.UPDATE))
        rights = policy.row_rights(row, user)
        self.assertTrue(rights.permits(P.UPDATE))
        self.assertTrue(policy.can_change_row(user, row, P.UPDATE))
        rows = policy.document_rows(Annotation, doc, self.corpus.pk, user)
        projected = rows.annotate(**policy.project_rights(user, *rights)).get()
        self.assertTrue(projected._can_update)
        self.assertEqual(
            policy.corpus_rows(Annotation, user, self.corpus.pk).get(), row
        )
        self.assertEqual(
            policy.attached_corpus_annotations(user, self.corpus.pk).get(), row
        )
        self.assertFalse(policy.document_rows(Annotation, doc, None, user).exists())
        grant(user, doc, [P.READ])
        self.assertFalse(policy.row_rights(row, user).update)
        self.assertFalse(policy.can_change_row(user, row, P.UPDATE))
        self.assertFalse(policy.can_access_note(user, note, P.UPDATE))
        self.assertFalse(policy.can_change_row(AnonymousUser(), row, P.UPDATE))
        row.structural = True
        self.assertFalse(policy.row_rights(row, self.owner).update)
        self.assertFalse(policy.can_change_row(self.owner, row, P.UPDATE))
        shared = policy.row_rights(Annotation(structural=True), user)
        self.assertTrue(shared.read)
        self.assertFalse(shared.update)
        self.assertFalse(policy.can_access_note(AnonymousUser(), note, P.UPDATE))
        self.assertFalse(
            policy.creation_paths(AnonymousUser(), self.corpus.pk).exists()
        )
        self.assertEqual(policy.parent_rights(user, doc.pk, -1), policy.Rights())


class ConcurrentGrantReplacementTests(TransactionTestCase):
    def test_replacements_serialize_even_when_there_are_no_grants_to_lock(self):
        owner = User.objects.create_user(username="grant-creator")
        reader = User.objects.create_user(username="grant-recipient")
        corpus = Corpus.objects.create(creator=owner, title="Shared")

        def replace_with_update():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    # No right in common with the first: only the lock makes it wait.
                    set_permissions_for_obj_to_user(reader, corpus, [P.UPDATE])
            finally:
                connection.close()

        # The first grant is uncommitted. Without a shared lock, the second
        # sweep misses it and both requests' grants survive the two commits.
        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                set_permissions_for_obj_to_user(reader, corpus, [P.DELETE])
                second = executor.submit(replace_with_update)
                with self.assertRaises(OperationalError) as error:
                    second.result(timeout=10)
                self.assertIn("lock timeout", str(error.exception))
            executor.submit(replace_with_update).result(timeout=10)

        held = corpus.corpususerobjectpermission_set.filter(user=reader)
        names = held.values_list("permission__codename", flat=True)
        self.assertEqual(list(names), ["update_corpus"])
