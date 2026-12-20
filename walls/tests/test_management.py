"""Configuration, anonymous user bootstrap, maintenance commands, migration."""

import importlib
import sys
from io import StringIO
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings

from walls import __version__, checks, get_version, guardian_alias
from walls.conf import settings as walls_settings
from walls.management import create_anonymous_user
from walls.models import (
    GroupObjectPermission,
    UserObjectPermission,
    UserObjectPermissionBase,
)
from walls.shortcuts import assign_perm
from walls.testapp.models import Memo, Note, Tag
from walls.tests.base import WallsTestCase, package_defaults
from walls.utils import (
    clean_orphan_obj_perms,
    get_anonymous_user,
    get_obj_perm_model_by_conf,
)

import_guardian = importlib.import_module(
    "walls.migrations.0002_import_guardian_permissions"
).import_guardian_permissions


@package_defaults
class SettingsTests(TestCase):
    def test_walls_settings_win_over_guardian_ones(self):
        self.assertFalse(walls_settings.RENDER_403)
        with override_settings(GUARDIAN_RENDER_403=True):
            self.assertTrue(walls_settings.RENDER_403)
            with override_settings(WALLS_RENDER_403=False):
                self.assertFalse(walls_settings.RENDER_403)

    def test_guardian_dotted_paths_are_translated(self):
        with override_settings(
            GUARDIAN_USER_OBJ_PERMS_MODEL="guardian.UserObjectPermission",
            GUARDIAN_GET_CONTENT_TYPE="guardian.ctypes.get_default_content_type",
        ):
            self.assertEqual(
                walls_settings.USER_OBJ_PERMS_MODEL, "walls.UserObjectPermission"
            )
            self.assertIs(
                get_obj_perm_model_by_conf("USER_OBJ_PERMS_MODEL"), UserObjectPermission
            )
            self.assertEqual(
                walls_settings.GET_CONTENT_TYPE, "walls.ctypes.get_default_content_type"
            )

    def test_invalid_configuration_is_reported(self):
        with override_settings(WALLS_RENDER_403=True, WALLS_RAISE_403=True):
            with self.assertRaises(ImproperlyConfigured):
                walls_settings.check_configuration()
        with override_settings(WALLS_RENDER_404=True, WALLS_RAISE_404=True):
            with self.assertRaises(ImproperlyConfigured):
                walls_settings.check_configuration()
        with override_settings(GUARDIAN_MONKEY_PATCH=True):
            with self.assertRaises(ImproperlyConfigured):
                walls_settings.check_configuration()
        with override_settings(WALLS_MONKEY_PATCH_USER="yes"):
            with self.assertRaises(ImproperlyConfigured):
                walls_settings.MONKEY_PATCH_USER
        for setting in ("WALLS_USER_OBJ_PERMS_MODEL",):
            with override_settings(**{setting: "nonsense"}):
                with self.assertRaises(ImproperlyConfigured):
                    get_obj_perm_model_by_conf("USER_OBJ_PERMS_MODEL")
            with override_settings(**{setting: "walls.Missing"}):
                with self.assertRaises(ImproperlyConfigured):
                    get_obj_perm_model_by_conf("USER_OBJ_PERMS_MODEL")
        with self.assertRaises(AttributeError):
            walls_settings.NOT_A_SETTING
        self.assertIn("ENFORCE_WALLS", dir(walls_settings))
        self.assertEqual(get_version(), __version__)

    def test_custom_content_type_function(self):
        with override_settings(
            WALLS_GET_CONTENT_TYPE="walls.tests.test_management.memo_as_tag"
        ):
            memo = Memo.objects.create(title="Draft")
            user = get_user_model().objects.create_user(username="walls-ctype")
            row = assign_perm("change_tag", user, memo)
            self.assertEqual(row.content_type, ContentType.objects.get_for_model(Tag))
            self.assertEqual(row.object_pk, str(memo.pk))

    def test_system_checks(self):
        self.assertEqual(checks.check_settings(None), [])
        with override_settings(
            AUTHENTICATION_BACKENDS=["django.contrib.auth.backends.ModelBackend"]
        ):
            self.assertEqual(
                [issue.id for issue in checks.check_settings(None)], ["walls.W001"]
            )
        # Patched rather than overridden: a real override would make Django
        # try to import the (uninstalled) guardian app.
        with mock.patch.object(
            checks.settings,
            "INSTALLED_APPS",
            [*checks.settings.INSTALLED_APPS, "guardian"],
        ):
            self.assertEqual(
                [issue.id for issue in checks.check_settings(None)], ["walls.W002"]
            )


