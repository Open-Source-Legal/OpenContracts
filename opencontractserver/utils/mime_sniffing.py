"""What type a file is, read from its first bytes.

Upload checks compare the answer with an allow-list, so a wrong answer lets a
file in or keeps one out. The rules are therefore exact signatures and cover
what those checks need: the types OpenContracts accepts, and the common types
it must name when it refuses them. Text has no signature; callers ask
``utils/files.py::is_plaintext_content`` about a file this module cannot name.
"""

import re

from opencontractserver.constants.document_processing import (
    DOCX_MIME_TYPE,
    MIME_SNIFF_BYTES,
    PDF_MIME_TYPE,
    PPTX_MIME_TYPE,
    XLSX_MIME_TYPE,
    ZIP_MAGIC_PREFIXES,
    ZIP_MIME_TYPE,
)

_BYTE_ORDER_MARK = b"\xef\xbb\xbf"

# A file is of a type when it has every one of its (offset, bytes) pairs.
# ``BM`` and ``MZ`` also begin ordinary sentences, so those two need the zeros
# their headers reserve, which text never contains. RTF, PostScript and ``ar``
# files are mostly printable: without an entry they would pass as plain text.
_SIGNATURES: tuple[tuple[str, tuple[tuple[int, bytes], ...]], ...] = (
    ("image/png", ((0, b"\x89PNG\r\n\x1a\n"),)),
    ("image/jpeg", ((0, b"\xff\xd8\xff"),)),
    ("image/gif", ((0, b"GIF8"),)),
    ("image/webp", ((0, b"RIFF"), (8, b"WEBP"))),
    ("image/tiff", ((0, b"II*\x00"),)),
    ("image/tiff", ((0, b"MM\x00*"),)),
    ("image/bmp", ((0, b"BM"), (6, bytes(4)))),
    ("application/rtf", ((0, rb"{\rtf"),)),
    ("application/postscript", ((0, b"%!"),)),
    ("application/x-archive", ((0, b"!<arch>\n"),)),
    ("application/x-ole-storage", ((0, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),)),
    ("application/gzip", ((0, b"\x1f\x8b\x08"),)),
    ("application/x-7z-compressed", ((0, b"7z\xbc\xaf\x27\x1c"),)),
    ("application/x-executable", ((0, b"\x7fELF"),)),
    ("application/x-msdownload", ((0, b"MZ"), (0x1C, bytes(8)))),
)

# An Office document is a ZIP. Each member has a local header: the signature,
# 26 bytes of fields, then its name. The first member tells an Office document
# from another archive, and the folder of its main part tells which one it is.
_ZIP_MEMBER = rb"PK\x03\x04.{26}"
_OFFICE_FIRST_MEMBER = re.compile(
    _ZIP_MEMBER + rb"(?:\[Content_Types\]\.xml|_rels/\.rels|docProps/|word/|ppt/|xl/)",
    re.DOTALL,
)
_OFFICE_MAIN_FOLDER = re.compile(_ZIP_MEMBER + rb"(word|ppt|xl)/", re.DOTALL)
_OFFICE_MIME_TYPES = {
    b"word": DOCX_MIME_TYPE,
    b"ppt": PPTX_MIME_TYPE,
    b"xl": XLSX_MIME_TYPE,
}


def _sniff_zip(head: bytes) -> str:
    if _OFFICE_FIRST_MEMBER.match(head):
        main_folder = _OFFICE_MAIN_FOLDER.search(head)
        if main_folder:
            return _OFFICE_MIME_TYPES[main_folder.group(1)]
    return ZIP_MIME_TYPE


def sniff_mime_type(data: bytes) -> str | None:
    """The MIME type of ``data``, or ``None`` for text and unknown formats.

    Only the first ``MIME_SNIFF_BYTES`` are read, so the header of a streamed
    upload gets the same answer as the whole file.
    """
    head = data[:MIME_SNIFF_BYTES]
    if head.removeprefix(_BYTE_ORDER_MARK).startswith(b"%PDF"):
        return PDF_MIME_TYPE
    if head.startswith(ZIP_MAGIC_PREFIXES):
        return _sniff_zip(head)
    for mime_type, parts in _SIGNATURES:
        if all(head.startswith(magic, offset) for offset, magic in parts):
            return mime_type
    return None
