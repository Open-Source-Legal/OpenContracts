"""
Dynamic discovery endpoints for crawlers and AI agents.

Serves robots.txt, llms.txt, llms-full.txt, sitemap.xml,
.well-known/mcp.json, and a RESTful search API with live data
from the database.
"""

import json
import logging
from xml.etree.ElementTree import Element, SubElement, tostring

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.cache import cache_page
from django.views.decorators.http import require_GET

from config.ratelimit.decorators import view_ratelimit
from config.ratelimit.rates import RateLimits
from config.telemetry import record_event
from opencontractserver.constants.discovery import (
    DISCOVERY_CACHE_SECONDS,
    MAX_PUBLIC_CORPUSES,
    MAX_SEARCH_RESULTS,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.QuerySets import is_live
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.corpuses import covered_paths
from opencontractserver.shared.slug_utils import format_corpus_address

try:
    from opencontractserver.mcp.config import RATE_LIMIT_REQUESTS
except ImportError:
    RATE_LIMIT_REQUESTS = 100

logger = logging.getLogger(__name__)

# Standardized human-readable rate limit string for all discovery endpoints
RATE_LIMIT_DISPLAY = f"{RATE_LIMIT_REQUESTS} requests/minute per IP"

# Shared by llms.txt and llms-full.txt.
CREATOR_SLUG_PARAMETER = (
    "- creator_slug (string, optional): Creator of the corpus, from "
    "`list_public_corpuses`. Needed when several corpuses have the slug"
)
DOCUMENT_CREATOR_SLUG_PARAMETER = (
    "- document_creator_slug (string, optional): Creator of the document, from "
    "`list_documents`. Needed when several documents in the corpus have the slug"
)
SLUGS_IN_URIS_NOTE = (
    "Write `{creator_slug}/{corpus_slug}` in place of `{corpus_slug}` to name one "
    "corpus. The corpus slug alone means your own corpus, or else the only one "
    "you can access with that slug. Write `{document_creator_slug}:{document_slug}` "
    "in place of `{document_slug}` when several documents in the corpus have the slug."
)

# Budget for ``/api/search/``, which can embed a query on every request.
# Read once at import, because ``view_ratelimit`` takes a fixed rate.
SEARCH_API_RATE = RateLimits.READ_MEDIUM


def _record_discovery_event(endpoint: str, request: HttpRequest) -> None:
    """Fire a PostHog event for a discovery endpoint hit."""
    try:
        user_agent = request.META.get("HTTP_USER_AGENT", "")
        record_event(
            "discovery_endpoint_served",
            {
                "endpoint": endpoint,
                "user_agent": user_agent,
            },
        )
    except Exception:
        pass


def _get_base_url(request: HttpRequest) -> str:
    """Derive the canonical base URL from the request."""
    scheme = "https" if request.is_secure() else "http"
    host = request.get_host()
    return f"{scheme}://{host}"


def _sanitize_markdown_title(title: str) -> str:
    """Strip leading '#' characters from a title to prevent Markdown injection."""
    return title.lstrip("#").strip()


def _get_public_corpus_queryset():
    """Return a queryset of public corpuses visible to anonymous users.

    The queryset is annotated with ``active_document_count`` and capped at
    ``MAX_PUBLIC_CORPUSES`` to prevent unbounded memory usage.
    """
    anonymous = AnonymousUser()
    return (
        BaseService.filter_visible(Corpus, anonymous)
        .annotate(
            active_document_count=Count(
                "document_paths",
                filter=is_live("document_paths__"),
                distinct=True,
            )
        )
        .order_by("-created")[:MAX_PUBLIC_CORPUSES]
    )


def _get_public_corpuses() -> list[dict]:
    """Return summary dicts for public corpuses visible to anonymous users."""
    return [
        {
            "slug": corpus.slug,
            "creator_slug": corpus.creator.slug,
            "address": format_corpus_address(corpus.slug, corpus.creator.slug),
            "title": corpus.title,
            "description": corpus.description or "",
            "document_count": corpus.active_document_count,
        }
        for corpus in _get_public_corpus_queryset()
    ]


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------
@require_GET
@cache_page(DISCOVERY_CACHE_SECONDS)
def robots_txt(request: HttpRequest) -> HttpResponse:
    base_url = _get_base_url(request)
    lines = [
        "# https://www.robotstxt.org/robotstxt.html",
        "",
        "# Default: allow all crawlers",
        "User-agent: *",
        "Disallow:",
        "",
        "# AI crawlers — explicitly welcomed",
        "User-agent: GPTBot",
        "Allow: /",
        "",
        "User-agent: ChatGPT-User",
        "Allow: /",
        "",
        "User-agent: ClaudeBot",
        "Allow: /",
        "",
        "User-agent: anthropic-ai",
        "Allow: /",
        "",
        "User-agent: Google-Extended",
        "Allow: /",
        "",
        "User-agent: PerplexityBot",
        "Allow: /",
        "",
        "User-agent: Bytespider",
        "Allow: /",
        "",
        "User-agent: cohere-ai",
        "Allow: /",
        "",
        "# AI agent documentation (see https://llmstxt.org)",
        f"# LLM instructions: {base_url}/llms.txt",
        f"# Full API reference: {base_url}/llms-full.txt",
        "",
        "# Sitemaps",
        f"Sitemap: {base_url}/sitemap.xml",
        "",
    ]
    _record_discovery_event("robots_txt", request)
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


# ---------------------------------------------------------------------------
# llms.txt
# ---------------------------------------------------------------------------
@require_GET
@cache_page(DISCOVERY_CACHE_SECONDS)
def llms_txt(request: HttpRequest) -> HttpResponse:
    base_url = _get_base_url(request)
    corpuses = _get_public_corpuses()

    lines = [
        "# cite",
        "",
        (
            "> cite is the citation layer for agentic workflows: an open citation "
            "graph that humans and AI agents can read, reason over, and contribute "
            "back to. Documents are nodes, citations are edges, annotations are how "
            "humans and agents build the graph together. This instance exposes a "
            "Model Context Protocol (MCP) endpoint so agents can traverse the graph "
            "and cite the spans they pulled from. Released as OpenContracts since "
            "2019; rebranded as cite for the v3 release line."
        ),
        "",
        "## MCP Server",
        "",
        (
            "This instance exposes a read-only MCP server that AI agents can "
            "connect to for accessing public corpuses, documents, annotations, "
            "and discussion threads."
        ),
        "",
        f"- Endpoint (global): {base_url}/mcp/",
        (
            f"- Endpoint (corpus-scoped): "
            f"{base_url}/mcp/corpus/{{creator_slug}}/{{corpus_slug}}/"
        ),
        "- Protocol: JSON-RPC 2.0 (MCP spec 2025-03-26)",
        "- Auth: None required (public data only)",
        f"- Rate limit: {RATE_LIMIT_DISPLAY}",
        "",
        "### Connecting",
        "",
        "Use any MCP-compatible client. For Claude Desktop, add to config:",
        "",
        "```json",
        "{",
        '  "mcpServers": {',
        '    "cite": {',
        '      "command": "npx",',
        f'      "args": ["mcp-remote", "{base_url}/mcp/"]',
        "    }",
        "  }",
        "}",
        "```",
        "",
        "### Available Tools",
        "",
        "- `list_public_corpuses`: List all public corpuses (paginated, searchable)",
        "- `get_corpus_memory`: Get a corpus's shared memory",
        "- `get_my_corpus_notes`: Get your own private notes on a corpus, if signed in",
        "- `list_documents`: List documents in a corpus",
        "- `get_document_text`: Get full extracted text from a document",
        "- `list_annotations`: List annotations on a document (filter by page or label)",
        "- `search_corpus`: Semantic vector search within a corpus",
        "- `list_threads`: List discussion threads in a corpus",
        "- `get_thread_messages`: Get messages in a thread (flat or hierarchical)",
        "",
        (
            "Corpus slugs are unique per creator only. Pass the `creator_slug` and "
            "`slug` of a corpus together to name it. The same goes for the "
            "`document_creator_slug` and `slug` of a document in a corpus."
        ),
        "",
        "### Available Resources (URI-based)",
        "",
        "- `corpus://{corpus_slug}` - Corpus metadata",
        "- `document://{corpus_slug}/{document_slug}` - Document with text",
        "- `annotation://{corpus_slug}/{document_slug}/{annotation_id}` - Annotation details",
        "- `thread://{corpus_slug}/threads/{thread_id}` - Discussion thread",
        "",
        SLUGS_IN_URIS_NOTE,
        "",
        "## REST Search API",
        "",
        (
            f"A simple JSON search endpoint at `{base_url}/api/search/?q=QUERY` "
            "is available for crawlers and lightweight integrations."
        ),
        "",
    ]

    # Dynamic corpus listing
    if corpuses:
        lines.append("## Available Collections")
        lines.append("")
        for c in corpuses:
            slug = c["slug"]
            creator_slug = c["creator_slug"]
            title = _sanitize_markdown_title(c["title"])
            doc_count = c["document_count"]
            desc = (c["description"] or "").replace("\n", " ").replace("\r", "")
            # Truncate long descriptions to keep llms.txt concise
            if len(desc) > 120:
                desc = desc[:117] + "..."
            entry = (
                f"- **{title}** (slug: `{slug}`, creator_slug: `{creator_slug}`, "
                f"{doc_count} documents)"
            )
            if desc:
                entry += f": {desc}"
            lines.append(entry)
        lines.append("")

    lines.extend(
        [
            "## Links",
            "",
            f"- [Full MCP documentation]({base_url}/llms-full.txt)",
            "- [Source code](https://github.com/Open-Source-Legal/cite)",
            "- [Project home](https://cite.opensource.legal)",
            "",
        ]
    )
    _record_discovery_event("llms_txt", request)
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


# ---------------------------------------------------------------------------
# llms-full.txt
# ---------------------------------------------------------------------------
@require_GET
@cache_page(DISCOVERY_CACHE_SECONDS)
def llms_full_txt(request: HttpRequest) -> HttpResponse:
    base_url = _get_base_url(request)
    corpuses = _get_public_corpuses()

    lines = [
        "# cite - Full MCP Documentation",
        "",
        (
            "> cite is the citation layer for agentic workflows: an open citation "
            "graph of documents, annotations, and the edges between them. It exposes "
            "a Model Context Protocol (MCP) server so agents can list corpuses, "
            "search documents and annotations, and follow citation edges. Released "
            "as OpenContracts since 2019; rebranded as cite for the v3 release line."
        ),
        "",
        "## MCP Server Overview",
        "",
        (
            "cite exposes a read-only MCP server so that AI assistants can "
            "access public corpuses, documents, annotations, and discussion threads "
            "without authentication."
        ),
        "",
        f"- Global endpoint: {base_url}/mcp/",
        (
            f"- Corpus-scoped endpoint: "
            f"{base_url}/mcp/corpus/{{creator_slug}}/{{corpus_slug}}/"
        ),
        "- Protocol: JSON-RPC 2.0 (MCP specification 2025-03-26)",
        "- Transport: Streamable HTTP (recommended), SSE (deprecated)",
        "- Authentication: None required (public data only)",
        f"- Rate limit: {RATE_LIMIT_DISPLAY}",
        "- Security: Read-only, slug-based identifiers, no internal IDs exposed",
        "",
        "## Connecting",
        "",
        "### Claude Desktop (Global Access)",
        "",
        "Add to `~/.config/Claude/claude_desktop_config.json`:",
        "",
        "```json",
        "{",
        '  "mcpServers": {',
        '    "cite": {',
        '      "command": "npx",',
        f'      "args": ["mcp-remote", "{base_url}/mcp/"]',
        "    }",
        "  }",
        "}",
        "```",
        "",
        "### Claude Desktop (Corpus-Scoped)",
        "",
        "```json",
        "{",
        '  "mcpServers": {',
        '    "my-corpus": {',
        '      "command": "npx",',
        (
            f'      "args": ["mcp-remote", '
            f'"{base_url}/mcp/corpus/CREATOR_SLUG/MY_CORPUS_SLUG/"]'
        ),
        "    }",
        "  }",
        "}",
        "```",
        "",
        "### Direct HTTP (curl)",
        "",
        "```bash",
        f"curl -X POST {base_url}/mcp/ \\",
        '  -H "Content-Type: application/json" \\',
        '  -H "Accept: application/json, text/event-stream" \\',
        """  -d '{"jsonrpc": "2.0", "method": "tools/list", "id": 1}'""",
        "```",
        "",
        "## Tools Reference",
        "",
        "### list_public_corpuses",
        "",
        "List public corpuses visible to anonymous users.",
        "",
        "Parameters:",
        "- limit (int, default 20, max 100): Number of results",
        "- offset (int, default 0): Pagination offset",
        "- search (string, optional): Filter by title or description",
        "",
        (
            "Returns: { total_count, corpuses: [{ slug, creator_slug, title, "
            "description, document_count, created }] }"
        ),
        "",
        "Example request:",
        "```json",
        "{",
        '  "jsonrpc": "2.0",',
        '  "method": "tools/call",',
        '  "params": {',
        '    "name": "list_public_corpuses",',
        '    "arguments": { "limit": 10 }',
        "  },",
        '  "id": 1',
        "}",
        "```",
        "",
        "### get_corpus_memory",
        "",
        (
            "Get what earlier work on a corpus taught: the shared memory its "
            "editors keep."
        ),
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "",
        (
            "Returns: { corpus_slug, memory_enabled, shared_memory: { about, "
            "content } }. shared_memory is null when memory is off."
        ),
        "",
        "### get_my_corpus_notes",
        "",
        "Get the signed-in user's own private notes on a corpus.",
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "",
        (
            "Returns: { corpus_slug, memory_enabled, personal_memory: { about, "
            "content } }. personal_memory is null when memory is off and for an "
            "anonymous caller."
        ),
        "",
        "### list_documents",
        "",
        "List documents in a public corpus.",
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "- limit (int, default 50, max 100): Number of results",
        "- offset (int, default 0): Pagination offset",
        "- search (string, optional): Filter by title or description",
        "",
        (
            "Returns: { total_count, documents: [{ slug, document_creator_slug, "
            "title, description, file_type, page_count, created }] }"
        ),
        "",
        "### get_document_text",
        "",
        "Retrieve full extracted text from a document.",
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "- document_slug (string, required): Document identifier",
        DOCUMENT_CREATOR_SLUG_PARAMETER,
        "",
        "Returns: { document_slug, document_creator_slug, page_count, text }",
        "",
        "### list_annotations",
        "",
        "List annotations on a document with optional filtering.",
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "- document_slug (string, required): Document identifier",
        DOCUMENT_CREATOR_SLUG_PARAMETER,
        "- page (int, optional): Filter by page number",
        "- label_text (string, optional): Filter by label text",
        "- limit (int, default 100, max 100): Number of results",
        "- offset (int, default 0): Pagination offset",
        "",
        (
            "Returns: { total_count, annotations: [{ id, page, raw_text, "
            "annotation_label: { text, color, label_type }, structural, created }] }"
        ),
        "",
        "### search_corpus",
        "",
        (
            "Semantic vector search within a corpus. Falls back to text search "
            "if embeddings are unavailable."
        ),
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "- query (string, required): Search query text",
        "- limit (int, default 10, max 50): Number of results",
        "",
        (
            "Returns: { query, results: [{ type (passage or block), document_slug, "
            "document_creator_slug, document_title, page, text, similarity_score }] }"
        ),
        "",
        "### list_threads",
        "",
        "List discussion threads in a corpus or document.",
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "- document_slug (string, optional): Filter to a specific document",
        DOCUMENT_CREATOR_SLUG_PARAMETER,
        "- limit (int, default 20, max 100): Number of results",
        "- offset (int, default 0): Pagination offset",
        "",
        (
            "Returns: { total_count, threads: [{ id, title, message_count, "
            "is_pinned, is_locked }] }"
        ),
        "",
        "### get_thread_messages",
        "",
        "Retrieve all messages in a thread.",
        "",
        "Parameters:",
        "- corpus_slug (string, required): Corpus identifier",
        CREATOR_SLUG_PARAMETER,
        "- thread_id (int, required): Thread identifier",
        "- flatten (bool, default false): Return flat list instead of tree",
        "",
        (
            "Returns: { thread_id, title, messages: [{ id, content, author, "
            "created_at, replies? }] }"
        ),
        "",
        "## Resources Reference",
        "",
        (
            "Resources use URI patterns for direct content access via the "
            "`resources/read` method."
        ),
        "",
        SLUGS_IN_URIS_NOTE,
        "",
        "### corpus://{corpus_slug}",
        "",
        (
            "Corpus metadata including title, description, document count, "
            "label set, and timestamps."
        ),
        "",
        "### document://{corpus_slug}/{document_slug}",
        "",
        (
            "Document metadata and full extracted text. Returns JSON with fields: "
            "slug, document_creator_slug, title, description, file_type, "
            "page_count, text_preview "
            "(first 500 characters of extracted text), full_text (complete "
            "extracted text), created (ISO 8601 timestamp), corpus (corpus slug), "
            "corpus_creator_slug. "
            "The text_preview field is useful for quick inspection without "
            "consuming the full text, which can be large."
        ),
        "",
        "### annotation://{corpus_slug}/{document_slug}/{annotation_id}",
        "",
        (
            "Annotation details including raw text, label, page number, "
            "bounding box coordinates, and created timestamp."
        ),
        "",
        "### thread://{corpus_slug}/threads/{thread_id}",
        "",
        "Discussion thread with hierarchical message tree.",
        "",
        "Example:",
        "```json",
        "{",
        '  "jsonrpc": "2.0",',
        '  "method": "resources/read",',
        '  "params": { "uri": "document://jane-doe/my-corpus/contract-2024" },',
        '  "id": 1',
        "}",
        "```",
        "",
        "## REST Search API",
        "",
        (
            f"A lightweight JSON search endpoint is available at "
            f"`{base_url}/api/search/` for crawlers and integrations that "
            "prefer simple HTTP GET over GraphQL or MCP."
        ),
        "",
        "### GET /api/search/",
        "",
        "Parameters (query string):",
        "- q (string, required): Search query text",
        "- corpus (string, optional): Corpus slug to scope the search",
        (
            "- creator (string, optional): Slug of the creator of that corpus. "
            "Without it, HTTP 409 when several public corpuses have the slug"
        ),
        "- limit (int, optional, default 10, max 50): Number of results",
        "",
        f"Rate limit: `{SEARCH_API_RATE}` per IP. HTTP 429 when exceeded.",
        "",
        "Example:",
        "```bash",
        (
            f"curl '{base_url}/api/search/?q=indemnification&creator=jane-doe"
            "&corpus=my-corpus&limit=5'"
        ),
        "```",
        "",
        (
            "Returns: { query, corpus?, creator?, results: [{ type, slug, "
            "creator_slug (corpus results), title, description, "
            "similarity_score }] }"
        ),
        "",
        (
            "When a corpus is specified, semantic vector search is attempted "
            "first and falls back to text matching. Without a corpus, the "
            "endpoint searches across all public corpus titles/descriptions "
            "and document titles/descriptions."
        ),
        "",
        "## Corpus-Scoped Endpoints",
        "",
        (
            f"When using `{base_url}/mcp/corpus/{{creator_slug}}/{{corpus_slug}}/`, "
            "the corpus is automatically injected into all tool calls. The "
            "`list_public_corpuses` tool is replaced by "
            "`get_corpus_info` which returns detailed information about the "
            "scoped corpus."
        ),
        "",
        (
            "Scoped endpoints are ideal for sharing - the URL contains the "
            "corpus context, so collaborators do not need to know the corpus slug."
        ),
        "",
        (
            f"The older form `{base_url}/mcp/corpus/{{corpus_slug}}/` leads to your "
            "own corpus with that slug, or else to the only one you can access. It "
            "returns HTTP 409 when several other people's corpuses match."
        ),
        "",
    ]

    # Dynamic corpus listing
    if corpuses:
        lines.append("## Available Collections")
        lines.append("")
        lines.append(
            "The following public corpuses are currently available on this instance:"
        )
        lines.append("")
        for c in corpuses:
            slug = c["slug"]
            title = _sanitize_markdown_title(c["title"])
            doc_count = c["document_count"]
            desc = (c["description"] or "").replace("\n", " ").replace("\r", "")
            lines.append(f"### {title}")
            lines.append("")
            lines.append(f"- Slug: `{slug}`")
            lines.append(f"- Creator slug: `{c['creator_slug']}`")
            lines.append(f"- Documents: {doc_count}")
            if desc:
                lines.append(f"- Description: {desc}")
            lines.append(
                f"- Corpus-scoped MCP: `{base_url}/mcp/corpus/{c['address']}/`"
            )
            lines.append("")

    lines.extend(
        [
            "## Architecture",
            "",
            "```",
            "MCP Client  <--JSON-RPC 2.0-->  ASGI Router (/mcp/*)",
            "                                     |",
            "                            +--------+--------+",
            "                            |                 |",
            "                    Global Server     Corpus-Scoped Server",
            "                    (all corpuses)    (single corpus, cached)",
            "                            |                 |",
            "                            +--------+--------+",
            "                                     |",
            "                              Django ORM",
            "                          visible_to_user()",
            "                           (AnonymousUser)",
            "```",
            "",
            "## Links",
            "",
            "- [Source code](https://github.com/Open-Source-Legal/cite)",
            "- [Project home](https://cite.opensource.legal)",
            "- [MCP specification](https://modelcontextprotocol.io)",
            "",
        ]
    )
    _record_discovery_event("llms_full_txt", request)
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


# ---------------------------------------------------------------------------
# sitemap.xml
# ---------------------------------------------------------------------------
@require_GET
@cache_page(DISCOVERY_CACHE_SECONDS)
def sitemap_xml(request: HttpRequest) -> HttpResponse:
    """Generate an XML sitemap listing public corpuses and their documents."""
    base_url = _get_base_url(request)

    urlset = Element("urlset")
    urlset.set("xmlns", "http://www.sitemaps.org/schemas/sitemap/0.9")

    # Homepage
    url_el = SubElement(urlset, "url")
    SubElement(url_el, "loc").text = f"{base_url}/"
    SubElement(url_el, "changefreq").text = "weekly"
    SubElement(url_el, "priority").text = "1.0"

    # Public corpuses - reuse shared queryset (already capped at MAX_PUBLIC_CORPUSES)
    public_corpuses = list(_get_public_corpus_queryset())
    for corpus in public_corpuses:
        if not corpus.slug:
            continue
        url_el = SubElement(urlset, "url")
        SubElement(url_el, "loc").text = f"{base_url}/c/{corpus.slug}"
        if corpus.modified:
            SubElement(url_el, "lastmod").text = corpus.modified.strftime("%Y-%m-%d")
        SubElement(url_el, "changefreq").text = "weekly"
        SubElement(url_el, "priority").text = "0.8"

    # Public documents within those corpuses (via DocumentPath)
    public_corpus_ids = {corpus.pk for corpus in public_corpuses}
    if public_corpus_ids:
        doc_paths = (
            covered_paths(AnonymousUser(), public_corpus_ids)
            .select_related("document", "corpus")
            .order_by("-document__modified")[:1000]
        )
        for dp in doc_paths:
            doc = dp.document
            corpus = dp.corpus
            if not doc.slug or not corpus or not corpus.slug:
                continue
            url_el = SubElement(urlset, "url")
            SubElement(url_el, "loc").text = f"{base_url}/c/{corpus.slug}/d/{doc.slug}"
            if doc.modified:
                SubElement(url_el, "lastmod").text = doc.modified.strftime("%Y-%m-%d")
            SubElement(url_el, "changefreq").text = "monthly"
            SubElement(url_el, "priority").text = "0.6"

    # Discovery endpoints
    for ep_path in ["/llms.txt", "/llms-full.txt"]:
        url_el = SubElement(urlset, "url")
        SubElement(url_el, "loc").text = f"{base_url}{ep_path}"
        SubElement(url_el, "changefreq").text = "weekly"
        SubElement(url_el, "priority").text = "0.5"

    xml_bytes = tostring(urlset, encoding="unicode", xml_declaration=False)
    xml_str = '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_bytes

    _record_discovery_event("sitemap_xml", request)
    return HttpResponse(xml_str, content_type="application/xml; charset=utf-8")


# ---------------------------------------------------------------------------
# .well-known/mcp.json
# ---------------------------------------------------------------------------
def _build_mcp_auth_metadata(base_url: str, resource_suffix: str = "") -> dict | None:
    """Return MCP-discovery ``authentication`` block, or ``None``.

    When ``USE_AUTH0=True`` the block points clients at the OAuth 2.1
    protected-resource metadata endpoint so interactive MCP clients
    (Claude Desktop, Cursor) can discover Auth0 as the authorization
    server without any preconfigured token. In non-Auth0 deployments
    there is no spec-compliant OAuth flow to advertise, so the value
    stays ``None`` — clients fall back to whatever bespoke token the
    operator hands out.

    ``resource_suffix`` selects the RFC 9728 path-based metadata document
    (e.g. ``/mcp/me``) whose ``resource`` matches the endpoint URL; the
    default empty suffix yields the root document for the public ``/mcp``.
    """
    if not getattr(settings, "USE_AUTH0", False):
        return None
    return {
        "type": "oauth2",
        "metadataUrl": (
            f"{base_url}/.well-known/oauth-protected-resource{resource_suffix}"
        ),
    }


@require_GET
@cache_page(DISCOVERY_CACHE_SECONDS)
def well_known_mcp(request: HttpRequest) -> HttpResponse:
    """MCP server discovery endpoint per emerging .well-known convention."""
    base_url = _get_base_url(request)
    corpuses = _get_public_corpuses()
    auth_meta = _build_mcp_auth_metadata(base_url)

    servers = {
        "cite": {
            "url": f"{base_url}/mcp/",
            "description": (
                "Access to the cite citation graph: corpuses, documents, "
                "annotations, and discussion threads. Anonymous callers see only "
                "public, published resources; authenticated callers also see "
                "private resources they own or are shared on."
            ),
            "transport": "streamable-http",
            "authentication": auth_meta,
            "rateLimit": RATE_LIMIT_DISPLAY,
        }
    }

    # Authenticated entrypoint — advertised only when an interactive OAuth
    # authorization server (Auth0) is configured. Unlike the public endpoint,
    # /mcp/me challenges unauthenticated callers with a 401 so Claude/ChatGPT
    # begin the sign-in flow; once signed in the caller also reaches private
    # resources they own or are shared on.
    if getattr(settings, "USE_AUTH0", False):
        servers["cite-authenticated"] = {
            "url": f"{base_url}/mcp/me/",
            "description": (
                "Authenticated access to the cite citation graph. Sign in to "
                "also reach private corpuses, documents, annotations, and "
                "threads you own or are shared on."
            ),
            "transport": "streamable-http",
            "authentication": _build_mcp_auth_metadata(base_url, "/mcp/me"),
            "rateLimit": RATE_LIMIT_DISPLAY,
        }

    # Add corpus-scoped servers for each public corpus. The key names the creator,
    # so corpuses with the same slug each get an entry. No slug contains "_", so
    # two different pairs of slugs cannot give the same key.
    for c in corpuses:
        title = c["title"]
        servers[f"cite-{c['address'].replace('/', '_')}"] = {
            "url": f"{base_url}/mcp/corpus/{c['address']}/",
            "description": f"Scoped access to: {title}",
            "transport": "streamable-http",
            "authentication": auth_meta,
        }

    data = {"mcpServers": servers}

    _record_discovery_event("well_known_mcp", request)
    return HttpResponse(
        json.dumps(data, indent=2),
        content_type="application/json; charset=utf-8",
    )


# ---------------------------------------------------------------------------
# .well-known/oauth-protected-resource  (RFC 9728)
# ---------------------------------------------------------------------------
# MCP resources we publish RFC 9728 metadata for. Anything else 404s so we
# never advertise an authorization server for an arbitrary path. ``/mcp/me``
# mirrors ``opencontractserver.mcp.server.MCP_AUTHED_PATH`` (kept as a literal
# here to avoid importing the heavy MCP server module into discovery views).
# ``frozenset`` (not a tuple): this is used purely for membership tests below,
# so set semantics make the intent explicit and signal that order is irrelevant.
_OAUTH_PROTECTED_RESOURCES: frozenset[str] = frozenset(("/mcp", "/mcp/me"))


@require_GET
@cache_page(DISCOVERY_CACHE_SECONDS)
def well_known_oauth_protected_resource(
    request: HttpRequest,
    resource_path: str = "",
) -> HttpResponse:
    """OAuth 2.0 Protected Resource Metadata for the MCP server (RFC 9728).

    Implements the discovery surface required by the MCP Authorization spec:
    when an interactive MCP client (Claude web/desktop, ChatGPT, Cursor) hits
    an authenticated MCP endpoint without a token, the 401 response carries
    ``WWW-Authenticate: Bearer resource_metadata="<this URL>"``. The client
    then fetches this document, pulls the ``authorization_servers`` entry,
    fetches that AS's standard metadata (``/.well-known/openid-configuration``
    for Auth0), and drives the full Authorization-Code + PKCE flow.

    Served at both the root (``/.well-known/oauth-protected-resource``, the
    canonical ``/mcp`` resource) and the RFC 9728 §3.1 path-based location
    (``/.well-known/oauth-protected-resource/mcp/me``) so clients that derive
    the metadata URL from the resource identifier resolve it too.

    Only emitted when ``USE_AUTH0=True``; non-Auth0 deployments have no
    spec-compliant authorization server to advertise and so respond 404.
    """
    if not getattr(settings, "USE_AUTH0", False):
        # No interactive authorization server is configured — there's
        # nothing useful to put in the metadata document. Returning 404
        # (rather than 200 with an empty ``authorization_servers``) keeps
        # well-behaved clients from looping on a discovery endpoint that
        # advertises no AS.
        return HttpResponse(status=404)

    auth0_domain = getattr(settings, "AUTH0_DOMAIN", "")
    if not auth0_domain:
        # USE_AUTH0 is on but the domain isn't configured — fail loudly
        # rather than emitting metadata that points at "https:///".
        return HttpResponse(status=404)

    # Map the optional RFC 9728 path suffix to a known resource. The empty
    # (root) request describes the canonical ``/mcp`` resource.
    stripped = resource_path.strip("/")
    resource = f"/{stripped}" if stripped else "/mcp"
    if resource not in _OAUTH_PROTECTED_RESOURCES:
        return HttpResponse(status=404)

    base_url = _get_base_url(request)
    data = {
        "resource": f"{base_url}{resource}",
        "authorization_servers": [f"https://{auth0_domain}/"],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["openid", "profile", "email"],
        "resource_documentation": f"{base_url}/.well-known/mcp.json",
    }

    _record_discovery_event("well_known_oauth_protected_resource", request)
    return HttpResponse(
        json.dumps(data, indent=2),
        content_type="application/json; charset=utf-8",
    )


# ---------------------------------------------------------------------------
# Public search API  (GET /api/search/)
# ---------------------------------------------------------------------------
@require_GET
@view_ratelimit(rate=SEARCH_API_RATE, block=True, group="discovery_search_api")
def search_api(request: HttpRequest) -> JsonResponse:
    """RESTful search endpoint for crawlers and lightweight integrations.

    Accepts GET requests with query parameters and returns JSON results.
    All requests are evaluated as anonymous regardless of authentication —
    this is intentional public-only search.

    Query parameters:
        q (required): Search query text.
        corpus (optional): Corpus slug to scope the search.
        creator (optional): Slug of the creator of that corpus. Without it the
            response is a 409 when several public corpuses share the slug.
        limit (optional): Max results, capped at MAX_SEARCH_RESULTS (default 10).

    When ``corpus`` is provided the endpoint attempts semantic (vector)
    search and falls back to text matching.  Without ``corpus`` it performs
    a text search across all public corpus titles/descriptions and document
    titles/descriptions.

    Response JSON includes a ``similarity_score`` field per result which is
    a float when vector search was used, or ``null`` when only text matching
    was applied.
    """
    query = request.GET.get("q", "").strip()
    if not query:
        return JsonResponse(
            {"error": "Missing required query parameter 'q'."},
            status=400,
        )

    corpus_slug = request.GET.get("corpus", "").strip() or None
    creator_slug = request.GET.get("creator", "").strip() or None
    try:
        limit = min(max(int(request.GET.get("limit", 10)), 1), MAX_SEARCH_RESULTS)
    except (ValueError, TypeError):
        limit = 10

    anonymous = AnonymousUser()

    _record_discovery_event("search_api", request)

    if corpus_slug:
        return _search_within_corpus(query, corpus_slug, creator_slug, limit, anonymous)

    return _search_global(query, limit, anonymous)


def _search_within_corpus(
    query: str, corpus_slug: str, creator_slug: str | None, limit: int, user
) -> JsonResponse:
    """Search documents within a single public corpus."""
    from opencontractserver.corpuses.services import (
        CorpusDocumentService,
        CorpusService,
    )

    try:
        corpus = CorpusService.get_by_slug(user, corpus_slug, creator_slug)
    except Corpus.DoesNotExist:
        return JsonResponse({"error": "Corpus not found."}, status=404)
    except Corpus.MultipleObjectsReturned as e:
        return JsonResponse(
            {
                "error": str(e),
                "hint": "Pass the part before the slash as the 'creator' parameter.",
            },
            status=409,
        )
    # Echoed in every response, so a caller who sent only the corpus slug can see
    # which corpus was searched.
    response = {
        "query": query,
        "corpus": corpus.slug,
        "creator": corpus.creator.slug,
    }

    # Single canonical entry point: corpus-as-gate doc set for this user.
    corpus_docs = CorpusDocumentService.get_corpus_documents(user=user, corpus=corpus)
    results = []

    # Attempt vector search first, fall through to text search on empty results
    try:
        embedder_path, query_vector = corpus.embed_text(query)
        if query_vector:
            doc_results = list(
                corpus_docs.search_by_embedding(  # type: ignore[attr-defined]
                    query_vector, embedder_path, top_k=limit
                )
            )
            for doc in doc_results:
                results.append(
                    {
                        "type": "document",
                        "slug": doc.slug,
                        "title": doc.title or "",
                        "description": (doc.description or "")[:200],
                        "corpus": corpus_slug,
                        "similarity_score": float(getattr(doc, "similarity_score", 0)),
                    }
                )
            if results:
                return JsonResponse({**response, "results": results})
    except Exception:
        logger.debug("Vector search failed, falling back to text search", exc_info=True)

    # Text search fallback — corpus access already verified above,
    # so query documents directly via corpus membership
    documents = list(
        corpus_docs.filter(Q(title__icontains=query) | Q(description__icontains=query))[
            :limit
        ]
    )
    for doc in documents:
        results.append(
            {
                "type": "document",
                "slug": doc.slug,
                "title": doc.title or "",
                "description": (doc.description or "")[:200],
                "corpus": corpus_slug,
                "similarity_score": None,
            }
        )

    return JsonResponse({**response, "results": results})


def _search_global(query: str, limit: int, user) -> JsonResponse:
    """Search across all public corpuses and their documents.

    All requests are evaluated as anonymous regardless of authentication
    (intentional public-only search).  Results are split evenly between
    corpus and document matches so that one type cannot suppress the other.
    """
    results: list[dict] = []

    # Reserve at least half the slots for each type so corpuses can't
    # suppress all document results (and vice-versa).
    corpus_limit = max(limit // 2, 1)
    doc_limit = max(limit - corpus_limit, 1)

    # Search corpuses by title/description
    matching_corpuses = list(
        BaseService.filter_visible(Corpus, user)
        .filter(Q(title__icontains=query) | Q(description__icontains=query))
        .order_by("-created")[:corpus_limit]
    )
    for corpus in matching_corpuses:
        results.append(
            {
                "type": "corpus",
                "slug": corpus.slug,
                "creator_slug": corpus.creator.slug,
                "title": corpus.title or "",
                "description": (corpus.description or "")[:200],
                "similarity_score": None,
            }
        )

    # Search documents across all public corpuses.
    # If corpuses used fewer slots than reserved, give the surplus to documents.
    remaining = limit - len(results)
    doc_limit = max(remaining, doc_limit)
    if doc_limit > 0:
        # Re-query all public corpus IDs (not just title-matched ones)
        # so documents in any public corpus are discoverable
        public_corpus_ids = BaseService.filter_visible(Corpus, user).values_list(
            "id", flat=True
        )
        # Don't chain ``.only(...)``: DocumentManager unconditionally
        # ``select_related``s creator/user_lock/parent (cheap JOINs that
        # GraphQL list views need), which makes deferring those FK columns
        # raise FieldError.
        matching_docs = list(
            BaseService.filter_visible(Document, user)
            .filter(
                is_live("path_records__"),
                path_records__corpus_id__in=public_corpus_ids,
            )
            .filter(Q(title__icontains=query) | Q(description__icontains=query))
            .distinct()
            .order_by("-modified")[:doc_limit]
        )
        for doc in matching_docs:
            results.append(
                {
                    "type": "document",
                    "slug": doc.slug,
                    "title": doc.title or "",
                    "description": (doc.description or "")[:200],
                    "similarity_score": None,
                }
            )

    return JsonResponse({"query": query, "results": results[:limit]})
