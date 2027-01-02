"""Fields for Django REST framework serializers."""

import binascii
from base64 import b64decode
from typing import Any
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.validators import EMPTY_VALUES
from rest_framework import serializers

from opencontractserver.utils.mime_sniffing import sniff_mime_type


class Base64ImageField(serializers.ImageField):
    """An image sent as base64 text, with or without a ``data:`` URL header.

    The image is named after the type its bytes have. The type the header
    claims is ignored. An empty value clears the field.
    """

    EXTENSIONS = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/gif": "gif",
        "image/webp": "webp",
    }

    def to_internal_value(self, data: Any) -> Any:
        if data in EMPTY_VALUES:
            return None
        if not isinstance(data, str):
            self.fail("invalid")
        try:
            content = b64decode(data.rpartition(";base64,")[2])
        except (binascii.Error, ValueError):
            self.fail("invalid_image")

        mime_type = sniff_mime_type(content)
        if mime_type not in self.EXTENSIONS:
            self.fail("invalid_image")
        return super().to_internal_value(
            SimpleUploadedFile(
                name=f"{uuid4()}.{self.EXTENSIONS[mime_type]}",
                content=content,
                content_type=mime_type,
            )
        )
