"""Shared fixtures for the Walls test-suite.

The suite runs unchanged under the standalone settings in
``walls/tests/settings.py`` and inside a host project that installs
``walls`` and ``walls.testapp`` (with whatever user model it uses).
"""

from __future__ import annotations

import itertools
from typing import Any, ClassVar

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings

from walls import registry
from walls.shortcuts import clear_ct_cache
from walls.testapp.models import Artifact, Matter, Note, Tag

_serial = itertools.count(1)


def make_user(prefix: str = "user", **extra):
    """A saved user with a unique username."""
    return get_user_model().objects.create_user(
        username=f"walls-{prefix}-{next(_serial)}", password="pw", **extra
    )


def permission(codename: str) -> Permission:
    """A permission of the test app (host projects may reuse the codename)."""
    return Permission.objects.get(
        codename=codename, content_type__app_label="walls_testapp"
    )


def make_group(prefix: str = "group") -> Group:
    return Group.objects.create(name=f"walls-{prefix}-{next(_serial)}")


#: The suite tests the package's defaults, whatever the host project sets.
package_defaults = override_settings(
    WALLS_ENFORCE_WALLS=True,
    WALLS_SUPERUSER_BYPASSES_WALLS=False,
    WALLS_AUDIT_WALLS=True,
    WALLS_AUDIT_GRANTS=False,
    WALLS_AUTO_PREFETCH=False,
    WALLS_ANONYMOUS_USER_CACHE_TTL=0,
)


@package_defaults
class WallsTestCase(TestCase):
    """A small firm: two matters, each with a artifact, a note and a tag."""

    associate: ClassVar[Any]
    partner: ClassVar[Any]
    outsider: ClassVar[Any]
    team: ClassVar[Group]
    acme: ClassVar[Matter]
    merger: ClassVar[Matter]
    acme_artifact: ClassVar[Artifact]
    merger_artifact: ClassVar[Artifact]
    loose_artifact: ClassVar[Artifact]
    acme_note: ClassVar[Note]
    merger_note: ClassVar[Note]
    tag: ClassVar[Tag]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.associate = make_user("associate")
        cls.partner = make_user("partner")
        cls.outsider = make_user("outsider")
        cls.team = make_group("deal-team")
        cls.partner.groups.add(cls.team)

        cls.acme = Matter.objects.create(name="Acme v. Beta")
        cls.merger = Matter.objects.create(name="Project Falcon")
        cls.acme_artifact = Artifact.objects.create(matter=cls.acme, title="Complaint")
        cls.merger_artifact = Artifact.objects.create(
            matter=cls.merger, title="Term sheet"
        )
        cls.loose_artifact = Artifact.objects.create(title="Template")
        cls.acme_note = Note.objects.create(
            artifact=cls.acme_artifact, text="Call client"
        )
        cls.merger_note = Note.objects.create(
            artifact=cls.merger_artifact, text="Price"
        )
        cls.tag = Tag.objects.create(slug="privileged")

    def setUp(self):
        # Lookup caches are per process; start each test from a clean slate so
        # query-count assertions do not depend on test order.
        registry.clear()
        clear_ct_cache()
