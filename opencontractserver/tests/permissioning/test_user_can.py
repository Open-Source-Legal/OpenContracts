"""``user_can`` and what it asks: every kind of user, and every action."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase

from opencontractserver.corpuses.models import Corpus
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class DefaultUserCanCoverageTestCase(TestCase):
    """Direct coverage for the centralized ``has_own_rights`` body.

    Pins each permission-type branch (CREATE/UPDATE/EDIT/DELETE/COMMENT/
    PUBLISH/PERMISSION/CRUD/ALL) and each user-resolution path
    (None / AnonymousUser / int id / str id / unknown id / unauthenticated
    test-double) so refactors of the dispatch table don't silently regress
    a branch.
    """

    def setUp(self):
        self.creator = User.objects.create_user(
            username="duc_creator", email="duc_c@test.test", password="x"
        )
        self.grantee = User.objects.create_user(
            username="duc_grantee", email="duc_g@test.test", password="x"
        )
        # Non-public so the public-READ short-circuit doesn't mask the
        # branches we want to exercise.
        self.corpus = Corpus.objects.create(
            title="duc", creator=self.creator, is_public=False
        )

    def _call(self, user, permission, **kwargs):
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        return has_own_rights(user, self.corpus, permission, **kwargs)

    def test_none_user_returns_false(self):
        self.assertFalse(self._call(None, PermissionTypes.READ))

    def test_anonymous_user_public_read(self):
        public = Corpus.objects.create(
            title="public_duc", creator=self.creator, is_public=True
        )
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        self.assertTrue(has_own_rights(AnonymousUser(), public, PermissionTypes.READ))
        # Anonymous + non-READ on public → still False
        self.assertFalse(
            has_own_rights(AnonymousUser(), public, PermissionTypes.UPDATE)
        )
        # Anonymous + READ on private → False
        self.assertFalse(self._call(AnonymousUser(), PermissionTypes.READ))

    def test_user_resolved_from_int_id(self):
        """Passing the user's integer id resolves to the User instance."""
        self.assertTrue(self._call(self.creator.id, PermissionTypes.READ))

    def test_user_resolved_from_str_id(self):
        """Passing the user's id as a string still resolves correctly."""
        self.assertTrue(self._call(str(self.creator.id), PermissionTypes.READ))

    def test_unknown_user_id_returns_false(self):
        # Pick an id we know doesn't exist
        last = User.objects.order_by("-id").first()
        assert last is not None
        bogus_id = last.id + 9999
        self.assertFalse(self._call(bogus_id, PermissionTypes.READ))

    def test_unauthenticated_double_treats_public_read_only(self):
        """Custom user-like with ``is_authenticated=False`` still routes the
        public-READ short-circuit (long-tail defensive branch).
        """

        class _FakeUnauthUser:
            id = 999_999
            is_authenticated = False
            is_superuser = False
            is_anonymous = False

        public = Corpus.objects.create(
            title="public_for_double", creator=self.creator, is_public=True
        )
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        self.assertTrue(
            has_own_rights(
                _FakeUnauthUser(),  # type: ignore[arg-type]
                public,
                PermissionTypes.READ,
            )
        )
        self.assertFalse(
            has_own_rights(
                _FakeUnauthUser(),  # type: ignore[arg-type]
                public,
                PermissionTypes.UPDATE,
            )
        )
        # Non-public + double → False
        self.assertFalse(self._call(_FakeUnauthUser(), PermissionTypes.READ))

    def test_superuser_computed_like_normal_user(self):
        """There is no superuser short-circuit anymore: ``has_own_rights``
        computes a superuser exactly like a normal authenticated user.

        - On a private object it owns no grants for (``self.corpus`` belongs to
          ``self.creator``), every permission is denied — the superuser is a
          stranger.
        - On a public corpus it gets READ (and only READ).
        - On a corpus it created it gets the full creator surface.
        """
        admin = User.objects.create_superuser(
            username="duc_admin", email="duc_a@test.test", password="x"
        )

        # Private stranger object → denied on every permission.
        for perm in (
            PermissionTypes.READ,
            PermissionTypes.CREATE,
            PermissionTypes.UPDATE,
            PermissionTypes.EDIT,
            PermissionTypes.DELETE,
            PermissionTypes.COMMENT,
            PermissionTypes.PUBLISH,
            PermissionTypes.PERMISSION,
            PermissionTypes.CRUD,
            PermissionTypes.ALL,
        ):
            self.assertFalse(
                self._call(admin, perm),
                f"no-grant superuser must be denied {perm} on a stranger object",
            )

        # Public corpus → READ only, like any normal user.
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        public = Corpus.objects.create(
            title="public_admin", creator=self.creator, is_public=True
        )
        self.assertTrue(has_own_rights(admin, public, PermissionTypes.READ))
        self.assertFalse(has_own_rights(admin, public, PermissionTypes.UPDATE))

        # Corpus the superuser created → full creator surface, via normal path.
        own = Corpus.objects.create(title="admin_own", creator=admin, is_public=False)
        for perm in (
            PermissionTypes.READ,
            PermissionTypes.UPDATE,
            PermissionTypes.DELETE,
            PermissionTypes.CRUD,
            PermissionTypes.ALL,
        ):
            self.assertTrue(
                has_own_rights(admin, own, perm),
                f"creator-superuser denied {perm} on its own corpus",
            )

    def test_each_individual_permission_branch(self):
        """Each non-compound permission codename is dispatched correctly."""
        # Grant the full surface so every individual branch returns True.
        set_permissions_for_obj_to_user(
            self.grantee,
            self.corpus,
            [
                PermissionTypes.CREATE,
                PermissionTypes.READ,
                PermissionTypes.UPDATE,
                PermissionTypes.DELETE,
                PermissionTypes.COMMENT,
                PermissionTypes.PUBLISH,
                PermissionTypes.PERMISSION,
            ],
        )
        # Re-fetch to drop the per-instance cache populated by setUp,
        # ensuring the cold path is exercised at least once.
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        for perm in (
            PermissionTypes.CREATE,
            PermissionTypes.READ,
            PermissionTypes.UPDATE,
            PermissionTypes.EDIT,  # alias for UPDATE
            PermissionTypes.DELETE,
            PermissionTypes.COMMENT,
            PermissionTypes.PUBLISH,
            PermissionTypes.PERMISSION,
        ):
            self.assertTrue(
                has_own_rights(self.grantee, corpus, perm),
                f"{perm} unexpectedly False",
            )

    def test_crud_requires_all_four_base_perms(self):
        # Only READ granted → CRUD must be False.
        set_permissions_for_obj_to_user(
            self.grantee, self.corpus, [PermissionTypes.READ]
        )
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        self.assertFalse(has_own_rights(self.grantee, corpus, PermissionTypes.CRUD))

        # Grant the missing three → CRUD now passes.
        set_permissions_for_obj_to_user(
            self.grantee,
            self.corpus,
            [
                PermissionTypes.CREATE,
                PermissionTypes.READ,
                PermissionTypes.UPDATE,
                PermissionTypes.DELETE,
            ],
        )
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        self.assertTrue(has_own_rights(self.grantee, corpus, PermissionTypes.CRUD))

    def test_all_requires_seven_perms(self):
        # CRUD-only grant is insufficient for ALL.
        set_permissions_for_obj_to_user(
            self.grantee,
            self.corpus,
            [
                PermissionTypes.CREATE,
                PermissionTypes.READ,
                PermissionTypes.UPDATE,
                PermissionTypes.DELETE,
            ],
        )
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        self.assertFalse(has_own_rights(self.grantee, corpus, PermissionTypes.ALL))

        # Add the remaining COMMENT/PUBLISH/PERMISSION grants.
        set_permissions_for_obj_to_user(
            self.grantee,
            self.corpus,
            [
                PermissionTypes.CREATE,
                PermissionTypes.READ,
                PermissionTypes.UPDATE,
                PermissionTypes.DELETE,
                PermissionTypes.COMMENT,
                PermissionTypes.PUBLISH,
                PermissionTypes.PERMISSION,
            ],
        )
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        self.assertTrue(has_own_rights(self.grantee, corpus, PermissionTypes.ALL))

    def test_crud_satisfied_by_public_read_plus_explicit_writes(self):
        """The is_public READ fold-in keeps CRUD passable when a user has
        only the C/U/D explicit grants on a public corpus (no explicit READ
        is needed because is_public synthesises it).
        """
        public = Corpus.objects.create(
            title="public_crud", creator=self.creator, is_public=True
        )
        set_permissions_for_obj_to_user(
            self.grantee,
            public,
            [
                PermissionTypes.CREATE,
                PermissionTypes.UPDATE,
                PermissionTypes.DELETE,
            ],
        )
        public = Corpus.objects.get(pk=public.pk)
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        self.assertTrue(has_own_rights(self.grantee, public, PermissionTypes.CRUD))

    def test_creator_passes_compound_perms_without_explicit_grants(self):
        """Creator short-circuit applies BEFORE the compound CRUD/ALL check."""
        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        self.assertTrue(has_own_rights(self.creator, self.corpus, PermissionTypes.CRUD))
        self.assertTrue(has_own_rights(self.creator, self.corpus, PermissionTypes.ALL))

    def test_unknown_permission_returns_false(self):
        """An unhandled PermissionTypes value falls through to the final
        ``return False`` — protects against a future enum value silently
        granting access.
        """

        # Inject a sentinel that isn't in the dispatch table.
        class _Sentinel:
            value = "made_up_permission"

        from opencontractserver.shared.services.authorization.standard import (
            has_own_rights,
        )

        set_permissions_for_obj_to_user(
            self.grantee, self.corpus, [PermissionTypes.READ]
        )
        corpus = Corpus.objects.get(pk=self.corpus.pk)
        self.assertFalse(
            has_own_rights(
                self.grantee,
                corpus,
                _Sentinel(),  # type: ignore[arg-type]
            )
        )


