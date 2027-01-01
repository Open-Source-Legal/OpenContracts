"""Lists and checks agree in situations that nobody has thought of.

``test_policies.py`` and ``test_rights_of_lists.py`` compare them in situations that
somebody has written down. Here grants, public flags, creators, walls, the trash and so on
are drawn at random, always the same ones for the same number. To draw more of them:

    RANDOM_WORLDS=200 pytest opencontractserver/tests/permissioning/test_random_worlds.py

A failure names the world, so ``RANDOM_WORLDS_FROM=<number> RANDOM_WORLDS=1`` repeats it.
"""

import os
from random import Random
from typing import Any
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.test import override_settings
from django.utils import timezone
from walls import barriers
from walls.shortcuts import assign_perm

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import DocumentPath
from opencontractserver.shared.request_memo import deciding
from opencontractserver.shared.services.authorization.actions import VERBS, components
from opencontractserver.shared.services.authorization.policies import (
    POLICIES,
    allowed,
    can,
    rights,
    takes_grants,
    visible,
)
from opencontractserver.tests.permissioning.test_policies import PolicyCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

WORLDS = int(os.environ.get("RANDOM_WORLDS", 8))
FIRST = int(os.environ.get("RANDOM_WORLDS_FROM", 1))
# All of them would take ten times as long. Over the worlds, every pair comes up.
MODELS_AT_ONCE, PEOPLE_AT_ONCE = 12, 2

ACTIONS = (*VERBS, P.EDIT, P.CRUD, P.ALL)
GRANTED = (P.READ, P.CREATE, P.UPDATE, P.DELETE, P.COMMENT, P.PERMISSION, P.CRUD)


