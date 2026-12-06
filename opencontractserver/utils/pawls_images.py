"""Read a document's stored PAWLs layer and the images its tokens point at.

Parsing and image extraction are Doc Chipper's
(``doc_chipper.utils.pdf_token_extraction``, see
``docs/pipelines/doc_chipper.md``). These helpers serve what reads the result
back: the LLM image tools and multimodal embedding.
"""

import base64
import json
import logging
from typing import TYPE_CHECKING, Any, Optional

from django.core.files.storage import default_storage

from opencontractserver.types.dicts import PawlsTokenPythonType
from opencontractserver.utils.compact_pawls import expand_pawls_pages

if TYPE_CHECKING:
    from opencontractserver.documents.models import Document

logger = logging.getLogger(__name__)


def load_pawls_data(document: "Document") -> Optional[list[dict[str, Any]]]:
    """
    Load PAWLs data from a document.

    This is a shared utility for loading PAWLs JSON from a document's
    pawls_parse_file field.

    Args:
        document: The Document instance.

    Returns:
        Parsed PAWLs data as list of page dicts, or None if unavailable.
    """
    pawls_file = document.pawls_parse_file
    if not pawls_file:
        return None

    try:
        pawls_file.open("r")
        try:
            raw_data = json.load(pawls_file)
        finally:
            pawls_file.close()
        return expand_pawls_pages(raw_data)
    except Exception as e:
        logger.error(f"Failed to load PAWLs data for document {document.pk}: {e}")
        return None


def _load_image_from_storage(image_path: str) -> Optional[bytes]:
    """
    Load image bytes from Django storage.

    Args:
        image_path: The storage path to the image.

    Returns:
        The raw image bytes, or None if loading fails.
    """
    try:
        with default_storage.open(image_path, "rb") as f:
            return f.read()

    except Exception as e:
        logger.warning(f"Failed to load image from storage '{image_path}': {e}")
        return None


def get_image_as_base64(
    image_token: PawlsTokenPythonType,
) -> Optional[str]:
    """
    Get the base64-encoded image data from a unified image token.

    This function retrieves image data for LLM consumption. It first checks for
    inline base64 data, then falls back to loading from storage if an image_path
    is provided.

    Image tokens are unified PawlsTokenPythonType with is_image=True. They may
    contain either base64_data (inline) or image_path (storage reference).

    Args:
        image_token: A unified PawlsTokenPythonType with is_image=True,
                    containing either base64_data or image_path.

    Returns:
        Base64-encoded image data string, or None if not available.
    """
    # First check for inline base64 data (small thumbnails, legacy)
    if "base64_data" in image_token and image_token["base64_data"]:
        return image_token["base64_data"]

    # Load from storage if image_path is provided (preferred method)
    if "image_path" in image_token and image_token["image_path"]:
        image_bytes = _load_image_from_storage(image_token["image_path"])
        if image_bytes:
            return base64.b64encode(image_bytes).decode("utf-8")
        else:
            logger.warning(
                f"Failed to load image from storage: {image_token['image_path']}"
            )
            return None

    return None


def get_image_data_url(
    image_token: PawlsTokenPythonType,
) -> Optional[str]:
    """
    Get the image as a data URL suitable for embedding in HTML or LLM prompts.

    Image tokens are unified PawlsTokenPythonType with is_image=True.

    Args:
        image_token: A unified PawlsTokenPythonType with is_image=True,
                    containing either base64_data or image_path.

    Returns:
        Data URL string (e.g., "data:image/jpeg;base64,..."), or None if not available.
    """
    base64_data = get_image_as_base64(image_token)
    if not base64_data:
        return None

    img_format = image_token.get("format", "jpeg")
    mime_type = f"image/{img_format}"

    return f"data:{mime_type};base64,{base64_data}"