class FolderCRUDServiceGateTestCase(TestCase):
    """Smoke coverage for the ``FolderCRUDService`` permission gates."""

    def setUp(self):
        self.creator = User.objects.create_user(
            username="fs_creator", email="fs_c@test.test", password="x"
        )
        self.outsider = User.objects.create_user(
            username="fs_outsider", email="fs_o@test.test", password="x"
        )
        self.corpus = Corpus.objects.create(
            title="fs", creator=self.creator, is_public=False
        )

    def test_get_visible_folders_denies_outsider(self):
        from opencontractserver.corpuses.services import FolderCRUDService

        # Permission-denied path returns an empty QuerySet (NOT raise) so
        # GraphQL resolvers can serialize cleanly. Exercise the branch.
        result = FolderCRUDService.get_visible_folders(self.outsider, self.corpus.id)
        self.assertEqual(list(result), [])

    def test_get_visible_folders_allows_creator(self):
        from opencontractserver.corpuses.services import FolderCRUDService

        # Creator can list folders — returned queryset is permitted but
        # may be empty when no folder rows exist; .list() materialises
        # without raising.
        result = FolderCRUDService.get_visible_folders(self.creator, self.corpus.id)
        # Either a list or a queryset; both are acceptable — just exercise
        # the success-path return.
        self.assertIsNotNone(result)
