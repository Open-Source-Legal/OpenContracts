"""Check the shared predicates directly, before consumers switch to them."""

from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Group
from django.db import OperationalError, connection, transaction
from django.test import TestCase, TransactionTestCase
from walls.shortcuts import assign_perm

from opencontractserver.annotations.models import AnnotationLabel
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

    def matches(self, actor, action=P.READ):
        scope = standard.authorized(Corpus, actor, action)
        return Corpus.objects.filter(scope, pk=self.corpus.pk).exists()

    def test_group_grants_are_action_specific(self):
        group = Group.objects.create(name="contributors")
        self.reader.groups.add(group)
        assign_perm("read_corpus", group, self.corpus)
        self.assertTrue(self.matches(self.reader))
        self.assertFalse(self.matches(self.reader, P.UPDATE))
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.UPDATE])
        self.assertTrue(self.matches(self.reader, P.UPDATE))
        # Without the group nothing is left that gives READ.
        self.reader.groups.remove(group)
        self.assertFalse(self.matches(self.reader, P.UPDATE))
        self.assertFalse(self.matches(self.reader))
        self.assertTrue(self.matches(self.owner, P.UPDATE))

    def test_public_only_contributes_read(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        for actor in (None, AnonymousUser(), self.reader):
            with self.subTest(actor=actor):
                self.assertTrue(self.matches(actor))
                self.assertFalse(self.matches(actor, P.UPDATE))

    def test_a_list_and_a_check_agree_on_every_action_and_bundle(self):
        label = AnnotationLabel.objects.create(text="Term", creator=self.owner)
        shared = Corpus.objects.create(creator=self.owner, title="Open", is_public=True)
        editor, manager = (
            User.objects.create_user(username=name) for name in ("editor", "manager")
        )
        for corpus in (self.corpus, shared):
            set_permissions_for_obj_to_user(self.reader, corpus, [P.READ])
            set_permissions_for_obj_to_user(editor, corpus, [P.CRUD])
            set_permissions_for_obj_to_user(manager, corpus, [P.ALL])
        actors = (self.owner, self.reader, editor, manager, AnonymousUser())
        held = set()
        # Labels have no grant tables.
        for row in (self.corpus, shared, label):
            rows = type(row).objects.filter(pk=row.pk)
            for actor in actors:
                for action in P:
                    with self.subTest(row=row, actor=actor.username, action=action):
                        allowed = standard.can_access(actor, row, action)
                        scope = standard.authorized(type(row), actor, action)
                        self.assertEqual(rows.filter(scope).exists(), allowed)
                    if allowed and row == self.corpus:
                        held.add((actor.username, action))
        self.assertIn(("editor", P.CRUD), held)
        self.assertNotIn(("editor", P.ALL), held)
        self.assertIn(("manager", P.ALL), held)
        self.assertNotIn(("grant_reader", P.EDIT), held)

    def test_publication_uses_the_configured_group(self):
        self.assertEqual(policies.published([self.corpus]), set())
        group, _ = Group.objects.get_or_create(name=settings.DEFAULT_PERMISSIONS_GROUP)
        assign_perm("read_corpus", group, self.corpus)
        self.assertEqual(policies.published([self.corpus]), {self.corpus.pk})

    def test_document_membership_and_parent_rights_after_revocation(self):
        from types import SimpleNamespace

        from opencontractserver.annotations.models import Annotation, Note
        from opencontractserver.documents.models import Document, DocumentPath
        from opencontractserver.shared.services.authorization import (
            annotation_rights,
        )
        from opencontractserver.shared.services.authorization import (
            annotations as policy,
        )
        from opencontractserver.shared.services.authorization import (
            notes,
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
        self.assertEqual(
            annotation_rights.parent_rights(*args), annotation_rights.Rights(read=True)
        )
        self.assertFalse(policy.creation_paths(user, self.corpus.pk).exists())
        self.assertFalse(notes.can_access_note(user, note, P.UPDATE))
        self.assertTrue(notes.can_access_note(user, note, P.READ))
        path.is_deleted = True
        path.save()
        self.assertEqual(
            annotation_rights.parent_rights(*args), annotation_rights.Rights()
        )
        path.is_deleted = False
        path.save()
        grant(user, doc, [P.CRUD])
        self.assertTrue(policy.creation_paths(user, self.corpus.pk).exists())
        self.assertTrue(notes.can_access_note(user, note, P.UPDATE))
        rights = annotation_rights.row_rights(row, user)
        self.assertTrue(rights.permits(P.UPDATE))
        self.assertTrue(annotation_rights.can_change_row(user, row, P.UPDATE))
        rows = policy.document_rows(Annotation, doc, self.corpus.pk, user)
        projected = rows.annotate(
            **annotation_rights.project_rights(user, *rights)
        ).get()
        self.assertTrue(projected._can_update)
        self.assertEqual(
            policy.corpus_rows(Annotation, user, self.corpus.pk).get(), row
        )
        self.assertEqual(
            policy.attached_corpus_annotations(user, self.corpus.pk).get(), row
        )
        self.assertFalse(policy.document_rows(Annotation, doc, None, user).exists())
        grant(user, doc, [P.READ])
        self.assertFalse(annotation_rights.row_rights(row, user).update)
        self.assertFalse(annotation_rights.can_change_row(user, row, P.UPDATE))
        self.assertFalse(notes.can_access_note(user, note, P.UPDATE))
        self.assertFalse(
            annotation_rights.can_change_row(AnonymousUser(), row, P.UPDATE)
        )
        row.structural = True
        self.assertFalse(annotation_rights.row_rights(row, self.owner).update)
        self.assertFalse(annotation_rights.can_change_row(self.owner, row, P.UPDATE))
        shared = annotation_rights.row_rights(Annotation(structural=True), user)
        self.assertTrue(shared.read)
        self.assertFalse(shared.update)
        self.assertFalse(notes.can_access_note(AnonymousUser(), note, P.UPDATE))
        self.assertFalse(
            policy.creation_paths(AnonymousUser(), self.corpus.pk).exists()
        )
        self.assertEqual(
            annotation_rights.parent_rights(user, doc.pk, -1),
            annotation_rights.Rights(),
        )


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
