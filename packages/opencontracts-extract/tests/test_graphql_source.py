"""``OpenContractsGraphQLSource`` against the fake server (real SDL execution)."""

from __future__ import annotations

import base64

import httpx
import pytest
from fake_opencontracts import API_HOST, STORAGE_HOST, TOKEN, FakeOpenContracts

from conftest import requires_golden_schema
from oc_extract.constants import DEFAULT_EXTRACT_TASK_NAME
from oc_extract.sources import (
    DocumentSelection,
    NotFoundError,
    OpenContractsGraphQLSource,
    SourceError,
)
from oc_extract.sources.graphql import graphql_endpoint, to_global_id

pytestmark = requires_golden_schema
API_URL = f"http://{API_HOST}"


def source_for(server: FakeOpenContracts, **kwargs) -> OpenContractsGraphQLSource:
    kwargs.setdefault("token", TOKEN)
    kwargs.setdefault("retry_backoff", 0)
    return OpenContractsGraphQLSource(API_URL, http_client=server.client(), **kwargs)


@pytest.mark.parametrize(
    "given, expected",
    [
        ("https://oc.example.com", "https://oc.example.com/graphql/"),
        ("https://oc.example.com/", "https://oc.example.com/graphql/"),
        ("https://oc.example.com/graphql", "https://oc.example.com/graphql/"),
        ("https://oc.example.com/graphql/", "https://oc.example.com/graphql/"),
        ("https://oc.example.com/api/graphql", "https://oc.example.com/api/graphql/"),
    ],
)
def test_endpoint_normalisation(given, expected):
    assert graphql_endpoint(given) == expected


def test_numeric_ids_become_relay_ids_and_global_ids_pass_through():
    encoded = to_global_id("FieldsetType", "12")
    assert base64.b64decode(encoded) == b"FieldsetType:12"
    assert to_global_id("FieldsetType", encoded) == encoded


def test_unknown_auth_scheme_is_rejected():
    with pytest.raises(ValueError, match="auth_scheme"):
        OpenContractsGraphQLSource(API_URL, auth_scheme="Basic")


async def test_fieldset_columns_by_numeric_pk(fake_server):
    async with source_for(fake_server) as source:
        fieldset = await source.get_fieldset("1")
    assert fieldset.id == fake_server.gid("FieldsetType", "fs-nda")
    assert fieldset.name == "NDA Key Terms"
    by_name = {c.name: c for c in fieldset.columns}
    assert by_name["Parties"].extract_is_list is True
    assert by_name["Governing Law"].match_text.startswith("the State of New York|||")
    assert by_name["Reviewer Notes"].is_manual_entry is True
    assert by_name["Term (Years)"].task_name == DEFAULT_EXTRACT_TASK_NAME
    assert by_name["Clause Risk Score"].task_name == "myfirm.tasks.risk_score_task"
    request = fake_server.requests[0]
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.url.path == "/graphql/"


async def test_corpus_documents_are_paginated(bundle):
    server = FakeOpenContracts(bundle, page_cap=1)
    async with source_for(server, page_size=1) as source:
        documents = await source.list_documents(
            DocumentSelection(corpus_id=server.gid("CorpusType", "corpus-ndas"))
        )
    assert [d.title for d in documents] == [
        "Acme / Globex Mutual NDA",
        "Initech Supplier NDA",
    ]
    assert documents[0].text_url.startswith("/media/documents/")
    assert documents[1].text_url is None
    pages = [v for name, v in server.operations if name == "OcExtractCorpusDocuments"]
    assert [p["after"] is None for p in pages] == [True, False]


async def test_documents_by_id_are_alias_batched(fake_server):
    ids = [
        fake_server.gid("DocumentType", d) for d in ("doc-initech", "doc-acme-globex")
    ]
    async with source_for(fake_server, page_size=1) as source:
        documents = await source.list_documents(
            DocumentSelection(document_ids=tuple(ids))
        )
        assert [d.id for d in documents] == ids
        with pytest.raises(NotFoundError, match="Documents not found"):
            await source.list_documents(DocumentSelection(document_ids=("999",)))
    batches = [n for n, _ in fake_server.operations if n == "OcExtractDocuments"]
    assert len(batches) == 3


async def test_annotations_carry_hierarchy_labels_and_corpus_scope(fake_server):
    async with source_for(fake_server) as source:
        [document] = await source.list_documents(DocumentSelection(document_ids=("1",)))
        scoped = await source.get_annotations(
            document, fake_server.gid("CorpusType", "corpus-ndas")
        )
        unscoped = await source.get_annotations(document, None)
    by_id = {a.id: a for a in scoped}
    clause = by_id[fake_server.gid("AnnotationType", "a-gl-clause")]
    assert clause.structural is False
    assert clause.label == "Governing Law Clause"
    assert clause.parent_id == fake_server.gid("AnnotationType", "a-s3-1")
    title = by_id[fake_server.gid("AnnotationType", "a-title")]
    assert title.parent_id is None and title.structural is True
    assert clause.id not in {a.id for a in unscoped}
    assert len(unscoped) == len(scoped) - 1