def memo_as_tag(obj):
    return ContentType.objects.get_for_model(Tag)


@package_defaults
class AnonymousUserTests(TestCase):
    def test_anonymous_user_row_is_created_after_migrate(self):
        User = get_user_model()
        name = walls_settings.ANONYMOUS_USER_NAME
        self.assertEqual(getattr(get_anonymous_user(), User.USERNAME_FIELD), name)
        User.objects.filter(**{User.USERNAME_FIELD: name}).delete()
        create_anonymous_user(apps.get_app_config("walls"), using="default")
        create_anonymous_user(
            apps.get_app_config("walls"), using="default"
        )  # idempotent
        self.assertEqual(User.objects.filter(**{User.USERNAME_FIELD: name}).count(), 1)
        self.assertFalse(get_anonymous_user().has_usable_password())

    def test_lookup_can_be_cached(self):
        cache.clear()
        with override_settings(WALLS_ANONYMOUS_USER_CACHE_TTL=60):
            first = get_anonymous_user()
            with self.assertNumQueries(0):
                self.assertEqual(get_anonymous_user(), first)
        with override_settings(WALLS_ANONYMOUS_USER_CACHE_TTL=-1):
            with self.assertNumQueries(0):
                get_anonymous_user()
        cache.clear()
        with self.assertNumQueries(1):
            get_anonymous_user()


class OrphanCleanupTests(WallsTestCase):
    def setUp(self):
        super().setUp()
        self.notes = [Note.objects.create(text=f"n{i}") for i in range(6)]
        for note in self.notes:
            assign_perm("view_note", self.associate, note)
            assign_perm("change_note", self.team, note)
        assign_perm("view_tag", self.associate, self.tag)

    def orphan(self, *indexes):
        for index in indexes:
            Note.objects.filter(pk=self.notes[index].pk).delete()

    def test_only_rows_without_a_target_are_removed(self):
        self.orphan(0, 3)
        self.assertEqual(clean_orphan_obj_perms(), 4)
        self.assertEqual(UserObjectPermission.objects.count(), 5)
        self.assertEqual(GroupObjectPermission.objects.count(), 4)
        self.assertEqual(clean_orphan_obj_perms(), 0)

    def test_existence_is_checked_per_batch_not_per_row(self):
        self.orphan(1)
        ContentType.objects.get_for_model(Note)
        ContentType.objects.get_for_model(Tag)
        with self.assertNumQueries(10):
            # user table: count, page, 2 existence checks (notes, tags), delete,
            # empty page; group table: page, existence check, delete, empty page.
            clean_orphan_obj_perms()

    def test_rows_of_a_removed_model_are_orphans(self):
        gone = ContentType.objects.create(app_label="walls_testapp", model="retired")
        UserObjectPermission.objects.filter(object_pk=str(self.notes[0].pk)).update(
            content_type=gone
        )
        UserObjectPermission.objects.filter(object_pk=str(self.notes[1].pk)).update(
            object_pk="not-a-uuid"
        )
        self.assertEqual(clean_orphan_obj_perms(), 2)

    def test_batches_limits_and_resume_hint(self):
        self.orphan(0, 2, 5)
        with self.assertLogs("walls.utils", "INFO") as logs:
            removed = clean_orphan_obj_perms(batch_size=2, max_batches=1)
        self.assertEqual(removed, 1)
        self.assertIn("skip_batches=0", logs.output[-1])

        total = removed
        skip = 0
        for _ in range(20):
            with self.assertLogs("walls.utils", "INFO") as logs:
                total += clean_orphan_obj_perms(
                    batch_size=2, max_batches=1, skip_batches=skip
                )
            skip = int(
                logs.output[-1].split("skip_batches=")[1].split(",")[0].rstrip(")")
            )
        self.assertEqual(total, 6)
        self.assertEqual(clean_orphan_obj_perms(batch_size=3), 0)

    def test_time_limit_and_command(self):
        self.orphan(0)
        self.assertEqual(clean_orphan_obj_perms(max_duration_secs=0), 0)
        out = StringIO()
        call_command(
            "clean_orphan_obj_perms",
            batch_size=100,
            max_batches=5,
            max_duration_secs=60,
            stdout=out,
        )
        self.assertIn("Removed 2 object permission entries", out.getvalue())
        call_command("clean_orphan_obj_perms", skip_batches=1, verbosity=0, stdout=out)


