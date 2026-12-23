"""Explain why an account may or may not do something to one object.

``manage.py explain_access alice corpuses.Corpus 12 update``
"""

from __future__ import annotations

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError

from opencontractserver.shared.services.authorization.explain import explain_access
from opencontractserver.types.enums import PermissionTypes


class Command(BaseCommand):
    help = "Explain why an account may or may not do something to one object."

    def add_arguments(self, parser):
        parser.add_argument("username", help='A username, or "anonymous" for a visitor')
        parser.add_argument("model", help="For example corpuses.Corpus")
        parser.add_argument("pk", help="The primary key of the object")
        parser.add_argument(
            "action",
            nargs="?",
            default="read",
            type=str.lower,
            choices=[action.name.lower() for action in PermissionTypes],
        )

    def handle(self, *args, username, model, pk, action, **options):
        User = get_user_model()
        account = User.objects.filter(username=username).first()
        if account is None and username != "anonymous":
            raise CommandError(f"There is no account {username!r}.")
        user = account or AnonymousUser()
        try:
            rows = apps.get_model(model)._base_manager
        except (LookupError, ValueError) as error:
            raise CommandError(f"There is no model {model!r}.") from error
        try:
            row = rows.get(pk=pk)
        except (ObjectDoesNotExist, ValueError, ValidationError) as error:
            raise CommandError(f"There is no {model} {pk}.") from error
        try:
            explanation = explain_access(user, row, PermissionTypes[action.upper()])
        except TypeError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(str(explanation))