async def test_relative_text_url_is_fetched_with_auth(fake_server):
    async with source_for(fake_server) as source:
        [document] = await source.list_documents(DocumentSelection(document_ids=("1",)))
        text = await source.get_document_text(document)
    assert text.startswith("MUTUAL NON-DISCLOSURE AGREEMENT")
    media = fake_server.requests[-1]
    assert (media.url.host, media.url.path) == (API_HOST, "/media/documents/1.txt")
    assert media.headers["Authorization"] == f"Bearer {TOKEN}"


async def test_signed_storage_urls_never_receive_the_token(bundle):
    server = FakeOpenContracts(bundle, text_url_style="signed")
    async with source_for(server) as source:
        [document] = await source.list_documents(DocumentSelection(document_ids=("1",)))
        assert "Effective Date" in await source.get_document_text(document)
    media = server.requests[-1]
    assert media.url.host == STORAGE_HOST
    assert "Authorization" not in media.headers


async def test_documents_without_text_return_empty(fake_server):
    async with source_for(fake_server) as source:
        [document] = await source.list_documents(DocumentSelection(document_ids=("2",)))
        assert await source.get_document_text(document) == ""


async def test_extract_target(fake_server):
    async with source_for(fake_server) as source:
        target = await source.get_extract("1")
    assert target.fieldset_id == fake_server.gid("FieldsetType", "fs-nda")
    assert target.corpus_id == fake_server.gid("CorpusType", "corpus-ndas")
    assert [d.title for d in target.documents] == ["Acme / Globex Mutual NDA"]


async def test_semantic_search_is_scoped_to_document_and_corpus(fake_server):
    async with source_for(fake_server) as source:
        [document] = await source.list_documents(DocumentSelection(document_ids=("1",)))
        hits = await source.semantic_search(
            document, "laws of the State of Delaware", corpus_id="1", limit=1000
        )
    assert hits[0][0] == fake_server.gid("AnnotationType", "a-gl-clause")
    name, variables = fake_server.operations[-1]
    assert name == "OcExtractSemanticSearch"
    assert variables["documentId"] == document.id
    assert variables["corpusId"] == fake_server.gid("CorpusType", "corpus-ndas")
    assert variables["limit"] == 200  # clamped to the server maximum


async def test_semantic_search_can_be_disabled(fake_server):
    async with source_for(fake_server, semantic_search=False) as source:
        assert source.supports_semantic_search is False
        with pytest.raises(NotImplementedError):
            await source.semantic_search(None, "q", corpus_id=None, limit=1)


async def test_transient_failures_are_retried(fake_server):
    fake_server.fail_with = [503, 502]
    async with source_for(fake_server) as source:
        fieldset = await source.get_fieldset("1")
    assert fieldset.name == "NDA Key Terms"
    assert len(fake_server.requests) == 3


async def test_retries_are_bounded(fake_server):
    fake_server.fail_with = [503] * 10
    async with source_for(fake_server, max_retries=2) as source:
        with pytest.raises(SourceError, match="HTTP 503"):
            await source.get_fieldset("1")
    assert len(fake_server.requests) == 3


async def test_transport_errors_are_retried_then_raised():
    attempts = []

    def refuse(request):
        attempts.append(request)
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    async with OpenContractsGraphQLSource(
        API_URL, http_client=client, max_retries=1, retry_backoff=0
    ) as source:
        with pytest.raises(SourceError, match="connection refused"):
            await source.get_fieldset("1")
    assert len(attempts) == 2


async def test_auth_failures(fake_server):
    async with source_for(fake_server, token="forged") as source:
        with pytest.raises(SourceError, match="Error decoding signature"):
            await source.get_fieldset("1")
    # Anonymous callers see nothing — reported as not found, as the server does.
    async with source_for(fake_server, token=None) as source:
        with pytest.raises(NotFoundError):
            await source.get_fieldset("1")
    assert "Authorization" not in fake_server.requests[-1].headers


@pytest.mark.parametrize("status", [401, 403])
async def test_http_auth_rejections(fake_server, status):
    fake_server.fail_with = [status]
    async with source_for(fake_server) as source:
        with pytest.raises(SourceError, match="Authentication failed"):
            await source.get_fieldset("1")


async def test_graphql_and_payload_errors(fake_server):
    fake_server.broken_documents.add("doc-acme-globex")
    async with source_for(fake_server) as source:
        [document] = await source.list_documents(DocumentSelection(document_ids=("1",)))
        with pytest.raises(SourceError, match="Annotation service unavailable"):
            await source.get_annotations(document, None)
        with pytest.raises(SourceError, match="Cannot query field"):
            await source.execute("query { fieldset(id: 1) { nope } }")
        with pytest.raises(NotFoundError):
            await source.get_extract("999")

    def html(request):
        return httpx.Response(200, text="<html>login</html>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(html))
    async with OpenContractsGraphQLSource(API_URL, http_client=client) as source:
        with pytest.raises(SourceError, match="Non-JSON"):
            await source.get_fieldset("1")
