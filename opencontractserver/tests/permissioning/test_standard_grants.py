"""Check the shared predicates directly, before consumers switch to them."""

from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Group
from django.test import TestCase
from guardian.shortcuts import assign_perm

from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services.authorization import standard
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
        self.assertTrue(self.matches(self.reader, P.UPDATE, groups=False))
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
        self.assertFalse(standard.is_published(self.corpus))
        group, _ = Group.objects.get_or_create(name=settings.DEFAULT_PERMISSIONS_GROUP)
        assign_perm("read_corpus", group, self.corpus)
        self.assertTrue(standard.is_published(self.corpus))
