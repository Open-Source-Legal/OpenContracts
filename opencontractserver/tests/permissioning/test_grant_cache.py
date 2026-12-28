"""The memo of grants (``shared/grant_cache.py``): what it saves, and what it must not keep.

A request looks up the grants of a person on a row once, however often the row is loaded
and asked about. Outside a request nothing is remembered.
"""

import contextvars
import pickle
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase
from walls.shortcuts import assign_perm

from config.graphql.core.permissions import resolve_my_permissions
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared import grant_cache
from opencontractserver.shared.grant_cache import (
    granted_codenames,
    load_grants,
    model_permission_grants,
)
from opencontractserver.shared.request_memo import answering
from opencontractserver.shared.services.authorization.standard import (
    get_users_permissions_for_obj,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user,
)

User = get_user_model()


class GrantMemoTests(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user(username="grants_creator")
        self.reader = User.objects.create_user(username="grants_reader")
        self.group = Group.objects.create(name="Grant holders")
        self.group.user_set.add(self.reader)
        self.corpora = [
            Corpus.objects.create(title=f"Corpus {number}", creator=self.creator)
            for number in range(4)
        ]
        first, second, both, _nothing = self.corpora
        for corpus in (first, both):
            set_permissions_for_obj_to_user(self.reader, corpus, [PermissionTypes.READ])
        for corpus in (second, both):
            assign_perm("read_corpus", self.group, corpus)
            assign_perm("update_corpus", self.group, corpus)

    def loaded(self, corpus) -> Corpus:
        return Corpus.objects.get(pk=corpus.pk)

    def test_a_request_asks_once_for_a_person_and_a_row(self):
        one, copy = self.loaded(self.corpora[0]), self.loaded(self.corpora[0])
        with answering(SimpleNamespace()):
            # The direct and the group grants are read together.
            with self.assertNumQueries(1):
                self.assertTrue(one.user_can(self.reader, PermissionTypes.READ))
            with self.assertNumQueries(0):
                self.assertTrue(copy.user_can(self.reader, PermissionTypes.READ))
                self.assertFalse(copy.user_can(self.reader, PermissionTypes.UPDATE))
            with self.assertNumQueries(1):
                other = User.objects.only("id", "is_active").get(pk=self.creator.pk)
            with self.assertNumQueries(1):
                self.assertEqual(granted_codenames(other, one), frozenset())
        with answering(SimpleNamespace()), self.assertNumQueries(1):
            self.assertTrue(one.user_can(self.reader, PermissionTypes.READ))

    def test_nothing_is_remembered_outside_a_request(self):
        corpus = self.loaded(self.corpora[0])
        attributes = set(vars(corpus))
        for _ in range(2):
            with self.assertNumQueries(1):
                self.assertTrue(corpus.user_can(self.reader, PermissionTypes.READ))
        self.assertEqual(set(vars(corpus)), attributes)

    def test_many_rows_take_one_query(self):
        rows = [self.loaded(corpus) for corpus in self.corpora]
        everything = {"read_corpus", "update_corpus"}
        expected = [
            ({"read_corpus"}, {"read_corpus"}),
            (set(), everything),
            ({"read_corpus"}, everything),
            (set(), set()),
        ]
        with answering(SimpleNamespace()):
            with self.assertNumQueries(1):
                load_grants(rows, self.reader)
            with self.assertNumQueries(0):
                load_grants(rows, self.reader)
                found = [
                    (
                        granted_codenames(self.reader, row, include_groups=False),
                        granted_codenames(self.reader, row),
                    )
                    for row in rows
                ]
            self.assertEqual(found, expected)
            # Only what changed is looked up again.
            set_permissions_for_obj_to_user(self.reader, rows[0], [])
            with self.assertNumQueries(1):
                load_grants(rows, self.reader)
            self.assertEqual(granted_codenames(self.reader, rows[0]), frozenset())
        load_grants([], self.reader)

    def test_a_visitor_and_the_creator_take_no_query(self):
        corpus = self.corpora[0]
        public = Corpus.objects.create(
            title="Public", creator=self.creator, is_public=True
        )
        visitor = AnonymousUser()
        with self.assertNumQueries(0):
            self.assertTrue(public.user_can(visitor, PermissionTypes.READ))
            self.assertFalse(corpus.user_can(visitor, PermissionTypes.READ))
            self.assertEqual(granted_codenames(visitor, corpus), frozenset())
            self.assertTrue(corpus.user_can(self.creator, PermissionTypes.UPDATE))

    def test_whoever_asks_can_change_the_answer(self):
        corpus = self.corpora[0]
        with answering(SimpleNamespace()):
            get_users_permissions_for_obj(self.reader, corpus).add("made_up")
            again = get_users_permissions_for_obj(self.reader, corpus)
        self.assertEqual(again, {"read_corpus"})

    def test_a_row_that_is_published_is_public_at_once(self):
        """The flag is on the row. It used to be remembered with the grants."""
        corpus = self.corpora[3]
        with answering(SimpleNamespace()):
            self.assertEqual(get_users_permissions_for_obj(self.reader, corpus), set())
            corpus.is_public = True
            self.assertEqual(
                get_users_permissions_for_obj(self.reader, corpus), {"read_corpus"}
            )

    def test_a_superuser_has_what_was_granted(self):
        admin = User.objects.create_superuser(username="grants_admin")
        corpus = self.corpora[0]
        self.assertEqual(get_users_permissions_for_obj(admin, corpus), set())
        set_permissions_for_obj_to_user(admin, corpus, [PermissionTypes.READ])
        self.assertEqual(get_users_permissions_for_obj(admin, corpus), {"read_corpus"})

    def test_grants_on_whole_models_are_remembered_as_well(self):
        publish = Permission.objects.get(codename="publish_corpus")
        self.reader.user_permissions.add(publish)
        with answering(SimpleNamespace()):
            found = model_permission_grants(self.reader)
            self.assertIn("corpuses.publish_corpus", found)
            with self.assertNumQueries(0):
                self.assertEqual(model_permission_grants(self.reader), found)
            self.reader.is_active = False
            self.assertEqual(model_permission_grants(self.reader), frozenset())

    def test_a_copied_account_does_not_carry_its_permissions_along(self):
        """Django keeps them on the account, and a task may get it much later."""
        self.reader.user_permissions.add(
            Permission.objects.get(codename="publish_corpus")
        )
        reader = User.objects.get(pk=self.reader.pk)
        self.assertIn("corpuses.publish_corpus", reader.get_all_permissions())
        restored = pickle.loads(pickle.dumps(reader))
        self.reader.user_permissions.clear()
        self.assertNotIn("corpuses.publish_corpus", restored.get_all_permissions())


class CurrentGrantsTests(TransactionTestCase):
    """What a request remembers must not outlive a change of rights.

    With real commits, and threads that have a connection of their own.
    """

    def setUp(self):
        self.creator = User.objects.create_user(
            username="t1_thread_creator", email="t1_tc@test.test", password="x"
        )
        self.corpus = Corpus.objects.create(
            title="Current grants", creator=self.creator, is_public=False
        )
        self.readers = [
            User.objects.create_user(
                username=f"current_reader_{i}",
                email=f"cr_{i}@test.test",
                password="x",
            )
            for i in range(8)
        ]
        for reader in self.readers:
            set_permissions_for_obj_to_user(reader, self.corpus, [PermissionTypes.READ])

    def test_a_rollback_takes_the_grants_back(self):
        reader = self.readers[0]
        for requested in (False, True):
            for allowed in (False, True):
                for nested in (False, True):
                    with self.subTest(
                        request=requested, allowed=allowed, nested=nested
                    ):
                        self.enterContext(
                            answering(SimpleNamespace() if requested else None)
                        )
                        set_permissions_for_obj_to_user(
                            reader,
                            self.corpus,
                            [PermissionTypes.READ] if allowed else [],
                        )
                        atomic = transaction.atomic()
                        for _ in range(
                            2
                        ):  # Reusing Atomic must not resurrect a rolled-back read.
                            with atomic:
                                with transaction.atomic():
                                    set_permissions_for_obj_to_user(
                                        reader,
                                        self.corpus,
                                        [] if allowed else [PermissionTypes.READ],
                                    )
                                    self.assertEqual(
                                        self.corpus.user_can(
                                            reader,
                                            PermissionTypes.READ,
                                        ),
                                        not allowed,
                                    )
                                    with self.assertNumQueries(not requested):
                                        self.assertEqual(
                                            self.corpus.user_can(
                                                reader,
                                                PermissionTypes.READ,
                                            ),
                                            not allowed,
                                        )
                                    transaction.set_rollback(nested)
                                if nested:
                                    self.assertEqual(
                                        self.corpus.user_can(
                                            reader,
                                            PermissionTypes.READ,
                                        ),
                                        allowed,
                                    )
                                transaction.set_rollback(True)
                            self.assertEqual(
                                self.corpus.user_can(reader, PermissionTypes.READ),
                                allowed,
                            )

    def test_uncommitted_grants_do_not_cross_connections(self):
        reader = self.readers[0]
        self.enterContext(answering(SimpleNamespace()))
        set_permissions_for_obj_to_user(reader, self.corpus, [])

        def read_elsewhere():
            try:
                return self.corpus.user_can(reader, PermissionTypes.READ)
            finally:
                connections.close_all()

        with transaction.atomic():
            set_permissions_for_obj_to_user(reader, self.corpus, [PermissionTypes.READ])
            self.assertTrue(self.corpus.user_can(reader, PermissionTypes.READ))
            with ThreadPoolExecutor(max_workers=1) as pool:
                # ``sync_to_async`` hands the memos of a request on like this.
                context = contextvars.copy_context()
                read = pool.submit(context.run, read_elsewhere)
                self.assertFalse(read.result(timeout=20))
        self.assertTrue(self.corpus.user_can(reader, PermissionTypes.READ))
        with self.assertNumQueries(0):
            self.assertTrue(self.corpus.user_can(reader, PermissionTypes.READ))

    def test_an_instance_with_a_string_for_an_id(self):
        reader = self.readers[0]
        set_permissions_for_obj_to_user(reader, self.corpus, [PermissionTypes.READ])
        row = Corpus(pk=str(self.corpus.pk), creator=self.corpus.creator)
        self.assertTrue(row.user_can(reader, PermissionTypes.READ))

    def test_a_change_during_the_lookup_counts(self):
        reader = self.readers[0]
        self.enterContext(answering(SimpleNamespace()))
        query = grant_cache._query

        def revoke_during_read(*args):
            old = query(*args)
            set_permissions_for_obj_to_user(reader, self.corpus, [])
            return old

        with patch.object(grant_cache, "_query", side_effect=revoke_during_read):
            self.assertTrue(self.corpus.user_can(reader, PermissionTypes.READ))
        self.assertFalse(self.corpus.user_can(reader, PermissionTypes.READ))

    def test_commit_callbacks_observe_revocation_and_failed_invalidation_rolls_back(
        self,
    ):
        from opencontractserver.utils import permissioning

        reader = self.readers[0]
        self.enterContext(answering(SimpleNamespace()))
        self.assertTrue(self.corpus.user_can(reader, PermissionTypes.READ))
        observed = []
        remove = permissioning.remove_perms

        def remove_and_observe(*args, **kwargs):
            result = remove(*args, **kwargs)
            transaction.on_commit(
                lambda: observed.append(
                    self.corpus.user_can(reader, PermissionTypes.READ)
                )
            )
            return result

        with patch.object(permissioning, "remove_perms", remove_and_observe):
            set_permissions_for_obj_to_user(reader, self.corpus, [])
        self.assertTrue(observed)
        self.assertFalse(any(observed))
        with patch.object(
            grant_cache, "forget_memos", side_effect=RuntimeError
        ), self.assertRaises(RuntimeError):
            set_permissions_for_obj_to_user(reader, self.corpus, [PermissionTypes.READ])
        self.assertFalse(
            Corpus.objects.get(pk=self.corpus.pk).user_can(reader, PermissionTypes.READ)
        )

    def test_new_grants_count_for_rows_that_are_already_loaded(self):
        reader = self.readers[0]
        doc = Document.objects.create(creator=self.creator, title="Held document")
        for row, together in ((self.corpus, False), (doc, False), (doc, True)):
            for allowed in (False, True):
                with self.subTest(model=type(row), together=together, allowed=allowed):
                    set_permissions_for_obj_to_user(
                        reader, row, [PermissionTypes.READ] if allowed else []
                    )
                    held = type(row).objects.get(pk=row.pk)
                    request = SimpleNamespace(user=reader)
                    self.enterContext(answering(request))
                    if together:
                        load_grants([held], reader)
                    codename = f"read_{row._meta.model_name}"
                    self.assertEqual(
                        held.user_can(reader, PermissionTypes.READ),
                        allowed,
                    )
                    self.assertEqual(
                        codename
                        in resolve_my_permissions(
                            held, SimpleNamespace(context=request)
                        ),
                        allowed,
                    )
                    set_permissions_for_obj_to_user(
                        reader,
                        type(row).objects.get(pk=row.pk),
                        [] if allowed else [PermissionTypes.READ],
                    )
                    self.assertEqual(
                        held.user_can(reader, PermissionTypes.READ),
                        not allowed,
                    )
                    self.assertEqual(
                        codename
                        in resolve_my_permissions(
                            held, SimpleNamespace(context=request)
                        ),
                        not allowed,
                    )
                    with self.assertNumQueries(0):
                        self.assertEqual(
                            held.user_can(reader, PermissionTypes.READ), not allowed
                        )

    def test_a_rollback_takes_grants_back_that_were_loaded_together(self):
        reader = self.readers[0]
        doc = Document.objects.create(creator=self.creator, title="Loaded grant")
        self.enterContext(answering(SimpleNamespace(user=reader)))
        with transaction.atomic():
            set_permissions_for_obj_to_user(reader, doc, [PermissionTypes.READ])
            load_grants([doc], reader)
            with self.assertNumQueries(0):
                self.assertTrue(doc.user_can(reader, PermissionTypes.READ))
            transaction.set_rollback(True)
        self.assertFalse(doc.user_can(reader, PermissionTypes.READ))

    def test_a_commit_counts_in_requests_of_other_threads(self):
        reader = self.readers[0]
        captured, resume = Event(), Event()

        def read_before_and_after_commit():
            try:
                held = Corpus.objects.get(pk=self.corpus.pk)
                with answering(SimpleNamespace(user=reader)):
                    before = held.user_can(reader, PermissionTypes.READ)
                    captured.set()
                    self.assertTrue(resume.wait(15))
                    return before, held.user_can(reader, PermissionTypes.READ)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with transaction.atomic():
                    set_permissions_for_obj_to_user(reader, self.corpus, [])
                    pending = pool.submit(read_before_and_after_commit)
                    self.assertTrue(captured.wait(15))
            finally:
                resume.set()
            self.assertEqual(pending.result(timeout=20), (True, False))

    def test_membership_changes_count_at_once(self):
        reader = self.readers[0]
        group = Group.objects.create(name="Cached membership")
        publish = Permission.objects.get(codename="publish_corpus")
        group.permissions.add(publish)
        set_permissions_for_obj_to_user(reader, self.corpus, [])
        assign_perm("read_corpus", group, self.corpus)
        for reverse in (False, True):
            for method in ("remove", "clear", "set"):
                with self.subTest(reverse=reverse, method=method):
                    group.user_set.add(reader)
                    actor = User.objects.prefetch_related("groups").get(pk=reader.pk)
                    actor.get_all_permissions()
                    held = Corpus.objects.get(pk=self.corpus.pk)
                    request = SimpleNamespace(user=actor)
                    self.enterContext(answering(request))
                    info = SimpleNamespace(context=request)
                    self.assertTrue(held.user_can(actor, PermissionTypes.READ))
                    self.assertIn("publish_corpus", resolve_my_permissions(held, info))
                    manager = (
                        Group.objects.get(pk=group.pk).user_set
                        if reverse
                        else User.objects.get(pk=reader.pk).groups
                    )
                    if method == "clear":
                        manager.clear()
                    elif method == "set":
                        manager.set([])
                    else:
                        manager.remove(reader.pk if reverse else group.pk)
                    self.assertFalse(held.user_can(actor, PermissionTypes.READ))
                    self.assertEqual(resolve_my_permissions(held, info), [])

    def test_model_grants_count_at_once_and_for_their_holder_alone(self):
        reader, other = self.readers[:2]
        publish = Permission.objects.get(codename="publish_corpus")
        info = SimpleNamespace(context=SimpleNamespace(user=reader))
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                reader.get_all_permissions()
                self.assertNotIn(
                    "publish_corpus", resolve_my_permissions(self.corpus, info)
                )
                manager = publish.user_set if reverse else reader.user_permissions
                target = reader.pk if reverse else publish.pk
                manager.add(target)
                self.assertIn(
                    "publish_corpus", resolve_my_permissions(self.corpus, info)
                )
                recipient = User.objects.get(pk=reader.pk)
                self.assertIn(
                    "corpuses.publish_corpus", recipient.get_all_permissions()
                )
                restored = pickle.loads(pickle.dumps(recipient))
                info.context.user = other
                self.assertNotIn(
                    "publish_corpus", resolve_my_permissions(self.corpus, info)
                )
                info.context.user = reader
                manager.remove(target)
                self.assertNotIn(
                    "publish_corpus", resolve_my_permissions(self.corpus, info)
                )
                self.assertNotIn(
                    "corpuses.publish_corpus", restored.get_all_permissions()
                )
        group = Group.objects.create(name="Model grant readers")
        group.user_set.add(reader)
        group.permissions.add(publish)
        self.assertIn("publish_corpus", resolve_my_permissions(self.corpus, info))
        publish.group_set.clear()
        self.assertNotIn("publish_corpus", resolve_my_permissions(self.corpus, info))

    def test_a_rollback_restores_a_membership(self):
        reader = self.readers[0]
        group = Group.objects.create(name="Prefetched membership")
        doc = Document.objects.create(creator=self.creator, title="Group document")
        assign_perm("read_document", group, doc)
        group.user_set.add(reader)
        held = Document.objects.get(pk=doc.pk)
        self.enterContext(answering(SimpleNamespace(user=reader)))
        load_grants([held], reader)
        self.assertTrue(held.user_can(reader, PermissionTypes.READ))
        with transaction.atomic():
            group.user_set.remove(reader)
            self.assertFalse(held.user_can(reader, PermissionTypes.READ))
            transaction.set_rollback(True)
        self.assertTrue(held.user_can(reader, PermissionTypes.READ))
        restored = pickle.loads(pickle.dumps(reader))
        group.user_set.clear()
        self.assertFalse(held.user_can(restored, PermissionTypes.READ))

    def test_the_grants_of_a_group_go_with_it(self):
        reader = self.readers[0]
        publish = Permission.objects.get(codename="publish_corpus")
        set_permissions_for_obj_to_user(reader, self.corpus, [])
        for bulk in (False, True):
            with self.subTest(bulk=bulk), transaction.atomic():
                group = Group.objects.create(name=f"Deleted group {bulk}")
                group.user_set.add(reader)
                group.permissions.add(publish)
                assign_perm("read_corpus", group, self.corpus)
                doc = Document.objects.create(creator=self.creator, title="Group read")
                assign_perm("read_document", group, doc)
                held = Corpus.objects.get(pk=self.corpus.pk)
                request = SimpleNamespace(user=reader)
                with answering(request):
                    load_grants([doc], reader)
                info = SimpleNamespace(context=request)

                def assert_current(allowed):
                    for instance in (held, doc):
                        for scope in (None, request):
                            with answering(scope):
                                self.assertEqual(
                                    instance.user_can(reader, PermissionTypes.READ),
                                    allowed,
                                )
                    self.assertEqual(
                        "publish_corpus" in resolve_my_permissions(held, info), allowed
                    )

                assert_current(True)
                with transaction.atomic():
                    target = Group.objects.filter(pk=group.pk)
                    (target if bulk else target.get()).delete()
                    assert_current(False)
                    transaction.set_rollback(True)
                assert_current(True)
                transaction.set_rollback(True)

    def test_the_grants_of_a_permission_go_with_it(self):
        reader = self.readers[0]
        for bulk in (False, True):
            for grouped in (False, True):
                with self.subTest(bulk=bulk, grouped=grouped), transaction.atomic():
                    publish = Permission.objects.get(codename="publish_corpus")
                    if grouped:
                        group = Group.objects.create(name="Deleted permission")
                        group.user_set.add(reader)
                        group.permissions.add(publish)
                    else:
                        reader.user_permissions.add(publish)
                    assign_perm("publish_corpus", reader, self.corpus)
                    held = Corpus.objects.get(pk=self.corpus.pk)
                    request = SimpleNamespace(user=reader)
                    info = SimpleNamespace(context=request)

                    def assert_current(allowed):
                        for groups in (False, True):
                            for scope in (None, request):
                                with answering(scope):
                                    self.assertEqual(
                                        held.user_can(
                                            reader,
                                            PermissionTypes.PUBLISH,
                                            include_group_permissions=groups,
                                        ),
                                        allowed,
                                    )
                        self.assertEqual(
                            "publish_corpus" in resolve_my_permissions(held, info),
                            allowed,
                        )

                    assert_current(True)
                    with transaction.atomic():
                        target = Permission.objects.filter(pk=publish.pk)
                        (target if bulk else target.get()).delete()
                        assert_current(False)
                        transaction.set_rollback(True)
                    assert_current(True)
                    transaction.set_rollback(True)
