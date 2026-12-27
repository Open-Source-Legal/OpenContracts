"""Coverage-driving tests for ``config/graphql/core/permissions.py``.

The ported ``AnnotatePermissionsForReadMixin`` resolvers
(``resolve_my_permissions`` / ``resolve_object_shared_with`` /
``resolve_is_published``) and the shared ``get_anonymous_user_id`` cache carry
several defensive branches — cached-failure sentinels and frozen/immutable
``info.context`` fallbacks — that the rest of
the suite never happens to exercise because production requests always give
these functions a well-behaved, mutable context. This module targets those
branches directly.
"""

from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from walls.shortcuts import assign_perm

from config.graphql.core.permissions import (
    get_anonymous_user_id,
    resolve_is_published,
    resolve_my_permissions,
    resolve_object_shared_with,
)
from opencontractserver.annotations.models import Annotation, AnnotationLabel
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class _Ctx:
    """Mutable stand-in for ``info.context``."""

    def __init__(self, user):
        self.user = user


class _Info:
    def __init__(self, context):
        self.context = context


class _FrozenCtx:
    """Slotted context that raises ``AttributeError`` on any unknown attribute.

    Stands in for the "frozen/immutable context (some tests)" scenario the
    resolvers explicitly guard against when memoising onto ``info.context``.
    """

    __slots__ = ("user",)

    def __init__(self, user):
        self.user = user


