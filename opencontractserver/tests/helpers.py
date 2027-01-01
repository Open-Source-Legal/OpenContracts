"""
Shared test helpers for OpenContracts backend tests.
"""

import io
from collections.abc import Callable
from typing import Any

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


def submit_admin_form(client, row, /, **changes) -> None:
    """Send the admin form of ``row`` as the browser would, with ``changes``."""
    from django.db.models.fields.files import FieldFile
    from django.forms import MultiWidget
    from django.urls import reverse

    url = reverse(
        f"admin:{row._meta.app_label}_{row._meta.model_name}_change", args=(row.pk,)
    )
    page = client.get(url).context
    forms = [page["adminform"].form]
    for inline in page["inline_admin_formsets"]:
        forms += [inline.formset.management_form, *inline.formset.initial_forms]
    data = {}
    for field in (field for form in forms for field in form):
        value, widget = field.value(), field.field.widget
        if value is False or isinstance(value, FieldFile):
            continue
        if isinstance(widget, MultiWidget):
            for n, part in enumerate(widget.decompress(value) or []):
                data[f"{field.html_name}_{n}"] = part
        else:
            data[field.html_name] = value
    # A field that is left empty is sent as well.
    data = {name: "" if value is None else value for name, value in data.items()}
    response = client.post(url, data | changes)
    if response.status_code != 302:
        raise AssertionError(response.context["errors"])


def shown_rights(rows, user) -> dict:
    """What ``myPermissions`` says about each of ``rows``, listed together, by ID.

    Sets of actions, without the name of the model.
    """
    from types import SimpleNamespace

    from config.graphql.core.pages import as_page
    from config.graphql.core.permissions import resolve_my_permissions
    from opencontractserver.shared.services.authorization.actions import (
        from_codenames,
    )

    info = SimpleNamespace(context=SimpleNamespace(user=user))
    return {
        row.pk: from_codenames(resolve_my_permissions(row, info), row._meta.model_name)
        for row in as_page(rows)
    }


def run_while_uncommitted(first: Callable, second: Callable) -> Any:
    """What ``second`` returns, which starts before ``first`` is committed and waits.

    For a ``TransactionTestCase``. PostgreSQL only.
    """
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection, transaction

    def elsewhere():
        try:
            return second()
        finally:
            connection.close()

    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            first()
            waiting = pool.submit(elsewhere)
            wait_for_a_blocked_query()
            assert not waiting.done()
        return waiting.result(timeout=10)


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
