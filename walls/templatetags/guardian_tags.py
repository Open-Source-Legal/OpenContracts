"""Lets existing templates keep ``{% load guardian_tags %}`` after migrating."""

from walls.templatetags.walls_tags import register  # noqa: F401
