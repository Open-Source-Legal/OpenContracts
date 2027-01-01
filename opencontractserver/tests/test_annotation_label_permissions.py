"""``my_permissions`` of an ``AnnotationLabel``.

Labels have no grant tables of their own. A label is changed by its creator, and read by
them, with every label set that it is in, and by everyone if it is public or built in.

``resolve_my_permissions`` has to work for a model without grant tables: "'AnnotationLabel'
object has no attribute 'annotationlabeluserobjectpermission_set'" was in the log once.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from config.graphql.annotation_types import _resolve_AnnotationLabelType_my_permissions
from opencontractserver.annotations.models import AnnotationLabel, LabelSet
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class _Ctx:
    """Mutable stand-in for ``info.context`` (the anon-id helper caches on it)."""

    def __init__(self, user):
        self.user = user


class _Info:
    def __init__(self, user):
        self.context = _Ctx(user)


class AnnotationLabelMyPermissionsTestCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="ll_owner", password="pw")
        self.collaborator = User.objects.create_user(
            username="ll_collab", password="pw"
        )
        self.stranger = User.objects.create_user(username="ll_stranger", password="pw")

        self.labelset = LabelSet.objects.create(
            title="LS", creator=self.owner, is_public=False
        )
        self.label = AnnotationLabel.objects.create(
            text="Important", creator=self.owner, is_public=False
        )
        self.labelset.annotation_labels.add(self.label)

        # The owner gets full CRUD on the labelset; the collaborator only READ.
        # (Guardian-backed models don't auto-grant the creator — grant explicitly.)
        set_permissions_for_obj_to_user(
            self.owner, self.labelset, [PermissionTypes.CRUD]
        )
        set_permissions_for_obj_to_user(
            self.collaborator, self.labelset, [PermissionTypes.READ]
        )

    def _perms(self, user, label=None):
        return set(
            _resolve_AnnotationLabelType_my_permissions(
                label or self.label, _Info(user)
            )
        )

    def test_creator_of_the_label_has_crud(self):
        perms = self._perms(self.owner)
        self.assertIn("read_annotationlabel", perms)
        self.assertIn("update_annotationlabel", perms)
        self.assertIn("create_annotationlabel", perms)
        self.assertIn("remove_annotationlabel", perms)
        # The names are those of the label, not of the set.
        self.assertFalse(any("labelset" in p for p in perms))

    def test_reader_of_the_label_set_reads_the_label(self):
        self.assertEqual(self._perms(self.collaborator), {"read_annotationlabel"})

    def test_stranger_gets_no_permissions(self):
        self.assertEqual(self._perms(self.stranger), set())

    def test_public_label_is_always_readable(self):
        public_label = AnnotationLabel.objects.create(
            text="Pub", creator=self.owner, is_public=True
        )
        # Not in any labelset, but public -> read for anyone.
        self.assertEqual(
            self._perms(self.stranger, label=public_label),
            {"read_annotationlabel"},
        )

    def test_builtin_readonly_label_is_readable(self):
        builtin = AnnotationLabel.objects.create(
            text="Builtin", creator=self.owner, is_public=False, read_only=True
        )
        self.assertIn("read_annotationlabel", self._perms(self.stranger, label=builtin))
