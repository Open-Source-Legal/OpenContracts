"""Pre-computed myPermissions mirror the structural-write break-glass.

The structural-write break-glass (``AnnotationManager.user_can`` /
the relationship policy) lets superusers — and ONLY superusers —
write structural rows. ``myPermissions`` of the rows that the list services return
says the same as the mutations.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from walls import barriers

from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.annotations.services import (
    AnnotationService,
    RelationshipService,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.tests.helpers import shown_rights
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class StructuralMyPermissionsBreakGlassTestCase(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username="bg_admin", email="bga@bg.test", password="x"
        )
        self.owner = User.objects.create_user(
            username="bg_owner", email="bgo@bg.test", password="x"
        )

        # The superuser is the corpus/document CREATOR so it can read the
        # rows like a normal user (scoped admin access — no blanket
        # visibility); the break-glass under test is the WRITE mask only.
        self.corpus = Corpus.objects.create(
            title="BG Corpus", creator=self.superuser, is_public=False
        )
        self.document = Document.objects.create(
            title="BG Doc", creator=self.superuser, is_public=False
        )
        DocumentPath.objects.create(
            document=self.document,
            corpus=self.corpus,
            path="bg-doc.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=self.superuser,
        )
        set_permissions_for_obj_to_user(self.owner, self.corpus, [PermissionTypes.CRUD])
        set_permissions_for_obj_to_user(
            self.owner, self.document, [PermissionTypes.CRUD]
        )

        self.token_label = AnnotationLabel.objects.create(
            text="bg", label_type="TOKEN_LABEL", creator=self.superuser
        )
        self.rel_label = AnnotationLabel.objects.create(
            text="bg_rel", label_type="RELATIONSHIP_LABEL", creator=self.superuser
        )

        self.structural_ann = Annotation.objects.create(
            raw_text="structural",
            json={"x": 1},
            page=1,
            annotation_label=self.token_label,
            creator=self.superuser,
            document=self.document,
            corpus=self.corpus,
            structural=True,
        )
        self.normal_ann = Annotation.objects.create(
            raw_text="normal",
            json={"x": 2},
            page=1,
            annotation_label=self.token_label,
            creator=self.superuser,
            document=self.document,
            corpus=self.corpus,
        )
        self.structural_rel = Relationship.objects.create(
            relationship_label=self.rel_label,
            creator=self.superuser,
            document=self.document,
            corpus=self.corpus,
            structural=True,
        )
        self.normal_rel = Relationship.objects.create(
            relationship_label=self.rel_label,
            creator=self.superuser,
            document=self.document,
            corpus=self.corpus,
        )

    def _flags(self, rows, user) -> dict[int, tuple[bool, bool, bool]]:
        actions = (
            PermissionTypes.READ,
            PermissionTypes.UPDATE,
            PermissionTypes.DELETE,
        )
        return {
            pk: tuple(action in held for action in actions)  # type: ignore[misc]
            for pk, held in shown_rights(rows, user).items()
        }

    def _annotation_perm_map(self, user) -> dict[int, tuple[bool, bool, bool]]:
        rows = AnnotationService.get_document_annotations(
            document_id=self.document.id,
            user=user,
            corpus_id=self.corpus.id,
        )
        return self._flags(rows, user)

    def _relationship_perm_map(self, user) -> dict[int, tuple[bool, bool, bool]]:
        rows = RelationshipService.get_document_relationships(
            document_id=self.document.id,
            user=user,
            corpus_id=self.corpus.id,
        )
        return self._flags(rows, user)

    def assert_flags_agree(self, user, rows):
        """Lists, single rows and the check itself give one answer."""
        actions = (
            PermissionTypes.UPDATE,
            PermissionTypes.DELETE,
            PermissionTypes.COMMENT,
        )
        for row, held in self.offered(rows, user):
            single = type(row).objects.get(pk=row.pk)
            alone = shown_rights([single], user)[row.pk]
            with self.subTest(user=user.username, row=str(row)):
                expected = [row.user_can(user, action) for action in actions]
                self.assertEqual([action in held for action in actions], expected)
                self.assertEqual([action in alone for action in actions], expected)

    def offered(self, rows, user):
        """Each row with what it offers. They are of two models, with IDs of their own."""
        for model in (Annotation, Relationship):
            alike = [row for row in rows if isinstance(row, model)]
            held = shown_rights(alike, user)
            yield from ((row, held[row.pk]) for row in alike)

    def listed(self, user, **kwargs):
        place = {"document_id": self.document.pk, "corpus_id": self.corpus.pk}
        return [
            *AnnotationService.get_document_annotations(user=user, **place, **kwargs),
            *RelationshipService.get_document_relationships(user=user, **place),
        ]

    def test_flags_agree_with_checks(self):
        shared = StructuralAnnotationSet.objects.create(content_hash="bg-shared")
        Document.objects.filter(pk=self.document.pk).update(
            structural_annotation_set=shared
        )
        place = {"structural_set": shared, "structural": True}
        Annotation.objects.create(creator=self.superuser, **place)
        Relationship.objects.create(creator=self.superuser, **place)
        reader = User.objects.create_user(username="bg_reader")
        for parent in (self.corpus, self.document):
            set_permissions_for_obj_to_user(reader, parent, [PermissionTypes.READ])
        for comments in (False, True):
            Corpus.objects.filter(pk=self.corpus.pk).update(allow_comments=comments)
            for user in (self.superuser, self.owner, reader):
                rows = self.listed(user)
                self.assertEqual(len(rows), 6)
                self.assert_flags_agree(user, rows)

    def test_nobody_is_offered_to_change_an_earlier_version(self):
        def offers(user, action, rows):
            return [action in held for _, held in self.offered(rows, user)]

        update, superuser = PermissionTypes.UPDATE, self.superuser
        self.assertTrue(any(offers(superuser, update, self.listed(superuser))))
        DocumentPath.objects.filter(document=self.document).update(is_current=False)
        Document.objects.filter(pk=self.document.pk).update(is_current=False)
        for user in (self.superuser, self.owner):
            rows = self.listed(user, check_current_version=False)
            self.assertEqual(len(rows), 4)
            self.assertTrue(all(offers(user, PermissionTypes.READ, rows)))
            self.assertFalse(any(offers(user, PermissionTypes.CREATE, rows)))
            self.assert_flags_agree(user, rows)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_legal_hold_shows_in_the_flags(self):
        barriers.hold(
            "Hold", objects=[self.document], permissions=["documents.update_document"]
        )
        for user in (self.superuser, self.owner):
            rows = self.listed(user)
            held = [held for _, held in self.offered(rows, user)]
            self.assertFalse(any(PermissionTypes.UPDATE in each for each in held))
            self.assertTrue(any(PermissionTypes.DELETE in each for each in held))
            self.assert_flags_agree(user, rows)

    def test_superuser_sees_structural_writes_via_breakglass(self):
        perms = self._annotation_perm_map(self.superuser)
        self.assertEqual(perms[self.structural_ann.pk], (True, True, True))
        self.assertEqual(perms[self.normal_ann.pk], (True, True, True))
        # myPermissions must agree with what the mutation gate will allow.
        self.assertTrue(
            self.structural_ann.user_can(self.superuser, PermissionTypes.UPDATE)
        )

    def test_owner_with_crud_is_masked_on_structural_annotation(self):
        perms = self._annotation_perm_map(self.owner)
        self.assertEqual(
            perms[self.structural_ann.pk],
            (True, False, False),
            "non-superuser shown structural write affordances — UI would "
            "offer an edit the mutation gate denies",
        )
        self.assertEqual(perms[self.normal_ann.pk], (True, True, True))
        self.assertFalse(
            self.structural_ann.user_can(self.owner, PermissionTypes.UPDATE)
        )

    def test_superuser_sees_structural_relationship_writes_via_breakglass(self):
        perms = self._relationship_perm_map(self.superuser)
        self.assertEqual(perms[self.structural_rel.pk], (True, True, True))
        self.assertEqual(perms[self.normal_rel.pk], (True, True, True))
        self.assertTrue(
            self.structural_rel.user_can(self.superuser, PermissionTypes.UPDATE)
        )

    def test_owner_with_crud_is_masked_on_structural_relationship(self):
        perms = self._relationship_perm_map(self.owner)
        self.assertEqual(
            perms[self.structural_rel.pk],
            (True, False, False),
            "relationship listing previously reported raw doc+corpus writes "
            "on structural rows — must be masked like annotations",
        )
        self.assertEqual(perms[self.normal_rel.pk], (True, True, True))
        self.assertFalse(
            self.structural_rel.user_can(self.owner, PermissionTypes.UPDATE)
        )
