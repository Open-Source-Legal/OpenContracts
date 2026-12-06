"""Reading a stored PAWLs layer and the images its tokens point at."""

import base64
import json
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase

from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.doc_chipper import StorageImageStore
from opencontractserver.utils.compact_pawls import compact_pawls_pages
from opencontractserver.utils.pawls_images import (
    get_image_as_base64,
    get_image_data_url,
    load_pawls_data,
)

User = get_user_model()

PAGES = [
    {
        "page": {"width": 612, "height": 792, "index": 0},
        "tokens": [
            {"x": 72, "y": 700, "width": 40, "height": 12, "text": "Term"},
            {
                "x": 72,
                "y": 400,
                "width": 200,
                "height": 150,
                "text": "",
                "is_image": True,
                "image_path": "documents/7/images/page_0_img_0.png",
                "format": "png",
            },
        ],
    }
]


class LoadPawlsDataTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="pawls", password="12345678")

    def _document(self, pawls: bytes | None) -> Document:
        # backend_lock keeps the upload signal from starting ingestion.
        document = Document.objects.create(
            creator=self.user, title="MSA", backend_lock=True
        )
        if pawls is not None:
            document.pawls_parse_file.save("msa.pawls", ContentFile(pawls))
        return document

    def test_a_compact_layer_is_expanded_into_pages(self) -> None:
        stored = json.dumps(compact_pawls_pages(PAGES)).encode()

        pages = load_pawls_data(self._document(stored))

        assert pages is not None
        self.assertEqual([page["page"]["index"] for page in pages], [0])
        text, image = pages[0]["tokens"]
        self.assertEqual(text["text"], "Term")
        self.assertTrue(image["is_image"])
        self.assertEqual(image["image_path"], "documents/7/images/page_0_img_0.png")

    def test_an_uncompacted_layer_is_returned_as_stored(self) -> None:
        pages = load_pawls_data(self._document(json.dumps(PAGES).encode()))

        self.assertEqual(pages, PAGES)

    def test_a_document_without_a_layer_has_none(self) -> None:
        self.assertIsNone(load_pawls_data(self._document(None)))

    def test_an_unreadable_layer_is_none_rather_than_an_error(self) -> None:
        self.assertIsNone(load_pawls_data(self._document(b"{not json")))


class StoredImageTests(TestCase):
    def test_an_image_stored_at_ingest_is_read_back_for_the_model(self) -> None:
        image = b"\x89PNG\r\n\x1a\n stored image bytes"
        saved_as = StorageImageStore().save("documents/7/images/p0.png", image)
        assert saved_as is not None
        self.addCleanup(default_storage.delete, saved_as)
        token: Any = {"is_image": True, "image_path": saved_as, "format": "png"}

        encoded = base64.b64encode(image).decode()
        self.assertEqual(get_image_as_base64(token), encoded)
        self.assertEqual(get_image_data_url(token), f"data:image/png;base64,{encoded}")

    def test_a_token_whose_image_is_gone_yields_nothing(self) -> None:
        token: Any = {
            "is_image": True,
            "image_path": "documents/7/images/missing.png",
        }

        self.assertIsNone(get_image_as_base64(token))
        self.assertIsNone(get_image_data_url(token))


class TestImageHelperFunctions(TestCase):
    """Tests for image helper functions."""

    def test_get_image_as_base64_returns_base64_data(self):
        """Test that get_image_as_base64 returns the base64_data field."""
        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "base64_data": "SGVsbG8gV29ybGQ=",
            "format": "jpeg",
        }

        result = get_image_as_base64(image_token)

        self.assertEqual(result, "SGVsbG8gV29ybGQ=")

    @patch("opencontractserver.utils.pawls_images._load_image_from_storage")
    def test_get_image_as_base64_loads_from_storage(self, mock_load):
        """Test that get_image_as_base64 loads from storage when image_path is present."""
        # Mock storage to return image bytes
        mock_load.return_value = b"Hello World"

        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "image_path": "documents/123/images/page_0_img_0.jpg",
            "format": "jpeg",
        }

        result = get_image_as_base64(image_token)

        # Should call storage loader
        mock_load.assert_called_once_with("documents/123/images/page_0_img_0.jpg")
        # Should return base64 encoded bytes
        self.assertEqual(result, "SGVsbG8gV29ybGQ=")

    @patch("opencontractserver.utils.pawls_images._load_image_from_storage")
    def test_get_image_as_base64_returns_none_when_storage_fails(self, mock_load):
        """Test that get_image_as_base64 returns None when storage load fails."""
        mock_load.return_value = None

        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "image_path": "documents/123/images/missing.jpg",
            "format": "jpeg",
        }

        result = get_image_as_base64(image_token)

        self.assertIsNone(result)

    def test_get_image_as_base64_prefers_inline_base64(self):
        """Test that base64_data is preferred over image_path when both exist."""
        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "base64_data": "aW5saW5lZGF0YQ==",  # "inlinedata" in base64
            "image_path": "documents/123/images/page_0_img_0.jpg",
            "format": "jpeg",
        }

        result = get_image_as_base64(image_token)

        # Should return inline data, not load from storage
        self.assertEqual(result, "aW5saW5lZGF0YQ==")

    def test_get_image_as_base64_returns_none_for_missing_data(self):
        """Test that get_image_as_base64 returns None when no image data."""
        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "format": "jpeg",
        }

        result = get_image_as_base64(image_token)

        self.assertIsNone(result)

    def test_get_image_data_url_returns_correct_format(self):
        """Test that get_image_data_url returns properly formatted data URL."""
        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "base64_data": "SGVsbG8gV29ybGQ=",
            "format": "jpeg",
        }

        result = get_image_data_url(image_token)

        self.assertEqual(result, "data:image/jpeg;base64,SGVsbG8gV29ybGQ=")

    def test_get_image_data_url_handles_png_format(self):
        """Test that get_image_data_url uses correct MIME type for PNG."""
        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "base64_data": "iVBORw0KGgo=",
            "format": "png",
        }

        result = get_image_data_url(image_token)

        assert result is not None
        self.assertTrue(result.startswith("data:image/png;base64,"))

    def test_get_image_data_url_returns_none_for_missing_data(self):
        """Test that get_image_data_url returns None when no image data."""
        image_token: Any = {
            "x": 100,
            "y": 100,
            "width": 50,
            "height": 50,
            "format": "jpeg",
        }

        result = get_image_data_url(image_token)

        self.assertIsNone(result)