class GuardianImportTests(WallsTestCase):
    """Migration 0002 and the cleanup command, against real guardian tables."""

    TABLES = {
        "guardian_userobjectpermission": "user_id",
        "guardian_groupobjectpermission": "group_id",
    }

    def setUp(self):
        super().setUp()
        with connection.cursor() as cursor:
            for table, principal in self.TABLES.items():
                cursor.execute(
                    f"CREATE TABLE {table} (id integer PRIMARY KEY, "
                    f"object_pk varchar(255) NOT NULL, content_type_id integer NOT NULL, "
                    f"permission_id integer NOT NULL, {principal} integer NOT NULL)"
                )
        self.addCleanup(self.drop_tables)

    def drop_tables(self):
        with connection.cursor() as cursor:
            for table in self.TABLES:
                cursor.execute(f"DROP TABLE IF EXISTS {table}")

    def insert(self, table, principal_id, codename, obj, pk):
        from django.contrib.auth.models import Permission

        ctype = ContentType.objects.get_for_model(obj)
        permission = Permission.objects.get(content_type=ctype, codename=codename)
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {table} VALUES (%s, %s, %s, %s, %s)",
                [pk, str(obj.pk), ctype.pk, permission.pk, principal_id],
            )

    def test_rows_are_copied_once_and_existing_grants_are_kept(self):
        self.insert(
            "guardian_userobjectpermission",
            self.associate.pk,
            "view_note",
            self.acme_note,
            1,
        )
        self.insert(
            "guardian_userobjectpermission", self.associate.pk, "view_tag", self.tag, 2
        )
        self.insert(
            "guardian_groupobjectpermission",
            self.team.pk,
            "change_note",
            self.acme_note,
            1,
        )
        assign_perm("view_tag", self.associate, self.tag)  # already present in Walls

        class Editor:
            pass

        editor = Editor()
        editor.connection = connection
        import_guardian(apps, editor)
        import_guardian(apps, editor)  # running twice must not duplicate anything

        self.assertEqual(UserObjectPermission.objects.count(), 2)
        self.assertEqual(GroupObjectPermission.objects.count(), 1)
        self.assertTrue(
            self.associate.has_perm("walls_testapp.view_note", self.acme_note)
        )
        self.assertTrue(
            self.partner.has_perm("walls_testapp.change_note", self.acme_note)
        )

    def test_cleanup_command_reports_then_drops(self):
        self.insert(
            "guardian_userobjectpermission",
            self.associate.pk,
            "view_note",
            self.acme_note,
            1,
        )
        ContentType.objects.create(app_label="guardian", model="userobjectpermission")
        out = StringIO()
        call_command("walls_drop_guardian_tables", stdout=out)
        self.assertIn("guardian_userobjectpermission: 1 rows", out.getvalue())
        self.assertIn("Nothing was changed", out.getvalue())
        self.assertIn(
            "guardian_userobjectpermission", connection.introspection.table_names()
        )

        call_command("walls_drop_guardian_tables", yes=True, stdout=out)
        tables = connection.introspection.table_names()
        self.assertNotIn("guardian_userobjectpermission", tables)
        self.assertNotIn("guardian_groupobjectpermission", tables)
        self.assertFalse(ContentType.objects.filter(app_label="guardian").exists())
        call_command("walls_drop_guardian_tables", stdout=out)
        self.assertIn("No django-guardian tables found", out.getvalue())

    def test_cleanup_command_refuses_while_guardian_is_installed(self):
        with mock.patch.object(apps, "is_installed", return_value=True):
            with self.assertRaises(CommandError):
                call_command("walls_drop_guardian_tables")


@package_defaults
class GuardianAliasTests(TestCase):
    def tearDown(self):
        guardian_alias.uninstall()

    def test_guardian_imports_resolve_to_walls(self):
        try:
            guardian_alias.install()
        except RuntimeError:
            self.skipTest("django-guardian itself is importable here")
        guardian_alias.install()  # idempotent
        import guardian
        from guardian.conf import settings as guardian_settings
        from guardian.models import UserObjectPermissionBase as via_guardian
        from guardian.shortcuts import assign_perm as guardian_assign_perm

        self.assertIs(guardian, sys.modules["walls"])
        self.assertIs(guardian_assign_perm, assign_perm)
        self.assertIs(via_guardian, UserObjectPermissionBase)
        self.assertIs(guardian_settings, walls_settings)
        with self.assertRaises(ImportError):
            importlib.import_module("guardian.no_such_module")
        guardian_alias.uninstall()
        self.assertNotIn("guardian.shortcuts", sys.modules)

    def test_install_refuses_when_the_real_package_is_present(self):
        with mock.patch("importlib.util.find_spec", return_value=object()):
            with mock.patch.dict(sys.modules):
                sys.modules.pop("guardian", None)
                with self.assertRaises(RuntimeError):
                    guardian_alias.install()
