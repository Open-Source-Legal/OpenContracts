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


def file_in_corpus(corpus, *documents) -> None:
    """File ``documents`` in ``corpus`` as they are, without making copies of them."""
    from opencontractserver.documents.models import DocumentPath

    for document in documents:
        DocumentPath.objects.create(
            document=document,
            corpus=corpus,
            creator=corpus.creator,
            path=f"/{document.pk}",
            version_number=1,
        )


def answer_as(user, query: str, /, **variables) -> dict:
    """Run a GraphQL operation as ``user`` and return ``data`` and ``errors``."""
    from django.test import RequestFactory

    from config.graphql.schema import schema
    from config.graphql.testing import Client

    request = RequestFactory().post("/graphql/")
    request.user = user
    return Client(schema).execute(query, variables=variables, context_value=request)


def execute_as(user, query: str, /, **variables) -> dict:
    """``answer_as``, and return ``data``, or raise on errors."""
    result = answer_as(user, query, **variables)
    if result.get("errors"):
        raise AssertionError(result["errors"])
    return result["data"]


def wait_for_a_blocked_query(timeout: float = 10) -> None:
    """Return once another connection waits for a lock. PostgreSQL only."""
    import time

    from django.db import connection

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            # A transaction keeps its first look at pg_stat_activity, and the other
            # connection may be younger than that.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE NOT granted AND pid IN "
                "(SELECT pid FROM pg_stat_activity WHERE datname = current_database())"
            )
            if cursor.fetchone()[0]:
                return
        time.sleep(0.01)
    raise AssertionError("no other connection is waiting for a lock")
