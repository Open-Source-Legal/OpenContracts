"""``Base64ImageField``: the icons of corpuses and label sets."""

import io
from base64 import b64encode

from django.test import SimpleTestCase
from PIL import Image
from rest_framework import serializers

from opencontractserver.shared.serializer_fields import Base64ImageField


def _encoded(image_format: str, **options) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, image_format, **options)
    return b64encode(buffer.getvalue()).decode()


class _IconSerializer(serializers.Serializer):
    icon = Base64ImageField(required=False)


class Base64ImageFieldTests(SimpleTestCase):
    def validate(self, icon) -> _IconSerializer:
        serializer = _IconSerializer(data={"icon": icon})
        serializer.is_valid()
        return serializer

    def test_an_image_is_named_after_its_own_type(self):
        for image_format, extension in (
            ("JPEG", "jpg"),
            ("PNG", "png"),
            ("GIF", "gif"),
            ("WEBP", "webp"),
        ):
            with self.subTest(image_format):
                encoded = _encoded(image_format)
                icon = self.validate(encoded).validated_data["icon"]
                self.assertTrue(icon.name.endswith(f".{extension}"), icon.name)
                self.assertEqual(b64encode(icon.read()).decode(), encoded)

    def test_the_type_a_data_url_claims_is_not_trusted(self):
        icon = self.validate(
            f"data:image/png;base64,{_encoded('JPEG')}"
        ).validated_data["icon"]
        self.assertTrue(icon.name.endswith(".jpg"), icon.name)

    def test_a_phone_photo_is_a_jpeg(self):
        """Pillow calls a JPEG with several pictures in it an ``MPO``."""
        second = Image.new("RGB", (8, 8), "blue")
        photo = _encoded("MPO", save_all=True, append_images=[second])
        icon = self.validate(photo).validated_data["icon"]
        self.assertTrue(icon.name.endswith(".jpg"), icon.name)

    def test_an_empty_value_clears_the_icon(self):
        self.assertIsNone(self.validate("").validated_data["icon"])

    def test_anything_else_is_refused(self):
        whole = _encoded("PNG")
        for name, value in {
            "a type browsers do not draw as an icon": _encoded("TIFF"),
            "svg, which can carry scripts": b64encode(b"<svg></svg>").decode(),
            "not an image": b64encode(b"hello world").decode(),
            "a truncated image": whole[:40],
            "not base64": "data:image/png;base64,abcde",
            "not text": 7,
        }.items():
            with self.subTest(name):
                self.assertIn("icon", self.validate(value).errors)