class GetAnonymousUserIdCoverageTestCase(TestCase):
    """Edge branches of the per-request anonymous-user-id cache."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="ganon_user", password="pw")

    def test_a_request_asks_once_when_there_is_no_such_account(self):
        ctx = _Ctx(self.user)
        with mock.patch(
            "config.graphql.core.permissions.User.get_anonymous",
            side_effect=RuntimeError("no anonymous user configured"),
        ) as lookup:
            for _ in range(2):
                self.assertIsNone(get_anonymous_user_id(_Info(ctx)))
        lookup.assert_called_once()

    def test_broken_lookup_on_frozen_context_does_not_raise(self):
        ctx = _FrozenCtx(self.user)
        with mock.patch(
            "config.graphql.core.permissions.User.get_anonymous",
            side_effect=RuntimeError("no anonymous user configured"),
        ):
            result = get_anonymous_user_id(_Info(ctx))
        self.assertIsNone(result)

    def test_successful_lookup_on_frozen_context_still_returns_id(self):
        ctx = _FrozenCtx(self.user)
        result = get_anonymous_user_id(_Info(ctx))
        self.assertIsNotNone(result)
        self.assertEqual(result, User.get_anonymous().id)  # type: ignore[attr-defined]


class ResolveMyPermissionsCoverageTestCase(TestCase):
    """Branch coverage for ``resolve_my_permissions``."""

    def setUp(self) -> None:
        self.owner = User.objects.create_user(username="rmp_owner", password="pw")
        self.viewer = User.objects.create_user(username="rmp_viewer", password="pw")
        self.corpus = Corpus.objects.create(
            title="RMP Coverage Corpus",
            creator=self.owner,
            backend_lock=False,
            is_public=False,
        )
        set_permissions_for_obj_to_user(self.owner, self.corpus, [PermissionTypes.ALL])

    def test_anonymous_viewer_short_circuits_to_empty(self):
        anon = User.get_anonymous()  # type: ignore[attr-defined]
        result = resolve_my_permissions(self.corpus, _Info(_Ctx(anon)))
        self.assertEqual(result, [])

    def test_unprojected_annotation_uses_live_parent_permissions(self):
        doc = Document.objects.create(creator=self.owner, title="Shared document")
        doc, _, _ = self.corpus.add_document(document=doc, user=self.owner)
        row = Annotation.objects.create(
            document=doc, corpus=self.corpus, creator=self.owner
        )
        info = _Info(_Ctx(self.viewer))
        grant = set_permissions_for_obj_to_user
        grant(self.viewer, doc, [PermissionTypes.READ, PermissionTypes.UPDATE])
        grant(self.viewer, self.corpus, [PermissionTypes.READ, PermissionTypes.UPDATE])
        self.assertIn("update_annotation", resolve_my_permissions(row, info))
        grant(self.viewer, self.corpus, [PermissionTypes.READ])
        flags = resolve_my_permissions(row, info)
        self.assertIn("read_annotation", flags)
        self.assertNotIn("update_annotation", flags)

    def test_connection_policy_preserves_the_selected_subquery(self):
        from config.graphql.core.relay import visible_model_queryset

        other = Corpus.objects.create(title="Own", creator=self.viewer)
        info = _Info(_Ctx(self.viewer))
        candidates = Corpus.objects.filter(pk__in=[self.corpus.pk, other.pk])
        self.assertEqual(list(visible_model_queryset(candidates, info)), [other])
        self.assertFalse(
            visible_model_queryset(candidates.exclude(pk=other.pk), info).exists()
        )

    def test_shared_strawberry_fields_have_independent_resolvers(self):
        from config.graphql.core import permissions

        info = _Info(_Ctx(self.viewer))
        for factory, expected in (
            (permissions.my_permissions_field, []),
            (permissions.object_shared_with_field, []),
            (permissions.is_published_field, False),
        ):
            field = factory()
            self.assertIsNot(field, factory())
            self.assertEqual(
                field.base_resolver.wrapped_func(self.corpus, info), expected
            )

    def test_precomputed_optimizer_flags_map_to_full_permission_set(self):
        # An Annotation must belong to a document or a structural set.
        doc = Document.objects.create(creator=self.owner, title="RMP Coverage Doc")
        annotation = Annotation.objects.create(
            document=doc, creator=self.owner, raw_text="", page=0, json={}
        )
        for flag in (
            "_can_read",
            "_can_create",
            "_can_update",
            "_can_delete",
            "_can_comment",
            "_can_publish",
        ):
            setattr(annotation, flag, True)

        result = set(resolve_my_permissions(annotation, _Info(_Ctx(self.viewer))))
        self.assertEqual(
            result,
            {
                "read_annotation",
                "create_annotation",
                "update_annotation",
                "remove_annotation",
                "comment_annotation",
                "publish_annotation",
            },
        )

    def test_guardianless_model_delegates_to_creator_based_helper(self):
        label = AnnotationLabel.objects.create(
            text="Guardianless", creator=self.owner, is_public=False
        )
        result = set(resolve_my_permissions(label, _Info(_Ctx(self.owner))))
        self.assertEqual(
            result,
            {
                "create_annotationlabel",
                "read_annotationlabel",
                "update_annotationlabel",
                "remove_annotationlabel",
            },
        )

    def test_public_instance_grants_read_even_without_any_grant(self):
        self.corpus.is_public = True
        self.corpus.save(update_fields=["is_public"])
        result = resolve_my_permissions(self.corpus, _Info(_Ctx(self.viewer)))
        self.assertIn("read_corpus", result)

    def test_real_global_publish_permission_sets_publish_permission(self):
        # A blanket Django permission on the model, not a grant on the corpus.
        permission = Permission.objects.get(
            codename="publish_corpus",
            content_type=ContentType.objects.get_for_model(Corpus),
        )
        self.viewer.user_permissions.add(permission)
        result = resolve_my_permissions(self.corpus, _Info(_Ctx(self.viewer)))
        self.assertIn("publish_corpus", result)


class ResolveObjectSharedWithCoverageTestCase(TestCase):
    """Branch coverage for ``resolve_object_shared_with``."""

    def setUp(self) -> None:
        self.owner = User.objects.create_user(username="rosw_owner", password="pw")
        self.viewer = User.objects.create_user(username="rosw_viewer", password="pw")
        self.collaborator = User.objects.create_user(
            username="rosw_collab", password="pw"
        )
        self.corpus = Corpus.objects.create(
            title="ROSW Coverage Corpus",
            creator=self.owner,
            backend_lock=False,
            is_public=False,
        )
        corpus_ct = ContentType.objects.get_for_model(Corpus)
        self.read_perm = Permission.objects.get(
            content_type=corpus_ct, codename="read_corpus"
        )
        self.update_perm = Permission.objects.get(
            content_type=corpus_ct, codename="update_corpus"
        )

    def test_anonymous_viewer_short_circuits_to_empty(self):
        anon = User.get_anonymous()  # type: ignore[attr-defined]
        result = resolve_object_shared_with(self.corpus, _Info(_Ctx(anon)))
        self.assertEqual(result, [])

    def test_guardianless_model_returns_empty(self):
        label = AnnotationLabel.objects.create(
            text="NoGuardianTables", creator=self.owner
        )
        result = resolve_object_shared_with(label, _Info(_Ctx(self.viewer)))
        self.assertEqual(result, [])

    def test_reader_cannot_enumerate_shares(self):
        assign_perm(self.read_perm, self.viewer, self.corpus)
        assign_perm(self.read_perm, self.collaborator, self.corpus)
        self.assertEqual(
            resolve_object_shared_with(self.corpus, _Info(_Ctx(self.viewer))), []
        )

    def test_merges_multiple_grants_for_the_same_user(self):
        assign_perm(self.read_perm, self.collaborator, self.corpus)
        assign_perm(self.update_perm, self.collaborator, self.corpus)
        result = resolve_object_shared_with(self.corpus, _Info(_Ctx(self.owner)))

        self.assertEqual(len(result), 1)
        entry = result[0]
        self.assertEqual(entry["slug"], self.collaborator.slug)
        self.assertEqual(set(entry["permissions"]), {"read_corpus", "update_corpus"})

    def test_frozen_context_denies_unprivileged_viewer(self):
        ctx = _FrozenCtx(self.viewer)
        result = resolve_object_shared_with(self.corpus, _Info(ctx))
        self.assertEqual(result, [])


class ResolveIsPublishedCoverageTestCase(TestCase):
    """Branch coverage for ``resolve_is_published``."""

    def setUp(self) -> None:
        from django.conf import settings

        self.public_group_name = settings.DEFAULT_PERMISSIONS_GROUP
        self.owner = User.objects.create_user(username="rip_owner", password="pw")
        self.corpus = Corpus.objects.create(
            title="RIP Coverage Corpus",
            creator=self.owner,
            backend_lock=False,
            is_public=False,
        )

    def test_true_when_shared_with_the_public_permissions_group(self):
        group, _ = Group.objects.get_or_create(name=self.public_group_name)
        assign_perm("read_corpus", group, self.corpus)
        self.assertTrue(resolve_is_published(self.corpus, _Info(_Ctx(self.owner))))

    def test_false_without_the_public_permissions_group(self):
        self.assertFalse(resolve_is_published(self.corpus, _Info(_Ctx(self.owner))))
