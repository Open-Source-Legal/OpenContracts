"""
Shared test helpers for OpenContracts backend tests.
"""

import io

from pypdf import PdfWriter


def make_test_pdf(num_pages: int) -> bytes:
    """Create a minimal valid PDF with the given number of blank pages."""
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def use_legacy_document_paths():
    """Reproduce pre-I1 rows inside the rollback transaction of a Django TestCase."""
    from django.db import connection

    from opencontractserver.documents.models import DocumentPath

    if not any(
        getattr(block, "_from_testcase", False) for block in connection.atomic_blocks
    ):
        raise RuntimeError("Legacy paths need Django TestCase rollback isolation")
    constraint = next(
        c for c in DocumentPath._meta.constraints if c.name == "one_corpus_per_document"
    )
    connection.check_constraints()
    with connection.schema_editor(atomic=False) as editor:
        editor.remove_constraint(DocumentPath, constraint)
