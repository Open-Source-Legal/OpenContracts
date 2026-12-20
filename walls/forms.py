"""Forms for editing the object permissions of one user or group."""

from __future__ import annotations

from typing import Any

from django import forms
from django.db.models import Model
from django.utils.translation import gettext as _

from walls.shortcuts import (
    assign_perm,
    get_group_perms,
    get_perms_for_model,
    get_user_perms,
    remove_perm,
)


class BaseObjectPermissionsForm(forms.Form):
    """Adds a multiple-choice ``permissions`` field for ``obj``'s model.

    Subclasses decide who the permissions belong to and implement
    :meth:`save_obj_perms`.
    """

    def __init__(self, obj: Model, *args: Any, **kwargs: Any) -> None:
        self.obj = obj
        super().__init__(*args, **kwargs)
        self.fields[self.get_obj_perms_field_name()] = self.get_obj_perms_field()

    def get_obj_perms_field(self) -> forms.Field:
        field_class = self.get_obj_perms_field_class()
        return field_class(
            label=self.get_obj_perms_field_label(),
            choices=self.get_obj_perms_field_choices(),
            initial=list(self.get_obj_perms_field_initial()),
            widget=self.get_obj_perms_field_widget(),
            required=self.are_obj_perms_required(),
        )

    def get_obj_perms_field_name(self) -> str:
        return "permissions"

    def get_obj_perms_field_label(self) -> str:
        return _("Permissions")

    def get_obj_perms_field_choices(self) -> list:
        return [(p.codename, p.name) for p in get_perms_for_model(self.obj)]

    def get_obj_perms_field_initial(self) -> Any:
        return []

    def get_obj_perms_field_class(self) -> Any:
        return forms.MultipleChoiceField

    def get_obj_perms_field_widget(self) -> Any:
        return forms.SelectMultiple

    def are_obj_perms_required(self) -> bool:
        return False

    def save_obj_perms(self) -> None:
        raise NotImplementedError

    def _sync(self, holder: Any) -> None:
        """Bring the stored grants of ``holder`` in line with the submission."""
        perms = set(self.cleaned_data[self.get_obj_perms_field_name()])
        model_perms = {choice[0] for choice in self.get_obj_perms_field_choices()}
        init_perms = set(self.get_obj_perms_field_initial())
        for perm in (model_perms - perms) & init_perms:
            remove_perm(perm, holder, self.obj)
        for perm in perms - init_perms:
            assign_perm(perm, holder, self.obj)


class UserObjectPermissionsForm(BaseObjectPermissionsForm):
    """Edit the permissions ``user`` holds directly on ``obj``.

    The view is responsible for checking that the current user may do so.
    """

    def __init__(self, user: Any, *args: Any, **kwargs: Any) -> None:
        self.user = user
        super().__init__(*args, **kwargs)

    def get_obj_perms_field_initial(self) -> Any:
        return get_user_perms(self.user, self.obj)

    def save_obj_perms(self) -> None:
        self._sync(self.user)


class GroupObjectPermissionsForm(BaseObjectPermissionsForm):
    """Edit the permissions ``group`` holds on ``obj``."""

    def __init__(self, group: Any, *args: Any, **kwargs: Any) -> None:
        self.group = group
        super().__init__(*args, **kwargs)

    def get_obj_perms_field_initial(self) -> Any:
        return get_group_perms(self.group, self.obj)

    def save_obj_perms(self) -> None:
        self._sync(self.group)
