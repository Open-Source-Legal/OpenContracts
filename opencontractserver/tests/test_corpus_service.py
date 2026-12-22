"""Tests for ``CorpusService`` — Corpus-row CRUD service (issue #1716, Phase 2B).

``CorpusService`` owns the write surface of the ``Corpus`` row: deletion,
visibility changes, markdown-description versioning, the create-time
creator-permission grant, and the update-time embedder guard. These tests
exercise each method directly (the GraphQL mutation contract is covered by the
existing corpus-mutation tests).
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.test import TestCase

from opencontractserver.constants.discovery import MAX_AMBIGUOUS_CORPUSES_LISTED
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.corpuses.services.corpus_service import AmbiguousCorpusSlug
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class TestCorpusServiceUpdateDescription(TestCase):
    """``CorpusService.update_description`` — creator-only, versioned."""

    def setUp(self):
        self.creator = User.objects.create_user(
            username="cs_desc_creator", email="cs_desc_creator@test.com"
        )
        self.other = User.objects.create_user(
            username="cs_desc_other", email="cs_desc_other@test.com"
        )
        self.corpus = Corpus.objects.create(
            title="Desc Corpus", creator=self.creator, is_public=False
        )

    def test_creator_updates_description_creates_revision(self):
        """Post-canonical-CAML refactor (Task 8), update_description returns
        the new Readme.CAML ``Document`` head rather than a
        ``CorpusDescriptionRevision`` row — same write semantics, new
        return shape."""
        from opencontractserver.constants.document_processing import (
            CAML_ARTICLE_TITLE,
            MARKDOWN_MIME_TYPE,
        )

        result = CorpusService.update_description(
            self.creator, self.corpus, "# New description"
        )
        self.assertTrue(result.ok)
        assert result.value is not None
        self.assertEqual(result.value.title, CAML_ARTICLE_TITLE)
        self.assertEqual(result.value.file_type, MARKDOWN_MIME_TYPE)

    def test_unchanged_content_returns_success_with_no_revision(self):
        # Identical to the (empty) current description — no revision created.
        result = CorpusService.update_description(self.creator, self.corpus, "")
        self.assertTrue(result.ok)
        self.assertIsNone(result.value)

    def test_non_creator_is_denied(self):
        result = CorpusService.update_description(self.other, self.corpus, "# Hijack")
        self.assertFalse(result.ok)
        self.assertIn("permission", result.error.lower())


class TestCorpusServiceDeleteCorpus(TestCase):
    """``CorpusService.delete_corpus`` — personal / lock / permission gates.

    Corpora here are created via ``Corpus.objects.create()`` rather than
    ``CreateCorpusMutation``, so no guardian object permissions are granted.
    The creator still clears ``require_permission(..., DELETE)`` via the
    creator short-circuit in ``_default_user_can`` (``creator_id == user.id``
    → True); the ``test_non_owner_without_permission_is_denied`` case proves
    a *non*-creator without an explicit grant is correctly denied, so the
    creator paths are not passing vacuously.
    """

    def setUp(self):
        self.creator = User.objects.create_user(
            username="cs_del_creator", email="cs_del_creator@test.com"
        )
        self.other = User.objects.create_user(
            username="cs_del_other", email="cs_del_other@test.com"
        )

    def _make_corpus(self, **kwargs):
        defaults = {
            "title": "Del Corpus",
            "creator": self.creator,
            "is_public": False,
        }
        defaults.update(kwargs)
        return Corpus.objects.create(**defaults)

    def test_creator_can_delete(self):
        corpus = self._make_corpus()
        pk = corpus.pk
        result = CorpusService.delete_corpus(self.creator, corpus)
        self.assertTrue(result.ok)
        self.assertFalse(Corpus.objects.filter(pk=pk).exists())

    def test_personal_corpus_cannot_be_deleted(self):
        # Every user gets exactly one personal corpus auto-created on signup
        # (the ``one_personal_corpus_per_user`` constraint forbids a second).
        corpus = Corpus.objects.get(creator=self.creator, is_personal=True)
        result = CorpusService.delete_corpus(self.creator, corpus)
        self.assertFalse(result.ok)
        self.assertIn("personal", result.error.lower())
        self.assertTrue(Corpus.objects.filter(pk=corpus.pk).exists())

    def test_corpus_locked_by_another_user_cannot_be_deleted(self):
        corpus = self._make_corpus(user_lock=self.other)
        result = CorpusService.delete_corpus(self.creator, corpus)
        self.assertFalse(result.ok)
        self.assertIn("locked", result.error.lower())
        self.assertTrue(Corpus.objects.filter(pk=corpus.pk).exists())

    def test_non_owner_without_permission_is_denied(self):
        corpus = self._make_corpus()
        result = CorpusService.delete_corpus(self.other, corpus)
        self.assertFalse(result.ok)
        self.assertTrue(Corpus.objects.filter(pk=corpus.pk).exists())


class TestCorpusServiceSetVisibility(TestCase):
    """``CorpusService.set_visibility`` — PERMISSION-gated visibility change.

    As in ``TestCorpusServiceDeleteCorpus``, the corpus is created directly
    (no guardian grants). The creator clears ``require_permission(...,
    PERMISSION)`` via the creator short-circuit in ``_default_user_can``;
    ``test_user_without_permission_is_denied`` proves a non-creator without
    an explicit grant is denied, so the creator paths are not vacuous.
    """

    def setUp(self):
        self.creator = User.objects.create_user(
            username="cs_vis_creator", email="cs_vis_creator@test.com"
        )
        self.other = User.objects.create_user(
            username="cs_vis_other", email="cs_vis_other@test.com"
        )
        self.corpus = Corpus.objects.create(
            title="Vis Corpus", creator=self.creator, is_public=False
        )

    def test_make_public_dispatches_cascade_task(self):
        # ``set_visibility`` defers the cascade to ``transaction.on_commit``
        # so it can't fire against an uncommitted (or rolled-back)
        # transaction. Under ``TestCase`` the surrounding transaction never
        # commits, so we wrap the call in ``captureOnCommitCallbacks`` to
        # run the deferred callback synchronously inside the assertion
        # scope. See ``CorpusService.set_visibility``.
        with patch(
            "opencontractserver.tasks.permissioning_tasks.make_corpus_public_task"
        ) as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                result = CorpusService.set_visibility(self.creator, self.corpus, True)
        self.assertTrue(result.ok)
        mock_task.si.assert_called_once_with(corpus_id=self.corpus.pk)

    def test_make_public_task_not_dispatched_on_rollback(self):
        """The cascade must not fire when the enclosing transaction aborts.

        This is the security/robustness motivation for the
        ``transaction.on_commit`` wrapper: a rolled-back ``set_visibility``
        call cannot leave a cascade in flight that would publicise child
        objects of a corpus whose own ``is_public`` flag never persisted.
        Without the wrapper the inline ``apply_async`` fires before the
        rollback can take effect — this test would fail against the
        pre-fix code.
        """
        with patch(
            "opencontractserver.tasks.permissioning_tasks.make_corpus_public_task"
        ) as mock_task:
            try:
                with transaction.atomic():
                    CorpusService.set_visibility(self.creator, self.corpus, True)
                    raise RuntimeError("force rollback")
            except RuntimeError:
                pass
        mock_task.si.assert_not_called()

    def test_make_private_updates_flag(self):
        self.corpus.is_public = True
        self.corpus.save(update_fields=["is_public"])
        result = CorpusService.set_visibility(self.creator, self.corpus, False)
        self.assertTrue(result.ok)
        self.corpus.refresh_from_db()
        self.assertFalse(self.corpus.is_public)

    def test_no_op_when_already_at_target_visibility(self):
        result = CorpusService.set_visibility(self.creator, self.corpus, False)
        self.assertTrue(result.ok)
        assert result.value is not None
        self.assertIn("already", result.value.lower())

    def test_user_without_permission_is_denied(self):
        result = CorpusService.set_visibility(self.other, self.corpus, True)
        self.assertFalse(result.ok)
        self.corpus.refresh_from_db()
        self.assertFalse(self.corpus.is_public)


class TestCorpusServiceEmbedderGuard(TestCase):
    """``CorpusService.assert_embedder_change_allowed`` — issue #437 guard."""

    def setUp(self):
        self.creator = User.objects.create_user(
            username="cs_emb_creator", email="cs_emb_creator@test.com"
        )
        self.corpus = Corpus.objects.create(
            title="Embedder Corpus",
            creator=self.creator,
            preferred_embedder="embedder.A",
        )

    def test_same_embedder_is_allowed(self):
        self.assertEqual(
            CorpusService.assert_embedder_change_allowed(self.corpus, "embedder.A"),
            "",
        )

    def test_different_embedder_allowed_when_corpus_empty(self):
        with patch.object(Corpus, "has_documents", return_value=False):
            self.assertEqual(
                CorpusService.assert_embedder_change_allowed(self.corpus, "embedder.B"),
                "",
            )

    def test_different_embedder_blocked_when_corpus_has_documents(self):
        with patch.object(Corpus, "has_documents", return_value=True):
            error = CorpusService.assert_embedder_change_allowed(
                self.corpus, "embedder.B"
            )
        self.assertIn("reEmbedCorpus", error)