class RandomWorldTests(PolicyCase):
    known: set[str]
    everything: list[Any]
    matters: list[Any]
    yes: int
    models = sorted(POLICIES)

    def setUp(self):
        self.known = set(Permission.objects.values_list("codename", flat=True))
        self.everything = [*self.rows.values(), *self.former_rows.values()]
        self.matters = [self.corpus, *self.documents]

    # What can be different

    def change_rows(self, draw: Random) -> None:
        people = [self.owner, self.colleague, self.member, self.former, self.stranger]
        sources = [self.rows, self.former_rows]
        for row in self.everything:
            if isinstance(row, User):
                continue
            # field: (how often, what it can become)
            possible: dict[str, tuple[float, Any]] = {
                "is_public": (0.25, lambda: True),
                "creator": (0.2, lambda: draw.choice(people)),
                "structural": (0.2, lambda: True),
                "is_active": (0.2, lambda: False),
                "closed_to_creator": (0.2, lambda: True),
                "run_on_all_corpuses": (0.3, lambda: True),
                "deleted_at": (0.1, timezone.now),
                "chat_with_document": (0.3, lambda: draw.choice(self.documents)),
                "chat_with_corpus": (0.2, lambda: None),
                "created_by_analysis": (
                    0.15,
                    lambda: draw.choice(sources)["analyzer.analysis"],
                ),
                "created_by_extract": (
                    0.15,
                    lambda: draw.choice(sources)["extracts.extract"],
                ),
            }
            fields = {field.name: field for field in row._meta.concrete_fields}
            if "corpus" in fields and fields["corpus"].null:
                possible["corpus"] = (0.2, lambda: None)
            changes = {
                name: make()
                for name, (often, make) in possible.items()
                if name in fields and draw.random() < often
            }
            if "created_by_analysis" in changes:
                changes.pop("created_by_extract", None)  # One of them at most.
            for name, value in changes.items():
                try:
                    with transaction.atomic():
                        stored = type(row)._base_manager.filter(pk=row.pk)
                        stored.update(**{name: value})
                except IntegrityError:
                    pass  # There is no such thing, such as a corpus agent without one.

    def change_matter(self, draw: Random) -> None:
        corpuses = Corpus.objects.filter(pk=self.corpus.pk)
        corpuses.update(allow_comments=draw.random() < 0.4)
        for document in self.documents:
            if draw.random() < 0.25:
                trashed = draw.random() < 0.5
                DocumentPath.objects.filter(document=document).update(
                    **({"is_deleted": True} if trashed else {"is_current": False})
                )
        if draw.random() < 0.4:  # The cell is a metadata value of the corpus.
            for label, changes in (
                ("extracts.fieldset", {"corpus": self.corpus}),
                ("extracts.datacell", {"extract": None}),
            ):
                row = self.rows[label]
                type(row).objects.filter(pk=row.pk).update(**changes)

    def hand_out_grants(self, draw: Random) -> None:
        (team,) = self.member.groups.filter(name="Litigation")
        for row in [*self.matters, *self.everything]:
            if not takes_grants(type(row)) or draw.random() < 0.5:
                continue
            name = row._meta.model_name
            possible = [
                permission
                for permission in GRANTED
                if all(
                    f"{VERBS[x]}_{name}" in self.known for x in components(permission)
                )
            ]
            for person in (self.colleague, self.member, self.former):
                if draw.random() < 0.5:
                    given = draw.sample(possible, draw.randint(0, 3))
                    set_permissions_for_obj_to_user(person, row, given)
            if draw.random() < 0.3:
                verb = VERBS[draw.choice(sorted(components(draw.choice(possible))))]
                assign_perm(f"{verb}_{name}", team, row)

    def put_up_walls(self, draw: Random) -> None:
        rows = [row for row in self.everything if not isinstance(row, User)]
        people = [self.owner, self.colleague, self.member, self.former, self.superuser]
        for number in range(draw.randint(1, 3)):
            around = draw.sample([*self.matters * 5, *rows], draw.randint(1, 3))
            kind = draw.choice(("screen", "restrict", "hold"))
            if kind != "hold":
                parties = draw.sample(people, draw.randint(1, 3))
                getattr(barriers, kind)(f"{number}", objects=around, parties=parties)
                continue
            place, name = around[0]._meta.app_label, around[0]._meta.model_name
            named = [f"{verb}_{name}" for verb in VERBS.values()]
            named = [each for each in named if each in self.known]
            if named:
                permission = f"{place}.{draw.choice(named)}"
                barriers.hold(f"{number}", objects=around[:1], permissions=[permission])

    # Every way to ask

    def disagreements(self, number: int, *, walls: bool) -> list[str]:
        draw = Random(number)
        self.change_rows(draw)
        self.change_matter(draw)
        self.hand_out_grants(draw)
        if walls:
            self.put_up_walls(draw)
        people = self.users()
        return [
            f"{label}, {name}, {action}: {answers}"
            for label in draw.sample(self.models, min(len(self.models), MODELS_AT_ONCE))
            for name in draw.sample(sorted(people), PEOPLE_AT_ONCE)
            for action, answers in self.compare(label, people[name])
        ]

    def compare(self, label, user):
        pks = [rows[label].pk for rows in (self.rows, self.former_rows)]
        model = type(self.rows[label])
        # Some managers leave deleted rows out. A check has one in hand all the same.
        stored = model._base_manager.filter(pk__in=pks)
        listed = model._default_manager.filter(pk__in=pks)
        there = set(listed.values_list("pk", flat=True))
        with deciding():
            one_by_one = {
                action: {row.pk for row in stored.all() if can(user, row, action)}
                for action in ACTIONS
            }
        with deciding():
            page = rights(stored.all(), user)
        with deciding():
            seen = set(visible(listed.all(), user).values_list("pk", flat=True))
        for action in ACTIONS:
            expected = one_by_one[action]
            self.yes += len(expected)
            with deciding():
                found = allowed(listed.all(), user, action)
                answers = {
                    "can": expected & there,
                    "allowed": set(found.values_list("pk", flat=True)),
                }
            if answers["can"] != answers["allowed"]:
                yield action, answers
            together = {pk for pk, held in page.items() if components(action) <= held}
            if action in VERBS and together != expected:
                yield action, {"can": expected, "rights": together}
        if seen != one_by_one[P.READ] & there:
            yield P.READ, {"can": one_by_one[P.READ] & there, "visible": seen}

    def go_through(self, *, walls: bool, worlds: int = WORLDS) -> list[str]:
        self.yes = 0
        found = []
        for number in range(FIRST, FIRST + worlds):
            with transaction.atomic():
                different = self.disagreements(number, walls=walls)
                found += [f"World {number}: {each}" for each in different]
                transaction.set_rollback(True)
        return found

    def test_they_agree(self):
        self.assertEqual(self.go_through(walls=False), [])
        self.assertGreater(
            self.yes, WORLDS
        )  # It was not just one refusal after another.

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_they_agree_behind_walls(self):
        self.assertEqual(self.go_through(walls=True), [])
        self.assertGreater(self.yes, WORLDS)

    def test_a_query_that_forgets_something_is_noticed(self):
        """Here, that whoever may change the document and the corpus may change a note."""
        rule = POLICIES["annotations.note"]

        def only_mine(rows, user, action):
            return rows.filter(Q(creator=user) if user.is_authenticated else Q(pk=None))

        wrong = rule._replace(changeable=only_mine)
        with (
            patch.dict(POLICIES, {"annotations.note": wrong}),
            patch(f"{__name__}.PEOPLE_AT_ONCE", len(self.users())),
            patch.object(self, "models", ["annotations.note"]),
        ):
            self.assertTrue(self.go_through(walls=False, worlds=5))
