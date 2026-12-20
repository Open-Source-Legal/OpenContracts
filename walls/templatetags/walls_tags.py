"""``{% load walls_tags %}``

``{% get_obj_perms user_or_group for obj as "perms" %}`` stores the list of
permission codenames in the context variable ``perms``. An optional sixth
argument names a pre-built ``ObjectPermissionChecker`` to reuse.
"""

from __future__ import annotations

from typing import Any

from django import template
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group

from walls.core import ObjectPermissionChecker
from walls.exceptions import NotUserNorGroup

register = template.Library()


class ObjectPermissionsNode(template.Node):
    def __init__(
        self, for_whom: str, obj: str, context_var: str, checker: str | None = None
    ) -> None:
        self.for_whom = template.Variable(for_whom)
        self.obj = template.Variable(obj)
        self.context_var = context_var
        self.checker = template.Variable(checker) if checker else None

    def render(self, context: Any) -> str:
        for_whom = self.for_whom.resolve(context)
        if not isinstance(for_whom, (get_user_model(), AnonymousUser, Group)):
            raise NotUserNorGroup(
                "User or Group instance required (got %s)" % for_whom.__class__
            )
        obj = self.obj.resolve(context)
        if not obj:
            return ""
        check = (
            self.checker.resolve(context)
            if self.checker
            else ObjectPermissionChecker(for_whom)
        )
        context[self.context_var] = check.get_perms(obj)
        return ""


@register.tag
def get_obj_perms(parser: Any, token: Any) -> ObjectPermissionsNode:
    bits = token.split_contents()
    usage = '{% get_obj_perms user/group for obj as "context_var" perm_checker %}'
    if not (6 <= len(bits) <= 7) or bits[2] != "for" or bits[4] != "as":
        raise template.TemplateSyntaxError(
            "get_obj_perms tag should be in format: %s" % usage
        )
    context_var = bits[5]
    if context_var[0] != context_var[-1] or context_var[0] not in ('"', "'"):
        raise template.TemplateSyntaxError(
            "get_obj_perms tag's context_var argument should be in quotes"
        )
    checker = bits[6] if len(bits) == 7 else None
    return ObjectPermissionsNode(bits[1], bits[3], context_var[1:-1], checker)