class TestCorpusServiceGrantCreatorPermissions(TestCase):
    """``CorpusService.grant_creator_permissions`` — CRUD + PUBLISH + PERMISSION."""

    def test_grants_full_management_rights(self):
        owner = User.objects.create_user(
            username="cs_grant_owner", email="cs_grant_owner@test.com"
        )
        # Grant to a non-owner so the assertions exercise the explicit grant
        # rather than the creator's implicit full access.
        grantee = User.objects.create_user(
            username="cs_grant_grantee", email="cs_grant_grantee@test.com"
        )
        corpus = Corpus.objects.create(title="Grant Corpus", creator=owner)

        self.assertFalse(corpus.user_can(grantee, PermissionTypes.PERMISSION))

        CorpusService.grant_creator_permissions(grantee, corpus)

        for perm in (
            PermissionTypes.CRUD,
            PermissionTypes.PUBLISH,
            PermissionTypes.PERMISSION,
        ):
            self.assertTrue(corpus.user_can(grantee, perm))


class TestCorpusServiceGetVisibleBySlug(TestCase):
    """``CorpusService.get_visible_by_slug`` when several creators use one slug."""

    slug = "Private-room"

    def setUp(self):
        self.olivia, self.alice, self.zed = (
            User.objects.create_user(username=slug, slug=slug)
            for slug in ("Olivia", "Alice", "Zed")
        )
        self.private = self.create_room(self.olivia)
        self.public = self.create_room(self.zed, is_public=True)
        self.assertEqual((self.private.slug, self.public.slug), (self.slug,) * 2)
        set_permissions_for_obj_to_user(
            self.alice, self.private, [PermissionTypes.READ]
        )

    @staticmethod
    def create_room(creator, **kwargs) -> Corpus:
        return Corpus.objects.create(title="Private room", creator=creator, **kwargs)

    def find(self, user, creator_slug=None) -> Corpus:
        return CorpusService.get_visible_by_slug(user, self.slug, creator_slug)

    def test_creator_slug_selects_the_corpus(self):
        self.assertEqual(self.find(self.alice, "Olivia"), self.private)
        self.assertEqual(self.find(self.alice, "Zed"), self.public)
        self.assertEqual(
            CorpusService.get_visible_by_address(self.alice, f"Olivia/{self.slug}"),
            self.private,
        )

    def test_slug_alone_finds_the_only_readable_corpus(self):
        for user in (self.zed, AnonymousUser()):
            for no_creator in (None, ""):
                with self.subTest(user=str(user), creator=no_creator):
                    self.assertEqual(self.find(user, no_creator), self.public)

    def test_ambiguous_slug_error_names_only_readable_corpuses(self):
        hidden_owner = User.objects.create_user(username="Hidden", slug="Hidden")
        self.create_room(hidden_owner)

        for user in (self.alice, self.olivia):
            with self.subTest(user=str(user)):
                with self.assertRaises(AmbiguousCorpusSlug) as caught:
                    self.find(user)
                message = str(caught.exception)
                self.assertIn(f"Olivia/{self.slug}, Zed/{self.slug}", message)
                self.assertNotIn("Hidden", message)

    def test_long_ambiguous_list_is_cut(self):
        # Zed's corpus is public too, so this is one more than an error lists.
        for n in range(MAX_AMBIGUOUS_CORPUSES_LISTED):
            slug = f"Creator-{n:02}"
            self.create_room(
                User.objects.create_user(username=slug, slug=slug), is_public=True
            )
        with self.assertRaises(AmbiguousCorpusSlug) as caught:
            self.find(AnonymousUser())
        message = str(caught.exception)
        self.assertEqual(message.count(f"/{self.slug}"), MAX_AMBIGUOUS_CORPUSES_LISTED)
        self.assertTrue(message.endswith("and others"))

    def test_hidden_corpus_and_missing_corpus_give_the_same_error(self):
        errors = set()
        for corpus_slug, creator_slug in (
            (self.slug, "Olivia"),
            (self.slug, "Nobody"),
            ("No-such-room", "Olivia"),
            ("No-such-room", ""),
        ):
            with self.subTest(corpus=corpus_slug, creator=creator_slug):
                with self.assertRaises(Corpus.DoesNotExist) as caught:
                    CorpusService.get_visible_by_slug(
                        self.zed, corpus_slug, creator_slug
                    )
                errors.add(str(caught.exception))
        self.assertEqual(len(errors), 1, errors)
