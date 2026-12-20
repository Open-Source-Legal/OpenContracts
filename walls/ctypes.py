"""Content type resolution, overridable through ``WALLS_GET_CONTENT_TYPE``."""

from __future__ import annotations

from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db.models import Model
from django.utils.module_loading import import_string

from walls.conf import settings as walls_settings

_DEFAULT_PATH = "walls.ctypes.get_default_content_type"


def get_default_content_type(obj: Model | type[Model]) -> ContentType:
    """Django's own (cached) content type for ``obj``."""
    return ContentType.objects.get_for_model(obj)


def is_using_default_content_type() -> bool:
    return walls_settings.GET_CONTENT_TYPE == _DEFAULT_PATH


def get_content_type(obj: Model | type[Model]) -> Any:
    path = walls_settings.GET_CONTENT_TYPE
    if path == _DEFAULT_PATH:
        return ContentType.objects.get_for_model(obj)
    return import_string(path)(obj)
