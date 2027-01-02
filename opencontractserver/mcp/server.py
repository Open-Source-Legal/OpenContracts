"""
OpenContracts MCP Server.

Model Context Protocol server providing read-only access to public OpenContracts resources.
Supports multiple transports:
- Streamable HTTP transport at /mcp (recommended, stateless mode)
- SSE transport at /sse (deprecated, for backward compatibility)
- stdio transport (for CLI usage)

Uses stateless mode for HTTP - each request is independent, avoiding session
initialization race conditions that plagued the older SSE transport.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, MutableMapping
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import ContextVar
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable

from opencontractserver.shared.slug_utils import (
    format_corpus_address,
    parse_corpus_address,
)

if TYPE_CHECKING:
    from opencontractserver.users.types import UserOrAnonymous

import jsonschema
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import (
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from mcp.server import Server, ServerRequestContext
from mcp.server.context import CallNext, HandlerResult, ServerMiddleware
from mcp.server.sse import SseServerTransport
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    PaginatedRequestParams,
    ReadResourceRequestParams,
    ReadResourceResult,
    Resource,
    ResourceTemplate,
    TextContent,
    TextResourceContents,
    Tool,
    ToolAnnotations,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Mount, Route

from config.jwt_auth.exceptions import JSONWebTokenError, JSONWebTokenExpired

# Module-level import so test-time patching of this symbol is stable
# (see MCPAsgiAppAuthTest for the patch sites).
from config.jwt_utils import get_user_from_jwt_token
from config.ratelimit.decorators import MCPRateLimitError, check_mcp_rate_limit
from config.ratelimit.keys import get_client_ip_from_scope
from opencontractserver.constants.conversations import MAX_MESSAGE_LENGTH
from opencontractserver.constants.mcp import (
    MCP_GLOBAL_INSTRUCTIONS,
    MCP_MEMORY_UNREADABLE_NOTICE,
    MCP_RESOURCE_MIME_TYPE,
    MCP_SCOPED_INSTRUCTIONS,
)
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.shared import refusals
from opencontractserver.shared.audit_actor import acting_as, coming_by
from opencontractserver.shared.request_memo import answering

from .memory import get_corpus_memory, get_my_corpus_notes, instructions_with_memory
from .resources import (
    get_annotation_resource,
    get_corpus_resource,
    get_document_resource,
    get_thread_resource,
)
from .telemetry import (
    arecord_mcp_request,
    arecord_mcp_resource_read,
    arecord_mcp_tool_call,
    aset_request_context,
    clear_request_context,
    get_user_agent_from_scope,
    set_request_context,
)
from .tools import (
    create_thread_message,
    get_document_text,
    get_scoped_tool_handlers,
    get_thread_messages,
    list_annotations,
    list_documents,
    list_public_corpuses,
    list_relationships,
    list_threads,
    search_corpus,
)

logger = logging.getLogger(__name__)

# ContextVar to thread the ASGI scope into tool handlers for per-tool rate limiting.
# Set at the ASGI app level before dispatching to the MCP session manager.
# Default is None (not an empty dict) to avoid sharing a mutable default across contexts.
_mcp_asgi_scope: ContextVar[MutableMapping[str, Any] | None] = ContextVar(
    "mcp_asgi_scope", default=None
)
_mcp_user: ContextVar[UserOrAnonymous | None] = ContextVar("mcp_user", default=None)


def _extract_bearer_token(scope: MutableMapping[str, Any]) -> str | None:
    # Only HTTP scopes carry a real Authorization header in the format
    # we expect; websocket/lifespan scopes don't, and middleware in some
    # ASGI stacks reshapes their ``headers`` differently.
    if scope.get("type") != "http":
        return None
    for name, value in scope.get("headers", []):
        if name.lower() == b"authorization":
            auth_header = value.decode("utf-8", errors="ignore")
            # The Authorization header must start with exactly ``Bearer ``
            # (case-insensitive scheme, single ASCII space). Comparing the
            # first 7 chars to the lowercased literal makes that contract
            # explicit; we then slice at index 7 and ``.strip()`` to remove
            # any incidental trailing whitespace inside the token value
            # itself. The JWT validator would have rejected a malformed
            # token downstream anyway, but rejecting non-standard prefixes
            # here keeps the auth boundary tight and the error obvious.
            if auth_header[:7].lower() == "bearer ":
                return auth_header[7:].strip() or None
    return None


# Canonical path of the authenticated MCP entrypoint. Unlike the public
# ``/mcp`` endpoint (which serves anonymous callers public data), this path
# *challenges* unauthenticated requests with a 401 so interactive MCP clients
# (Claude web/desktop, ChatGPT) begin the OAuth 2.1 sign-in flow.
MCP_AUTHED_PATH = "/mcp/me"

# Prefix of the corpus-scoped endpoints. Telemetry gets it without the corpus,
# whose slug is made from its title.
MCP_SCOPED_PATH = "/mcp/corpus"


def _path_requires_auth(path: str) -> bool:
    """Return True for MCP entrypoints that must reject anonymous callers."""
    normalized = path.rstrip("/")
    # The startswith branch intentionally auth-gates any future /mcp/me/* sub-paths.
    return normalized == MCP_AUTHED_PATH or normalized.startswith(MCP_AUTHED_PATH + "/")


def _oauth_metadata_suffix(path: str) -> str:
    """Map a request path to its RFC 9728 protected-resource-metadata suffix.

    The public ``/mcp`` endpoint advertises the root metadata document
    (``/.well-known/oauth-protected-resource``) for backwards compatibility;
    the authenticated ``/mcp/me`` endpoint advertises the path-based document
    (``/.well-known/oauth-protected-resource/mcp/me``) whose ``resource``
    matches the URL the client actually connected to (RFC 8707).
    """
    if _path_requires_auth(path):
        return MCP_AUTHED_PATH
    return ""


def _derive_public_base_url(scope: MutableMapping[str, Any]) -> str | None:
    """Return a trusted ``scheme://host`` base URL for absolute MCP URLs.

    Prefers the operator-pinned ``MCP_PUBLIC_BASE_URL`` (not attacker
    influenced). Otherwise falls back to the request ``Host`` +
    ``X-Forwarded-Proto`` — aggressively sanitized, because MCP requests
    bypass Django and therefore ``ALLOWED_HOSTS`` validation. Returns
    ``None`` when no safe value can be derived.
    """
    configured = (getattr(settings, "MCP_PUBLIC_BASE_URL", "") or "").strip()
    if configured:
        # MCP_PUBLIC_BASE_URL is operator-pinned (not attacker-influenced), but
        # a stray double-quote or CR/LF (a typo / bad env value) would break the
        # quoted-string it is embedded in inside the WWW-Authenticate header
        # (RFC 7235) — or worse, inject a header newline. Strip those so the
        # header stays well-formed regardless of how the value was configured.
        #
        # Note the deliberate asymmetry with the Host-derived sanitization
        # below: we do NOT strip ``,``/``;``/whitespace here. Those characters
        # can be legitimate inside a configured URL (and stripping them would
        # corrupt it), and unlike the request ``Host`` this value is not
        # attacker-controlled — so the auth-param-smuggling concern that
        # motivates stripping them from the Host does not apply.
        for bad in ('"', "\r", "\n"):
            configured = configured.replace(bad, "")
        # Validate the (stripped) value still looks like ``scheme://host`` with
        # an optional path. A mis-typed env value (e.g.
        # ``https://host.example.com;junk`` or one carrying a header-injection
        # attempt) can survive the quote/CRLF strip above yet still be a
        # malformed URL; emitting it would put a junk value in the
        # ``WWW-Authenticate`` header. Rather than ship that — or fall back to
        # the *untrusted* request Host, which is the whole reason this value is
        # pinned — return ``None`` so the caller degrades to a realm-only
        # challenge. Mirrors the ``re.fullmatch`` guard on the Host-derived path.
        if re.fullmatch(r"https?://[A-Za-z0-9.\-:\[\]]+(/[^\s]*)?", configured):
            return configured.rstrip("/")
        logger.warning(
            "MCP_PUBLIC_BASE_URL=%r is not a valid scheme://host URL; "
            "ignoring it (the 401 challenge will omit resource_metadata).",
            configured,
        )
        return None

    # ``Host`` carries the public hostname; ``X-Forwarded-Proto`` (set by the
    # reverse proxy in production) tells us the original scheme. Fall back to
    # the ASGI ``scope["scheme"]`` for direct connections (local dev).
    host = b""
    forwarded_proto = b""
    for name, value in scope.get("headers", []):
        lower = name.lower()
        if lower == b"host":
            host = value
        elif lower == b"x-forwarded-proto":
            forwarded_proto = value
    if not host:
        return None
    raw_scheme = forwarded_proto.decode("ascii", errors="ignore") or str(
        scope.get("scheme", "http")
    )
    scheme = raw_scheme.split(",", 1)[0].strip().lower()
    if scheme not in {"http", "https"}:
        scheme = "http"
    # The WWW-Authenticate value is a comma-separated list of auth-params; a
    # crafted Host carrying ``"`` / ``,`` / ``;`` / whitespace could smuggle a
    # sibling auth-param into the embedded URL. Strip those and require the
    # remainder to look like a bare hostname (letters, digits, dot, dash,
    # colon, and square brackets for IPv6 literals).
    raw_host = host.decode("ascii", errors="ignore")
    safe_host = raw_host
    for bad in ('"', "\r", "\n", " ", ",", ";", "\t"):
        safe_host = safe_host.replace(bad, "")
    if not safe_host or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", safe_host):
        return None
    return f"{scheme}://{safe_host}"


def _mcp_cors_allowlist() -> set[str]:
    """Origins permitted to call the MCP endpoints from a browser.

    MCP requests bypass Django, so ``django-cors-headers`` never runs on
    ``/mcp*``; CORS is enforced here instead. The allowlist merges the
    operator-configured ``MCP_CORS_ALLOWED_ORIGINS`` (Claude/ChatGPT/Inspector
    by default) with the app's existing ``CORS_ALLOWED_ORIGINS`` (frontend),
    read live so production overrides apply.
    """
    origins: set[str] = set()
    for source in (
        getattr(settings, "MCP_CORS_ALLOWED_ORIGINS", None),
        getattr(settings, "CORS_ALLOWED_ORIGINS", None),
    ):
        if source:
            origins.update(o.strip() for o in source if o and o.strip())
    return origins


def _request_origin(scope: MutableMapping[str, Any]) -> str | None:
    for name, value in scope.get("headers", []):
        if name.lower() == b"origin":
            return value.decode("latin-1", errors="ignore").strip() or None
    return None


# Request headers a browser MCP client may send on the actual request; echoed
# on the CORS preflight so the browser permits them. ``Mcp-Session-Id`` and
# ``Mcp-Protocol-Version`` are part of the Streamable HTTP transport.
_MCP_CORS_ALLOW_HEADERS = (
    b"Authorization, Content-Type, Accept, Mcp-Session-Id, "
    b"Mcp-Protocol-Version, Last-Event-ID"
)
_MCP_CORS_EXPOSE_HEADERS = b"WWW-Authenticate, Mcp-Session-Id"


def _cors_actual_headers(origin: str | None) -> list[list[bytes]]:
    """CORS headers to attach to a real MCP response, or [] if not allowed."""
    if not origin or origin not in _mcp_cors_allowlist():
        return []
    return [
        [b"access-control-allow-origin", origin.encode("latin-1")],
        [b"vary", b"Origin"],
        [b"access-control-expose-headers", _MCP_CORS_EXPOSE_HEADERS],
    ]


def _cors_preflight_headers(origin: str) -> list[list[bytes]]:
    # ``Access-Control-Allow-Credentials`` is intentionally omitted: MCP
    # authenticates with ``Authorization: Bearer`` tokens, not cookies, so the
    # browser never needs to send credentials and advertising it would only
    # widen the CORS surface. Do not add it without a cookie-auth requirement.
    return [
        [b"access-control-allow-origin", origin.encode("latin-1")],
        [b"vary", b"Origin"],
        [b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"],
        [b"access-control-allow-headers", _MCP_CORS_ALLOW_HEADERS],
        [b"access-control-max-age", b"86400"],
    ]


def _wrap_send_with_cors(send: ASGISend, cors_headers: list[list[bytes]]) -> ASGISend:
    """Wrap ``send`` so every ``http.response.start`` carries CORS headers.

    The MCP session manager writes responses directly via ``send``; wrapping
    it is the only way to decorate those responses (200s, the manager's own
    errors) without re-implementing the transport. A no-op when the origin
    isn't allow-listed, so server-side connectors pay nothing.
    """
    if not cors_headers:
        return send

    async def wrapped(message: ASGIMessage) -> None:
        if message.get("type") == "http.response.start":
            message = dict(message)
            existing = list(message.get("headers", []))
            # ASGI mandates response header names are ``bytes`` (spec: "Header
            # names ... must be byte strings"), so a plain ``.lower()`` is safe
            # here — no need to guard for ``str``.
            present = {h[0].lower() for h in existing}
            for header in cors_headers:
                name = header[0]
                if name == b"vary":
                    # Don't drop ``Vary: Origin`` when a downstream response
                    # already carries a ``Vary`` (e.g. ``Accept-Encoding``):
                    # fold ``Origin`` into the existing value so caches/CDNs
                    # still vary on it. A plain membership skip would silently
                    # strip it and risk serving a CORS-stripped cached response.
                    for i, h in enumerate(existing):
                        if h[0].lower() == b"vary":
                            if b"origin" not in h[1].lower():
                                existing[i] = [b"vary", h[1] + b", Origin"]
                            break
                    else:
                        existing.append(header)
                elif name not in present:
                    existing.append(header)
            message["headers"] = existing
        await send(message)

    return wrapped


async def _send_auth_challenge(
    scope: MutableMapping[str, Any], send: ASGISend, *, detail: str
) -> None:
    """Emit a 401 carrying the RFC 9728 ``WWW-Authenticate`` challenge.

    Shared by the invalid-token branch and the missing-token branch of the
    authenticated endpoint so the challenge stays identical.
    """
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                [b"content-type", b"application/json"],
                # RFC 6750 §3 + MCP Authorization spec: a 401 from a
                # Bearer-protected resource must carry WWW-Authenticate so
                # interactive clients can discover the authorization server.
                [b"www-authenticate", _build_www_authenticate_header(scope)],
            ],
        }
    )
    await send(
        {
            "type": "http.response.body",
            "body": json.dumps({"error": detail}).encode(),
        }
    )


def _build_www_authenticate_header(scope: MutableMapping[str, Any]) -> bytes:
    """Construct the ``WWW-Authenticate`` value for a 401 MCP response.

    Per the MCP 2025-06-18 Authorization spec (and RFC 9728), when the
    server rejects a request it advertises *where* the client should go
    to obtain a credential by pointing at the OAuth 2.0 protected-
    resource metadata document. Interactive MCP clients (Claude Desktop,
    Cursor) follow that pointer, fetch the metadata, discover the
    configured authorization server (Auth0), and drive the user through
    an Authorization-Code + PKCE flow — no preconfigured token needed.

    When ``USE_AUTH0=False`` there is no spec-compliant authorization
    server to advertise, so the header degrades to a plain
    ``Bearer realm=...`` value. Clients can still infer the credential
    *type* but will not auto-discover a login flow.
    """
    realm = b'Bearer realm="opencontracts"'
    if not getattr(settings, "USE_AUTH0", False):
        return realm

    base_url = _derive_public_base_url(scope)
    if not base_url:
        # No safe base URL ⇒ omit the resource_metadata hint rather than
        # emit a malformed or attacker-influenced URL.
        return realm
    # Path-based RFC 9728 metadata for the authed endpoint; root document for
    # the public ``/mcp`` (kept for backwards compatibility).
    suffix = _oauth_metadata_suffix(scope.get("path", ""))
    metadata_url = f"{base_url}/.well-known/oauth-protected-resource{suffix}"
    return (f'Bearer realm="opencontracts", resource_metadata="{metadata_url}"').encode(
        "ascii", errors="ignore"
    )


async def _check_per_tool_rate_limit(name: str) -> None:
    """Check per-tool MCP rate limit using the ASGI scope from ContextVar.

    Raises ``MCPRateLimitError`` if the tool is rate limited.
    Silently skips when no ASGI scope is available (e.g. stdio transport,
    tests) since there is no network-level identity to key on.

    NOTE: ``create_thread_message`` (the first write tool) inherits the
    generic per-tool limit configured for MCP, not a write-specific bucket.
    The operator-facing knob lives in
    ``config.ratelimit.mcp_settings`` — adding a dedicated
    write-mutation throttle is deliberately deferred until a second write
    tool ships so the limit shape can be designed from two data points
    rather than guessed from one.
    """
    scope = _mcp_asgi_scope.get()
    if scope is not None:
        # skip_global=True because the ASGI app already ran the global check
        # before dispatching to the MCP handler.  Only per-tool limits are
        # checked here to avoid double-incrementing the global counter.
        is_limited, error_msg, _ = await check_mcp_rate_limit(
            scope, tool_name=name, skip_global=True
        )
        if is_limited:
            await arecord_mcp_tool_call(
                name, success=False, error_type="RateLimitExceeded"
            )
            raise MCPRateLimitError(error_msg)
    else:
        logger.debug(
            "MCP rate limiting skipped for tool %s: no ASGI scope available", name
        )


# Map tool names to implementations - at module level for testability.
#
# Write tools (``create_thread_message`` is the first) enforce
# authentication and per-resource permissions *inside the tool body* —
# the dispatcher does not gate writes by tool name. Anonymous callers
# that invoke a write tool see ``PermissionDenied`` from the tool,
# which the dispatcher surfaces as a structured ``{"error": ...}``
# payload. Do not add a wrapper-level write guard here; it would either
# duplicate the in-tool check or drift from it.
TOOL_HANDLERS: dict[str, Callable[..., Any]] = {
    "list_public_corpuses": list_public_corpuses,
    "get_corpus_memory": get_corpus_memory,
    "get_my_corpus_notes": get_my_corpus_notes,
    "list_documents": list_documents,
    "get_document_text": get_document_text,
    "list_annotations": list_annotations,
    "list_relationships": list_relationships,
    "search_corpus": search_corpus,
    "list_threads": list_threads,
    "get_thread_messages": get_thread_messages,
    "create_thread_message": create_thread_message,
}
WRITE_TOOLS = frozenset({"create_thread_message"})


class URIParser:
    """Parse MCP resource URIs safely using regex patterns."""

    # Slug pattern: alphanumeric and hyphens only
    SLUG_PATTERN = r"[A-Za-z0-9\-]+"

    # ``{creator_slug}/{corpus_slug}`` or a bare corpus slug (see
    # ``parse_corpus_address``). Each URI type has a fixed number of other
    # segments, so the two forms cannot be confused.
    CORPUS_ADDRESS_PATTERN = rf"(?:{SLUG_PATTERN}/)?{SLUG_PATTERN}"

    # ``{document_creator_slug}:{document_slug}`` or a bare document slug (see
    # ``parse_document_address``).
    DOCUMENT_ADDRESS_PATTERN = rf"(?:{SLUG_PATTERN}:)?{SLUG_PATTERN}"

    PATTERNS = {
        "corpus": re.compile(rf"^corpus://({CORPUS_ADDRESS_PATTERN})$"),
        "document": re.compile(
            rf"^document://({CORPUS_ADDRESS_PATTERN})/({DOCUMENT_ADDRESS_PATTERN})$"
        ),
        "annotation": re.compile(
            rf"^annotation://({CORPUS_ADDRESS_PATTERN})/"
            rf"({DOCUMENT_ADDRESS_PATTERN})/(\d+)$"
        ),
        "thread": re.compile(rf"^thread://({CORPUS_ADDRESS_PATTERN})/threads/(\d+)$"),
    }

    @classmethod
    def bind(cls, uri: Any, corpus_address: str) -> str:
        """``uri`` with the full address of the corpus of a scoped endpoint.

        The URI may leave out the creator, because the endpoint names them.

        Raises:
            ValueError: ``uri`` is not a resource of that corpus
        """
        corpus_slug, _ = parse_corpus_address(corpus_address)
        matches = (pattern.match(str(uri)) for pattern in cls.PATTERNS.values())
        address = next((match.group(1) for match in matches if match), None)
        if address not in (corpus_address, corpus_slug):
            raise ValueError(f"{uri} is not a resource of '{corpus_address}'")
        return str(uri).replace(f"://{address}", f"://{corpus_address}", 1)

    @classmethod
    def parse_corpus(cls, uri: str) -> str | None:
        """Parse corpus URI, returns corpus_address or None."""
        match = cls.PATTERNS["corpus"].match(uri)
        return match.group(1) if match else None

    @classmethod
    def parse_document(cls, uri: str) -> tuple[str, str] | None:
        """Parse document URI, returns (corpus_address, document_address) or None."""
        match = cls.PATTERNS["document"].match(uri)
        return (match.group(1), match.group(2)) if match else None

    @classmethod
    def parse_annotation(cls, uri: str) -> tuple[str, str, int] | None:
        """Parse annotation URI, returns (corpus_address, document_address, annotation_id) or None."""
        match = cls.PATTERNS["annotation"].match(uri)
        return (match.group(1), match.group(2), int(match.group(3))) if match else None

    @classmethod
    def parse_thread(cls, uri: str) -> tuple[str, int] | None:
        """Parse thread URI, returns (corpus_address, thread_id) or None."""
        match = cls.PATTERNS["thread"].match(uri)
        return (match.group(1), int(match.group(2))) if match else None


def _name_of(function: Callable[..., Any]) -> str:
    return getattr(function, "__name__", type(function).__name__)


async def _answer(function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run a tool or read a resource, in a thread, because it uses the database.

    Access checks remember what they look up until it is done, as they do for an HTTP
    request. They start anew with the next call, also of the same session.
    """
    with answering(SimpleNamespace()), coming_by("mcp", _name_of(function)):
        async with refusals.stored_in_the_background():
            return await sync_to_async(function)(*args, **kwargs)


async def _call_tool(name: str, handler: Callable[..., Any], **arguments: Any) -> Any:
    """``_answer`` for a tool. What one that writes does not find is a refused write."""
    async with refusals.stored_in_the_background():
        with refusals.writing() if name in WRITE_TOOLS else nullcontext() as write:
            result = await _answer(handler, **arguments)
            if write is not None:
                write.is_refused = False
            return result


async def read_resource_handler(uri: str) -> str:
    """
    Resolve resource URI and return content.

    This is the handler function for MCP resource reads.
    Exposed at module level for testability.
    """
    # Defensive: callers hand us a ``str`` (mcp 2.x) but tolerate URL objects.
    uri_str = str(uri)

    resource_type = "unknown"
    user = _mcp_user.get()
    try:
        # Try corpus URI
        corpus_address = URIParser.parse_corpus(uri_str)
        if corpus_address:
            resource_type = "corpus"
            result = await _answer(get_corpus_resource, corpus_address, user=user)
            await arecord_mcp_resource_read(resource_type, success=True)
            return result

        # Try document URI
        doc_parts = URIParser.parse_document(uri_str)
        if doc_parts:
            resource_type = "document"
            corpus_address, document_address = doc_parts
            result = await _answer(
                get_document_resource, corpus_address, document_address, user=user
            )
            await arecord_mcp_resource_read(
                resource_type,
                success=True,
            )
            return result

        # Try annotation URI
        ann_parts = URIParser.parse_annotation(uri_str)
        if ann_parts:
            resource_type = "annotation"
            corpus_address, document_address, annotation_id = ann_parts
            result = await _answer(
                get_annotation_resource,
                corpus_address,
                document_address,
                annotation_id,
                user=user,
            )
            await arecord_mcp_resource_read(
                resource_type,
                success=True,
            )
            return result

        # Try thread URI
        thread_parts = URIParser.parse_thread(uri_str)
        if thread_parts:
            resource_type = "thread"
            corpus_address, thread_id = thread_parts
            result = await _answer(
                get_thread_resource, corpus_address, thread_id, user=user
            )
            await arecord_mcp_resource_read(resource_type, success=True)
            return result

        raise ValueError(f"Invalid or unrecognized resource URI: {uri_str}")
    except Exception as e:
        await arecord_mcp_resource_read(
            resource_type,
            success=False,
            error_type=type(e).__name__,
        )
        raise


def _format_tool_error_text(e: BaseException) -> str:
    """Render a permission/validation/not-found error into the LLM-facing string.

    ``ValidationError.messages`` is preferred for structured payloads; the
    plain ``PermissionDenied`` path falls back to ``str(e)``. ``ObjectDoesNotExist``
    is humanized into an actionable message that names the remediation tool —
    never the raw Django ``"... matching query does not exist."`` string, which
    tells an AI nothing. Shared between the non-scoped ``call_tool_handler`` and
    the scoped ``call_tool`` dispatcher so error serialisation stays in lockstep.
    """
    if isinstance(e, ValidationError):
        return "; ".join(e.messages) or "Validation error"
    if isinstance(e, PermissionDenied):
        return str(e) or "Permission denied"
    if isinstance(e, ObjectDoesNotExist):
        # ``Document.DoesNotExist`` / ``Corpus.DoesNotExist`` subclass this.
        # Match by identity, not name prefix — a future ``DocumentVersion``
        # or ``CorpusQuery`` model would otherwise be misclassified by a
        # ``startswith`` check.
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import Document

        if isinstance(e, Document.DoesNotExist):
            return (
                "No matching document was found in this corpus. Call "
                "list_documents to see valid document_slug values, each with its "
                "document_creator_slug."
            )
        if isinstance(e, Corpus.DoesNotExist):
            return (
                "No matching corpus was found. Call list_public_corpuses to "
                "see valid corpus_slug values, each with its creator_slug."
            )
        return "The requested item was not found."
    # Anything else reaching this helper is an unexpected exception type
    # (the call sites narrow to the handled exceptions above, but the body is
    # shared so be defensive). Returning "Permission denied" for, say, a raw
    # ``Exception`` would actively mislead the LLM about what went wrong.
    return str(e) or "Unexpected error"


def _safe_tool_arguments(
    handler: Callable[..., Any], name: str, arguments: dict
) -> dict:
    """Drop the server-injected ``user`` arg and reject unknown arguments.

    The dispatcher calls ``handler(user=user, **safe_arguments)``. A
    client-supplied argument the handler does not accept would otherwise raise
    a bare ``TypeError`` deep inside ``sync_to_async`` — which escapes the
    structured-error branch as an opaque transport error *and* leaks the
    Python function signature to the caller. Validating up front converts that
    into a ``ValidationError`` (caught by both dispatchers and surfaced as a
    structured ``{"error": ...}`` payload) whose message names the offending
    argument and lists the valid ones, so an LLM client can self-correct.

    ``inspect.signature`` follows ``__wrapped__``, so scoped tools (wrapped by
    ``create_scoped_tool_wrapper`` with ``functools.wraps``) are validated
    against their real signature rather than the wrapper's ``(**kwargs)``.
    Handlers that genuinely accept ``**kwargs`` skip the unknown-arg check.
    """
    # ``user`` is injected by the dispatcher; never let a client supply it.
    safe = {k: v for k, v in arguments.items() if k != "user"}

    try:
        params = inspect.signature(handler).parameters
    except (TypeError, ValueError):
        # Unintrospectable callable — fall back to the prior permissive
        # behaviour rather than blocking the call.
        return safe

    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return safe

    allowed = {
        param_name
        for param_name, param in params.items()
        if param.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and param_name != "user"
    }
    unknown = sorted(k for k in safe if k not in allowed)
    if unknown:
        raise ValidationError(
            f"Unknown argument(s) for tool '{name}': {', '.join(unknown)}. "
            f"Valid arguments: {', '.join(sorted(allowed)) or '(none)'}."
        )
    return safe


async def _record_and_return_tool_error(
    e: BaseException, *, name: str
) -> list[TextContent]:
    """Telemetry + structured ``error`` payload for handled tool failures."""
    await arecord_mcp_tool_call(
        name,
        success=False,
        error_type=type(e).__name__,
    )
    return [
        TextContent(
            type="text",
            text=json.dumps({"error": _format_tool_error_text(e)}),
        )
    ]


async def call_tool_handler(name: str, arguments: dict) -> list[TextContent]:
    """
    Execute tool and return results.

    This is the handler function for MCP tool calls.
    Exposed at module level for testability.

    Includes per-tool rate limiting via the shared rate limiting engine.
    The ASGI scope is accessed through ``_mcp_asgi_scope`` ContextVar
    (set by the ASGI app before dispatching).
    """
    await _check_per_tool_rate_limit(name)

    handler = TOOL_HANDLERS.get(name)
    if not handler:
        await arecord_mcp_tool_call(
            name,
            success=False,
            error_type="UnknownTool",
        )
        raise ValueError(f"Unknown tool: {name}")

    try:
        # Run synchronous Django ORM handlers in thread pool.
        # All TOOL_HANDLERS accept an optional `user`; passing None preserves
        # anonymous semantics. ``_safe_tool_arguments`` drops any client-supplied
        # ``user`` argument and rejects unknown arguments up front so a bad
        # kwarg becomes a structured ValidationError rather than a raw
        # ``TypeError`` transport error leaking the function signature.
        user = _mcp_user.get()
        safe_arguments = _safe_tool_arguments(handler, name, arguments)
        result = await _call_tool(name, handler, user=user, **safe_arguments)
        await arecord_mcp_tool_call(
            name,
            success=True,
        )
        return [TextContent(type="text", text=json.dumps(result, indent=2))]
    except (PermissionDenied, ValidationError, ObjectDoesNotExist) as e:
        # Surface permission failures (e.g., write tools called by anonymous
        # callers), input-validation errors (blank/oversized content, etc.) and
        # not-found lookups (bad slug / cross-corpus / hidden corpus) as
        # structured error results so the LLM can reason about them and
        # retry/correct, rather than receiving an opaque transport error.
        return await _record_and_return_tool_error(
            e,
            name=name,
        )
    except Exception as e:
        await arecord_mcp_tool_call(
            name,
            success=False,
            error_type=type(e).__name__,
        )
        raise


# =============================================================================
# MCP SDK HANDLER ADAPTERS
# =============================================================================
# python-sdk 2.x registers request handlers as ``on_*=`` constructor kwargs on
# ``mcp.server.Server``. Each handler receives ``(ctx, params)`` and returns a
# typed result model. The adapters below bridge that shape to this module's
# transport-agnostic dispatchers (``call_tool_handler`` / ``read_resource_handler``
# and the scoped ``call_tool`` closure) so the global and corpus-scoped servers
# share ONE implementation of argument validation, error wrapping and resource
# serialisation.

# ``(tool_name, arguments) -> content blocks`` — the dispatcher contract shared
# by ``call_tool_handler`` and the scoped ``call_tool`` closure.
ToolDispatcher = Callable[[str, dict], Awaitable[list[TextContent]]]


def _tool_error_result(message: str) -> CallToolResult:
    """Build the ``isError`` result shape MCP clients expect for tool failures."""
    return CallToolResult(
        content=[TextContent(type="text", text=message)], is_error=True
    )


async def _reject_malformed_arguments(
    name: str, error: jsonschema.ValidationError
) -> CallToolResult:
    """Account for a call rejected by schema validation, then report it.

    A schema failure never reaches the dispatcher, which is where per-tool
    rate limiting and telemetry normally happen. Do both here so a malformed
    call is billed and recorded exactly like one that fails inside the
    dispatcher — otherwise a client could hammer a tool with deliberately
    bad arguments without ever touching its rate-limit bucket, and
    dashboards built on ``arecord_mcp_tool_call`` would undercount it.
    ``_check_per_tool_rate_limit`` raises ``MCPRateLimitError`` (recording
    the rejection itself); the caller turns that into an ``isError`` result.
    """
    await _check_per_tool_rate_limit(name)
    await arecord_mcp_tool_call(
        name,
        success=False,
        error_type="InputValidationError",
    )
    return _tool_error_result(f"Input validation error: {error.message}")


def _build_on_call_tool(
    dispatch: ToolDispatcher, tools: list[Tool]
) -> Callable[[ServerRequestContext, CallToolRequestParams], Awaitable[CallToolResult]]:
    """Wrap a tool dispatcher as an ``on_call_tool`` handler.

    Preserves the two behaviours the 1.x ``@server.call_tool()`` decorator
    used to provide for us:

    * Arguments are validated against the advertised ``inputSchema`` before
      dispatch, so a mistyped argument (``limit="ten"``) comes back as an
      ``isError`` result naming the problem instead of a ``TypeError`` deep
      inside a handler. Rejected calls still consume the per-tool rate-limit
      bucket and are recorded in telemetry (``_reject_malformed_arguments``).
    * Any exception escaping the dispatcher (unknown tool, rate limit, an
      unexpected handler failure) becomes an ``isError`` result rather than a
      JSON-RPC transport error, so LLM clients can read and react to it. The
      same net catches a ``jsonschema.SchemaError`` from a malformed tool
      definition — ``MCPToolSchemaValidityTest`` keeps that from shipping.

    ``PermissionDenied`` / ``ValidationError`` / ``ObjectDoesNotExist`` never
    reach the ``except`` here — both dispatchers already convert those into a
    structured ``{"error": ...}`` payload (``_record_and_return_tool_error``).
    """
    tools_by_name = {tool.name: tool for tool in tools}

    async def on_call_tool(
        ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        arguments = params.arguments or {}
        tool = tools_by_name.get(params.name)
        try:
            if tool is not None:
                try:
                    jsonschema.validate(instance=arguments, schema=tool.input_schema)
                except jsonschema.ValidationError as e:
                    return await _reject_malformed_arguments(params.name, e)
            content = await dispatch(params.name, arguments)
        except MultipleObjectsReturned as e:
            # The caller named several rows. The message lists them for that caller
            # only, so it stays out of the log, which others read.
            logger.info("MCP tool %s: the given slug is ambiguous", params.name)
            return _tool_error_result(str(e))
        except Exception as e:
            # Client-facing shape is the isError result; keep a server-side
            # trace too so a failure is visible in logs, not only to the
            # caller (rate limits and unknown tools land here as well).
            logger.warning(
                "MCP tool %s failed: %s: %s", params.name, type(e).__name__, e
            )
            return _tool_error_result(str(e))
        # ``list(...)`` is not redundant: ``list`` is invariant, so a
        # ``list[TextContent]`` does not type-check against the SDK's
        # ``list[ContentBlock]`` union; the copy lets mypy infer the wider
        # element type from context.
        return CallToolResult(content=list(content))

    return on_call_tool


def _build_on_list_tools(
    tools: list[Tool],
) -> Callable[
    [ServerRequestContext, PaginatedRequestParams | None], Awaitable[ListToolsResult]
]:
    """Wrap a static tool catalogue as an ``on_list_tools`` handler."""

    async def on_list_tools(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=tools)

    return on_list_tools


def _build_on_list_resource_templates(
    templates: list[ResourceTemplate],
) -> Callable[
    [ServerRequestContext, PaginatedRequestParams | None],
    Awaitable[ListResourceTemplatesResult],
]:
    """Wrap a static template catalogue as an ``on_list_resource_templates`` handler."""

    async def on_list_resource_templates(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListResourceTemplatesResult:
        return ListResourceTemplatesResult(resource_templates=templates)

    return on_list_resource_templates


# The requests whose result carries the server's ``instructions``: the handshake,
# and what replaces it from protocol version 2026-07-28 on.
_HANDSHAKE_METHODS = frozenset({"initialize", "server/discover"})


def _build_memory_injector(corpus_address: str) -> ServerMiddleware[Any]:
    """Middleware that adds the shared memory to the handshake's instructions.

    One scoped ``Server`` answers every caller of a corpus, and access to it can
    change between requests. The memory is therefore read for the user of this
    request and written to this response only, never stored on the server, and
    the result may not be cached for others.

    If the memory cannot be read, the handshake succeeds and says so, because
    leaving it out would read as "nothing recorded".
    """

    async def inject_memory(
        ctx: ServerRequestContext, call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        if ctx.method not in _HANDSHAKE_METHODS or not isinstance(result, dict):
            return result
        try:
            instructions = await sync_to_async(instructions_with_memory)(
                corpus_address, user=_mcp_user.get()
            )
        except Exception as e:
            logger.warning(
                "MCP: no memory in the handshake of corpus %s: %s",
                corpus_address,
                type(e).__name__,
            )
            instructions = (
                f"{MCP_SCOPED_INSTRUCTIONS}\n\n{MCP_MEMORY_UNREADABLE_NOTICE}"
            )
        answer = {**result, "instructions": instructions}
        if "cacheScope" in result:
            answer["cacheScope"] = "private"
        return answer

    return inject_memory


async def _on_read_resource(
    ctx: ServerRequestContext,
    params: ReadResourceRequestParams,
    *,
    corpus_address: str | None = None,
) -> ReadResourceResult:
    """``on_read_resource`` handler shared by the global and scoped servers.

    ``corpus_address`` is the URL-bound corpus of a scoped server, which serves the
    resources of that corpus only.

    ``read_resource_handler`` returns the JSON payload as a string; this wraps
    it in the ``TextResourceContents`` envelope. Caller-side failures (a URI
    that matches no pattern, a corpus/document the caller cannot see, a
    missing object, an ambiguous slug) are surfaced as ``INVALID_PARAMS``
    JSON-RPC errors carrying the human-readable message — anything else is left
    to the SDK, which reports a generic internal error without leaking the
    exception text.
    """
    try:
        uri = params.uri
        if corpus_address is not None:
            uri = URIParser.bind(uri, corpus_address)
        text = await read_resource_handler(uri)
    except (
        ValueError,
        PermissionDenied,
        ValidationError,
        ObjectDoesNotExist,
        MultipleObjectsReturned,
    ) as e:
        raise MCPError(INVALID_PARAMS, str(e)) from e
    return ReadResourceResult(
        contents=[
            TextResourceContents(
                uri=params.uri, text=text, mime_type=MCP_RESOURCE_MIME_TYPE
            )
        ]
    )


def get_resource_template_definitions() -> list[ResourceTemplate]:
    """Resource URI templates advertised by the global (non-scoped) server.

    Each resource is advertised under the full corpus address and under the
    corpus slug alone, which ``CorpusService.get_by_slug`` may refuse. What is in a
    document is also advertised with the creator of the document.
    """
    templates: list[ResourceTemplate] = []
    for corpus_address, qualifier in (
        ("{creator_slug}/{corpus_slug}", ""),
        ("{corpus_slug}", " (by corpus slug alone; may be ambiguous)"),
    ):
        templates += [
            ResourceTemplate(
                uri_template=f"corpus://{corpus_address}",
                name="Public Corpus",
                description=f"Access public corpus metadata and contents{qualifier}",
                mime_type=MCP_RESOURCE_MIME_TYPE,
            ),
            ResourceTemplate(
                uri_template=f"document://{corpus_address}/{{document_slug}}",
                name="Public Document",
                description=f"Access public document with extracted text{qualifier}",
                mime_type=MCP_RESOURCE_MIME_TYPE,
            ),
            ResourceTemplate(
                uri_template=(
                    f"annotation://{corpus_address}/{{document_slug}}/{{annotation_id}}"
                ),
                name="Document Annotation",
                description=f"Access specific annotation on a document{qualifier}",
                mime_type=MCP_RESOURCE_MIME_TYPE,
            ),
            ResourceTemplate(
                uri_template=f"thread://{corpus_address}/threads/{{thread_id}}",
                name="Discussion Thread",
                description=(
                    f"Access public discussion thread with messages{qualifier}"
                ),
                mime_type=MCP_RESOURCE_MIME_TYPE,
            ),
        ]
    return templates + _document_resource_templates("{creator_slug}/{corpus_slug}")


def _document_resource_templates(corpus_address: str) -> list[ResourceTemplate]:
    """Templates that name one document, whoever else in the corpus has its slug."""
    document = f"{corpus_address}/{{document_creator_slug}}:{{document_slug}}"
    qualifier = "for when several documents in the corpus share the slug"
    return [
        ResourceTemplate(
            uri_template=f"document://{document}",
            name="Document by Creator",
            description=f"Access document with extracted text, {qualifier}",
            mime_type=MCP_RESOURCE_MIME_TYPE,
        ),
        ResourceTemplate(
            uri_template=f"annotation://{document}/{{annotation_id}}",
            name="Annotation by Document Creator",
            description=f"Access specific annotation on a document, {qualifier}",
            mime_type=MCP_RESOURCE_MIME_TYPE,
        ),
    ]


# Shared by every global tool that takes a ``corpus_slug``.
_CREATOR_SLUG_SCHEMA = {
    "type": "string",
    "description": (
        "creator_slug of the corpus, from list_public_corpuses. Corpus slugs are "
        "unique per creator only, so pass it whenever you know it"
    ),
}


# Shared by every tool that takes a ``document_slug``, global and scoped.
_DOCUMENT_CREATOR_SLUG_SCHEMA = {
    "type": "string",
    "description": (
        "document_creator_slug of the document, from list_documents. Document slugs "
        "are unique per creator only, so pass it with document_slug when several "
        "documents in the corpus share the slug"
    ),
}
_LIST_DOCUMENTS_DETAILS = (
    "The slug and document_creator_slug of a result together name that document to "
    "the other tools, as document_slug and document_creator_slug."
)


# Shared by the global and the scoped definitions of the memory tools.
_MEMORY_TOOL_DETAILS = (
    "It was written by people who can edit the corpus, for everyone who can open "
    "it. Null when memory is off for the corpus."
)
_NOTES_TOOL_DETAILS = (
    "Nobody else can read them. Null in an anonymous session and when memory is "
    "off for the corpus."
)


def get_tool_definitions() -> list[Tool]:
    """Tool catalogue advertised by the global (non-scoped) MCP server.

    Keep in lockstep with ``TOOL_HANDLERS`` — ``MCPNonScopedListToolsTest``
    pins the two registries against each other.
    """
    return [
        Tool(
            name="list_public_corpuses",
            description=(
                "List corpuses visible to the caller. Anonymous callers "
                "see only public, published corpuses. Authenticated "
                "callers additionally see private corpuses they own or "
                "have been granted read access to. The slug and "
                "creator_slug of a result together name that corpus to "
                "the other tools. (Name retained for backwards "
                "compatibility with existing MCP clients.)"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "description": "Max results (1-100)",
                    },
                    "offset": {
                        "type": "integer",
                        "default": 0,
                        "description": "Pagination offset",
                    },
                    "search": {
                        "type": "string",
                        "default": "",
                        "description": "Search filter",
                    },
                },
            },
        ),
        Tool(
            name="get_corpus_memory",
            annotations=ToolAnnotations(read_only_hint=True),
            description=f"Get the shared memory of a corpus. {_MEMORY_TOOL_DETAILS}",
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {
                        "type": "string",
                        "description": "Corpus identifier",
                    },
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                },
                "required": ["corpus_slug"],
            },
        ),
        Tool(
            name="get_my_corpus_notes",
            annotations=ToolAnnotations(read_only_hint=True),
            description=(
                "Get the signed-in user's own private notes on a corpus. "
                f"{_NOTES_TOOL_DETAILS}"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {
                        "type": "string",
                        "description": "Corpus identifier",
                    },
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                },
                "required": ["corpus_slug"],
            },
        ),
        Tool(
            name="list_documents",
            description=f"List documents in a corpus. {_LIST_DOCUMENTS_DETAILS}",
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {
                        "type": "string",
                        "description": "Corpus identifier",
                    },
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                    "search": {"type": "string", "default": ""},
                },
                "required": ["corpus_slug"],
            },
        ),
        Tool(
            name="get_document_text",
            description="Get extracted document text in bounded slices (char_offset/max_chars)",
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {
                        "type": "string",
                        "description": "Corpus identifier",
                    },
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "document_slug": {
                        "type": "string",
                        "description": "Document identifier",
                    },
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "char_offset": {
                        "type": "integer",
                        "default": 0,
                        "description": "Start offset into the extracted text",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Window size; use next_offset to paginate",
                    },
                },
                "required": ["corpus_slug", "document_slug"],
            },
        ),
        Tool(
            name="list_annotations",
            description=(
                "List/search a document's annotations (filter by page, "
                "label_text, text_contains, structural)"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {"type": "string"},
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "document_slug": {"type": "string"},
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "page": {
                        "type": "integer",
                        "description": "Filter to page number",
                    },
                    "label_text": {
                        "type": "string",
                        "description": "Filter by exact label text",
                    },
                    "text_contains": {
                        "type": "string",
                        "description": "Filter annotations whose text contains this substring",
                    },
                    "structural": {
                        "type": "boolean",
                        "description": "Filter: omit=all, true=structural only, false=human/analysis only",
                    },
                    "limit": {"type": "integer", "default": 100},
                    "offset": {"type": "integer", "default": 0},
                },
                "required": ["corpus_slug", "document_slug"],
            },
        ),
        Tool(
            name="list_relationships",
            description=(
                "List labeled source→target relationships in a corpus "
                "(or a single document) for explicit graph navigation"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {"type": "string"},
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "document_slug": {
                        "type": "string",
                        "description": "Optional document filter (corpus-wide when omitted)",
                    },
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "structural": {
                        "type": "boolean",
                        "description": "Filter: omit=all, true=structural only, false=human/analysis only",
                    },
                    "label_text": {
                        "type": "string",
                        "description": "Filter by exact relationship label",
                    },
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                },
                "required": ["corpus_slug"],
            },
        ),
        Tool(
            name="search_corpus",
            description=(
                "Search a corpus. Returns a ranked feed of passage and "
                "block hits (each tagged 'type'); semantic with a text fallback"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {"type": "string"},
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "query": {"type": "string", "description": "Search query"},
                    "limit": {
                        "type": "integer",
                        "default": 10,
                        "description": "Max hits (1-50)",
                    },
                    "granularity": {
                        "type": "string",
                        "enum": ["passage", "block", "both"],
                        "default": "both",
                        "description": (
                            "passage = annotation hits; block = aggregated "
                            "subtree-group hits; both = merged feed"
                        ),
                    },
                    "structural": {
                        "type": "boolean",
                        "description": "Filter passages: omit=all, true=structural only, false=human/analysis only",
                    },
                },
                "required": ["corpus_slug", "query"],
            },
        ),
        Tool(
            name="list_threads",
            description="List discussion threads in a corpus",
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {"type": "string"},
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "document_slug": {
                        "type": "string",
                        "description": "Optional document filter",
                    },
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "limit": {"type": "integer", "default": 20},
                    "offset": {"type": "integer", "default": 0},
                },
                "required": ["corpus_slug"],
            },
        ),
        Tool(
            name="get_thread_messages",
            description="Get messages in a thread",
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {"type": "string"},
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "thread_id": {"type": "integer"},
                    "flatten": {
                        "type": "boolean",
                        "default": False,
                        "description": "Return flat list",
                    },
                },
                "required": ["corpus_slug", "thread_id"],
            },
        ),
        Tool(
            name="create_thread_message",
            annotations=ToolAnnotations(read_only_hint=False),
            description="Create a new message in a thread (requires authenticated MCP session)",
            input_schema={
                "type": "object",
                "properties": {
                    "corpus_slug": {"type": "string"},
                    "creator_slug": _CREATOR_SLUG_SCHEMA,
                    "thread_id": {"type": "integer"},
                    "content": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_MESSAGE_LENGTH,
                    },
                    "parent_message_id": {"type": "integer"},
                },
                "required": ["corpus_slug", "thread_id", "content"],
            },
        ),
    ]


async def _on_list_no_resources(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListResourcesResult:
    """The global server exposes no concrete resources — only URI templates.

    Every resource requires parameters (a corpus slug at minimum), so clients
    discover them via ``resources/templates/list`` instead.
    """
    return ListResourcesResult(resources=[])


def create_mcp_server() -> Server:
    """Create and configure the global MCP server instance."""
    tools = get_tool_definitions()
    return Server(
        "opencontracts",
        instructions=MCP_GLOBAL_INSTRUCTIONS,
        on_list_resources=_on_list_no_resources,
        on_list_resource_templates=_build_on_list_resource_templates(
            get_resource_template_definitions()
        ),
        on_read_resource=_on_read_resource,
        on_list_tools=_build_on_list_tools(tools),
        on_call_tool=_build_on_call_tool(call_tool_handler, tools),
    )


# Create the global MCP server instance
mcp_server = create_mcp_server()

# =============================================================================
# CORPUS-SCOPED MCP SERVER SUPPORT
# =============================================================================
# Supports scoped MCP endpoints at /mcp/corpus/{creator_slug}/{corpus_slug}/ where
# all tools are automatically scoped to a specific corpus.
#
# ``corpus_address`` below is ``{creator_slug}/{corpus_slug}``. A bare corpus slug
# is an address too, but the ASGI app resolves it to the full address first
# (``validate_corpus_slug``), so a cached server never depends on which corpus a
# bare slug happens to mean to one caller.


def get_scoped_tool_definitions(corpus_address: str) -> list[Tool]:
    """
    Get tool definitions for a corpus-scoped MCP endpoint.

    These tools have no corpus parameters since the corpus is auto-injected
    from the URL path.

    Args:
        corpus_address: The corpus this endpoint is scoped to

    Returns:
        List of Tool definitions for the scoped endpoint
    """
    return [
        Tool(
            name="get_corpus_info",
            description=f"Get detailed information about the '{corpus_address}' corpus",
            input_schema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="get_corpus_memory",
            annotations=ToolAnnotations(read_only_hint=True),
            description=(
                f"Get the shared memory of the '{corpus_address}' corpus. "
                f"{_MEMORY_TOOL_DETAILS}"
            ),
            input_schema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="get_my_corpus_notes",
            annotations=ToolAnnotations(read_only_hint=True),
            description=(
                "Get the signed-in user's own private notes on the "
                f"'{corpus_address}' corpus. {_NOTES_TOOL_DETAILS}"
            ),
            input_schema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="list_documents",
            description=(
                f"List documents in the '{corpus_address}' corpus. "
                f"{_LIST_DOCUMENTS_DETAILS}"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                    "search": {"type": "string", "default": ""},
                },
            },
        ),
        Tool(
            name="get_document_text",
            description="Get extracted document text in bounded slices (char_offset/max_chars)",
            input_schema={
                "type": "object",
                "properties": {
                    "document_slug": {
                        "type": "string",
                        "description": "Document identifier",
                    },
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "char_offset": {
                        "type": "integer",
                        "default": 0,
                        "description": "Start offset into the extracted text",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Window size; use next_offset to paginate",
                    },
                },
                "required": ["document_slug"],
            },
        ),
        Tool(
            name="list_annotations",
            description=(
                "List/search a document's annotations (filter by page, "
                "label_text, text_contains, structural)"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "document_slug": {"type": "string"},
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "page": {
                        "type": "integer",
                        "description": "Filter to page number",
                    },
                    "label_text": {
                        "type": "string",
                        "description": "Filter by exact label text",
                    },
                    "text_contains": {
                        "type": "string",
                        "description": "Filter annotations whose text contains this substring",
                    },
                    "structural": {
                        "type": "boolean",
                        "description": "Filter: omit=all, true=structural only, false=human/analysis only",
                    },
                    "limit": {"type": "integer", "default": 100},
                    "offset": {"type": "integer", "default": 0},
                },
                "required": ["document_slug"],
            },
        ),
        Tool(
            name="list_relationships",
            description=(
                f"List labeled source→target relationships in the "
                f"'{corpus_address}' corpus (or a single document)"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "document_slug": {
                        "type": "string",
                        "description": "Optional document filter (corpus-wide when omitted)",
                    },
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "structural": {
                        "type": "boolean",
                        "description": "Filter: omit=all, true=structural only, false=human/analysis only",
                    },
                    "label_text": {
                        "type": "string",
                        "description": "Filter by exact relationship label",
                    },
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                },
                # No "required" key: the scoped endpoint binds the corpus from
                # the URL, so every remaining parameter is genuinely optional
                # (unlike the global schema, which requires "corpus_slug").
            },
        ),
        Tool(
            name="search_corpus",
            description=(
                f"Search the '{corpus_address}' corpus. Returns a ranked feed of "
                f"passage and block hits (each tagged 'type'); semantic with a "
                f"text fallback"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "limit": {
                        "type": "integer",
                        "default": 10,
                        "description": "Max hits (1-50)",
                    },
                    "granularity": {
                        "type": "string",
                        "enum": ["passage", "block", "both"],
                        "default": "both",
                        "description": (
                            "passage = annotation hits; block = aggregated "
                            "subtree-group hits; both = merged feed"
                        ),
                    },
                    "structural": {
                        "type": "boolean",
                        "description": "Filter passages: omit=all, true=structural only, false=human/analysis only",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="list_threads",
            description=f"List discussion threads in the '{corpus_address}' corpus",
            input_schema={
                "type": "object",
                "properties": {
                    "document_slug": {
                        "type": "string",
                        "description": "Optional document filter",
                    },
                    "document_creator_slug": _DOCUMENT_CREATOR_SLUG_SCHEMA,
                    "limit": {"type": "integer", "default": 20},
                    "offset": {"type": "integer", "default": 0},
                },
            },
        ),
        Tool(
            name="get_thread_messages",
            description="Get messages in a thread",
            input_schema={
                "type": "object",
                "properties": {
                    "thread_id": {"type": "integer"},
                    "flatten": {
                        "type": "boolean",
                        "default": False,
                        "description": "Return flat list",
                    },
                },
                "required": ["thread_id"],
            },
        ),
        Tool(
            name="create_thread_message",
            annotations=ToolAnnotations(read_only_hint=False),
            description=(
                "Create a new message in a thread within the "
                f"'{corpus_address}' corpus (requires authenticated MCP session). "
                "Note: the corpus is injected from the endpoint URL and must "
                "not be supplied by the client."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "thread_id": {"type": "integer"},
                    "content": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_MESSAGE_LENGTH,
                    },
                    "parent_message_id": {"type": "integer"},
                },
                "required": ["thread_id", "content"],
            },
        ),
    ]


def get_scoped_resource_definitions(
    corpus_address: str, limit: int = 50, user: UserOrAnonymous | None = None
) -> list[Resource]:
    """
    Get concrete resource definitions for a corpus-scoped MCP endpoint.

    Dynamically queries the database to list actual documents and threads
    in the corpus as readable resources. Uses CorpusDocumentService for
    proper document retrieval.

    Args:
        corpus_address: The corpus this endpoint is scoped to
        limit: Maximum number of documents/threads to include (default 50 each)

    Returns:
        List of concrete Resource definitions
    """
    from django.contrib.auth.models import AnonymousUser

    from opencontractserver.conversations.services import ConversationService
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.corpuses.services import (
        CorpusDocumentService,
        CorpusService,
    )

    resources: list[Resource] = []
    effective_user = user or AnonymousUser()

    try:
        corpus = CorpusService.get_by_address(effective_user, corpus_address)
    except Corpus.DoesNotExist:
        return resources

    # Add corpus resource
    resources.append(
        Resource(
            uri=f"corpus://{corpus_address}",
            name="Corpus",
            description=f"Access the '{corpus_address}' corpus metadata and contents",
            mime_type=MCP_RESOURCE_MIME_TYPE,
        )
    )

    # Add document resources using CorpusDocumentService
    for doc, address in CorpusDocumentService.get_addressed_documents(
        effective_user, corpus, limit
    ):
        resources.append(
            Resource(
                uri=f"document://{corpus_address}/{address}",
                name=f"Document: {doc.title or doc.slug}",
                description=doc.description[:100] if doc.description else "Document",
                mime_type=MCP_RESOURCE_MIME_TYPE,
            )
        )

    # Add thread resources
    threads = ConversationService.get_threads_for_corpus(
        effective_user, corpus.pk
    ).order_by("-created")[:limit]
    for thread in threads:
        resources.append(
            Resource(
                uri=f"thread://{corpus_address}/threads/{thread.id}",
                name=f"Thread: {thread.title or f'Thread {thread.id}'}",
                description=(
                    thread.description[:100]
                    if thread.description
                    else "Discussion thread"
                ),
                mime_type=MCP_RESOURCE_MIME_TYPE,
            )
        )

    return resources


def get_scoped_resource_template_definitions(
    corpus_address: str,
) -> list[ResourceTemplate]:
    """
    Get resource template definitions for a corpus-scoped MCP endpoint.

    Args:
        corpus_address: The corpus this endpoint is scoped to

    Returns:
        List of ResourceTemplate definitions for parameterized resources
    """
    return [
        ResourceTemplate(
            uri_template=f"document://{corpus_address}/{{document_slug}}",
            name="Document",
            description="Access document with extracted text",
            mime_type=MCP_RESOURCE_MIME_TYPE,
        ),
        ResourceTemplate(
            uri_template=f"annotation://{corpus_address}/{{document_slug}}/{{annotation_id}}",
            name="Annotation",
            description="Access specific annotation on a document",
            mime_type=MCP_RESOURCE_MIME_TYPE,
        ),
        ResourceTemplate(
            uri_template=f"thread://{corpus_address}/threads/{{thread_id}}",
            name="Discussion Thread",
            description="Access discussion thread with messages",
            mime_type=MCP_RESOURCE_MIME_TYPE,
        ),
        *_document_resource_templates(corpus_address),
    ]


def create_scoped_mcp_server(corpus_address: str) -> Server:
    """
    Create an MCP server instance scoped to a specific corpus.

    All tools will automatically operate within the context of the specified corpus.
    Validates corpus permissions on every tool call to prevent access after
    corpus becomes private.

    Args:
        corpus_address: The corpus to scope the server to

    Returns:
        Configured MCP Server instance scoped to the corpus
    """
    scoped_handlers = get_scoped_tool_handlers(corpus_address)
    scoped_tools = get_scoped_tool_definitions(corpus_address)

    async def on_list_resources(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListResourcesResult:
        """List concrete resources visible to the caller in this scoped corpus."""
        # Use sync_to_async since this queries the database
        try:
            resources = await _answer(
                get_scoped_resource_definitions, corpus_address, user=_mcp_user.get()
            )
        except MultipleObjectsReturned as e:
            raise MCPError(INVALID_PARAMS, str(e)) from e
        return ListResourcesResult(resources=resources)

    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        """
        Execute scoped tool and return results.

        Validates corpus permissions on every call to prevent access
        if corpus becomes private between manager creation and tool execution.
        Includes per-tool rate limiting via the shared engine.

        Structure mirrors the non-scoped ``call_tool_handler`` so every
        error path is recorded exactly once:
          * Unknown-tool check sits *outside* the ``try`` so the ``ValueError``
            it raises is not also caught by ``except Exception``.
          * Corpus-visibility check sits *inside* the ``try`` so its
            ``PermissionDenied`` flows through ``_record_and_return_tool_error``
            and becomes a structured ``{"error": ...}`` LLM-facing payload.
          * Do not reintroduce a pre-raise ``arecord_mcp_tool_call`` for either
            check — the structured-error handler and ``except Exception`` already
            record. Earlier revisions recorded twice, which silently inflated
            failure counts in telemetry.
        """
        await _check_per_tool_rate_limit(name)

        # Pick up the authenticated user (if any) from the ASGI-level
        # ContextVar so scoped endpoints honor per-user visibility.
        user = _mcp_user.get()

        # Unknown-tool guard outside the try block — mirrors the non-scoped
        # dispatcher. Records once and propagates as a transport error, which
        # is acceptable because clients discover tools via ``tools/list`` so
        # this path is unreachable in normal use.
        handler = scoped_handlers.get(name)
        if not handler:
            await arecord_mcp_tool_call(
                name,
                success=False,
                error_type="UnknownTool",
            )
            raise ValueError(f"Unknown tool: {name}")

        try:
            # Re-validate corpus on every tool call so corpora that go private
            # after the scoped manager was cached still surface a structured
            # permission-denied result rather than a transport error. Kept
            # inside the try block so Django's ``PermissionDenied`` is caught
            # by the structured-error branch below (Python's ``PermissionError``
            # would route through ``except Exception`` and bubble up as a raw
            # transport error — do not change to ``PermissionError``).
            if not await validate_corpus_slug(corpus_address, user):
                raise PermissionDenied(f"Corpus '{corpus_address}' is not accessible")

            # Run synchronous Django ORM handlers in thread pool. All scoped
            # handlers accept an optional `user`; passing None preserves
            # anonymous semantics for unauthenticated callers.
            # ``_safe_tool_arguments`` drops any client-supplied ``user`` and
            # rejects unknown arguments (validated against the wrapped tool's
            # real signature) so bad kwargs surface as structured errors.
            safe_arguments = _safe_tool_arguments(handler, name, arguments)
            result = await _call_tool(name, handler, user=user, **safe_arguments)
            await arecord_mcp_tool_call(
                name,
                success=True,
            )
            return [TextContent(type="text", text=json.dumps(result, indent=2))]
        except (PermissionDenied, ValidationError, ObjectDoesNotExist) as e:
            # Same rationale as the non-scoped dispatcher: surface permission
            # failures, Django input-validation errors and not-found lookups
            # as structured tool results so the LLM can react to them.
            return await _record_and_return_tool_error(
                e,
                name=name,
            )
        except Exception as e:
            await arecord_mcp_tool_call(
                name,
                success=False,
                error_type=type(e).__name__,
            )
            raise

    server: Server = Server(
        f"opencontracts-corpus-{corpus_address}",
        instructions=MCP_SCOPED_INSTRUCTIONS,
        on_list_resources=on_list_resources,
        on_list_resource_templates=_build_on_list_resource_templates(
            get_scoped_resource_template_definitions(corpus_address)
        ),
        # Resource reads reuse the global handler (it validates corpus access).
        on_read_resource=partial(_on_read_resource, corpus_address=corpus_address),
        on_list_tools=_build_on_list_tools(scoped_tools),
        on_call_tool=_build_on_call_tool(call_tool, scoped_tools),
    )
    server.middleware.append(_build_memory_injector(corpus_address))
    return server


# =============================================================================
# CACHE MANAGEMENT FOR SCOPED MCP ENDPOINTS
# =============================================================================
# TTL+LRU cache to prevent unbounded memory growth while maintaining performance.
# - TTL: Entries expire after 1 hour to handle corpus permission changes
# - LRU: Maximum 100 entries, evicts least-recently-used when full
# - Async cleanup: Properly closes async contexts on eviction


class TTLLRUCache:
    """
    A cache with TTL expiration and LRU eviction.

    Thread-safe for concurrent access via asyncio.Lock.
    Calls cleanup_callback when items are evicted.

    Thread Safety / Event Loop Notes:
    ---------------------------------
    The asyncio.Lock is created lazily on first use within an async context.
    This cache is designed for use within a single event loop (the ASGI server's
    main event loop). The lock provides safety for concurrent coroutines within
    that loop.

    Important limitations:
    - All async methods (get, set, remove, clear) must be called from async contexts
    - The cache should be instantiated at module level (as done for _scoped_session_managers
      and _scoped_lifespan_managers) and used within the ASGI application
    - __len__ is not async-safe and should only be used for monitoring/debugging

    The cleanup_callback runs synchronously within the lock, so it should be fast.
    For async cleanup (like shutting down MCP session managers), the callback
    should schedule async work via loop.create_task() rather than awaiting directly.
    """

    def __init__(
        self,
        maxsize: int = 100,
        ttl_seconds: float = 3600,  # 1 hour default
        cleanup_callback: Callable[[str, Any], None] | None = None,
    ) -> None:
        self._maxsize = maxsize
        self._ttl_seconds = ttl_seconds
        self._cleanup_callback = cleanup_callback
        self._cache: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> Any | None:
        """Get item from cache, returns None if not found or expired."""
        async with self._lock:
            if key not in self._cache:
                return None

            value, timestamp = self._cache[key]
            if time.time() - timestamp > self._ttl_seconds:
                # Expired - remove and cleanup
                del self._cache[key]
                if self._cleanup_callback:
                    self._cleanup_callback(key, value)
                logger.debug(f"Cache entry expired: {key}")
                return None

            # Move to end (most recently used)
            self._cache.move_to_end(key)
            return value

    async def set(self, key: str, value: Any) -> None:
        """Set item in cache, evicting LRU if at capacity."""
        async with self._lock:
            # If key exists, remove it first (to update timestamp)
            if key in self._cache:
                del self._cache[key]

            # Evict LRU entries if at capacity
            while len(self._cache) >= self._maxsize:
                oldest_key, (oldest_value, _) = self._cache.popitem(last=False)
                if self._cleanup_callback:
                    self._cleanup_callback(oldest_key, oldest_value)
                logger.info(f"Cache LRU eviction: {oldest_key}")

            self._cache[key] = (value, time.time())

    async def remove(self, key: str) -> bool:
        """Remove item from cache. Returns True if removed."""
        async with self._lock:
            if key in self._cache:
                value, _ = self._cache.pop(key)
                if self._cleanup_callback:
                    self._cleanup_callback(key, value)
                return True
            return False

    async def clear(self) -> None:
        """Clear all items from cache, calling cleanup on each."""
        async with self._lock:
            for key, (value, _) in list(self._cache.items()):
                if self._cleanup_callback:
                    self._cleanup_callback(key, value)
            self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)


def _cleanup_lifespan_manager(key: str, manager: ScopedMCPLifespanManager) -> None:
    """Cleanup callback for evicted lifespan managers."""
    logger.info(f"Cleaning up lifespan manager for corpus: {key}")
    # Schedule async cleanup in the event loop
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            loop.create_task(manager.shutdown())
    except RuntimeError as e:
        # No event loop available - log and skip async cleanup
        # This can happen during interpreter shutdown or when called from non-async context
        logger.warning(
            f"Could not schedule cleanup for lifespan manager '{key}': {e}. "
            "Resources may not be fully released."
        )


def _cleanup_session_manager(key: str, manager: StreamableHTTPSessionManager) -> None:
    """Cleanup callback for evicted session managers."""
    logger.info(f"Cleaning up session manager for corpus: {key}")
    # StreamableHTTPSessionManager doesn't require explicit cleanup in stateless mode


# Caches for scoped managers with TTL (1 hour) and LRU eviction (max 100 entries).
# Keyed by the full corpus address: a bare slug can mean a different corpus to
# each caller.
_scoped_session_managers: TTLLRUCache = TTLLRUCache(
    maxsize=100, ttl_seconds=3600, cleanup_callback=_cleanup_session_manager
)
_scoped_lifespan_managers: TTLLRUCache = TTLLRUCache(
    maxsize=100, ttl_seconds=3600, cleanup_callback=_cleanup_lifespan_manager
)


class ScopedMCPLifespanManager:
    """
    Manages the lifecycle of a scoped MCP session manager.

    Handles proper startup and shutdown of async contexts.
    """

    def __init__(self, corpus_address: str) -> None:
        self.corpus_address = corpus_address
        self.corpus_slug, _ = parse_corpus_address(corpus_address)
        self._started = False
        self._run_context: AbstractAsyncContextManager[None] | None = None
        self._lock = asyncio.Lock()

    async def ensure_started(self) -> StreamableHTTPSessionManager:
        """
        Ensure the scoped session manager is running.

        Returns:
            The session manager instance for this corpus.
        """
        async with self._lock:
            if not self._started:
                manager = await get_scoped_session_manager(self.corpus_address)
                self._run_context = manager.run()
                await self._run_context.__aenter__()
                self._started = True
                logger.info(
                    f"MCP Scoped StreamableHTTP session manager started for corpus: {self.corpus_slug}"
                )
            return await get_scoped_session_manager(self.corpus_address)

    async def shutdown(self) -> None:
        """
        Shutdown the scoped session manager, properly closing async context.

        Called during cache eviction or server shutdown.
        """
        async with self._lock:
            if self._started and self._run_context:
                try:
                    await self._run_context.__aexit__(None, None, None)
                    logger.info(
                        f"MCP Scoped StreamableHTTP session manager stopped for corpus: {self.corpus_slug}"
                    )
                except Exception as e:
                    logger.warning(
                        f"Error shutting down scoped session manager for {self.corpus_slug}: {e}"
                    )
                finally:
                    self._started = False
                    self._run_context = None


async def get_scoped_session_manager(
    corpus_address: str,
) -> StreamableHTTPSessionManager:
    """
    Get or create a session manager for a corpus-scoped MCP endpoint.

    Uses TTL+LRU cache to prevent unbounded memory growth.
    """
    manager = await _scoped_session_managers.get(corpus_address)
    if manager is None:
        scoped_server = create_scoped_mcp_server(corpus_address)
        manager = StreamableHTTPSessionManager(
            app=scoped_server,
            event_store=None,
            json_response=False,
            stateless=True,
        )
        await _scoped_session_managers.set(corpus_address, manager)
    return manager


async def get_scoped_lifespan_manager(corpus_address: str) -> ScopedMCPLifespanManager:
    """
    Get or create a lifespan manager for a corpus-scoped MCP endpoint.

    Uses TTL+LRU cache to prevent unbounded memory growth.
    """
    manager = await _scoped_lifespan_managers.get(corpus_address)
    if manager is None:
        manager = ScopedMCPLifespanManager(corpus_address)
        await _scoped_lifespan_managers.set(corpus_address, manager)
    return manager


async def validate_corpus_slug(
    corpus_address: str, user: UserOrAnonymous | None = None
) -> str | None:
    """
    Resolve a corpus address to the one corpus it names for the caller.

    Args:
        corpus_address: ``{creator_slug}/{corpus_slug}``, or a bare corpus slug
        user: Optional authenticated user; None preserves anonymous behavior.

    Returns:
        The full address of the corpus, or None if the caller can read no such
        corpus

    Raises:
        Corpus.MultipleObjectsReturned: A bare slug matches several corpuses the
            caller can read, and none is their own
    """
    from django.contrib.auth.models import AnonymousUser

    from opencontractserver.corpuses.models import Corpus

    def _resolve() -> str | None:
        try:
            corpus = CorpusService.get_by_address(
                user or AnonymousUser(), corpus_address
            )
        except Corpus.DoesNotExist:
            return None
        corpus_slug, _ = parse_corpus_address(corpus_address)
        return format_corpus_address(corpus_slug, corpus.creator.slug)

    return await sync_to_async(_resolve)()


# Session manager for stateless HTTP transport
# Stateless mode = no session handshake required, each request is independent
# This avoids the "Received request before initialization was complete" bug
# that affected the older SSE transport
session_manager: StreamableHTTPSessionManager | None = None


def get_session_manager() -> StreamableHTTPSessionManager:
    """Get or create the session manager instance."""
    global session_manager
    if session_manager is None:
        session_manager = StreamableHTTPSessionManager(
            app=mcp_server,
            event_store=None,  # No resumability needed for stateless
            json_response=False,  # Use SSE streaming for responses
            stateless=True,  # Key: each request is independent
        )
    return session_manager


class MCPLifespanManager:
    """
    Manages the MCP session manager lifecycle within Django's ASGI context.

    Since Django doesn't have a native lifespan protocol like Starlette,
    we manage the session manager's run() context lazily on first request.
    """

    def __init__(self) -> None:
        self._started = False
        self._run_context: AbstractAsyncContextManager[None] | None = None
        self._lock = asyncio.Lock()

    async def ensure_started(self) -> None:
        """Ensure the session manager is running."""
        async with self._lock:
            if not self._started:
                manager = get_session_manager()
                self._run_context = manager.run()
                await self._run_context.__aenter__()
                self._started = True
                logger.info("MCP StreamableHTTP session manager started")


# Global lifespan manager for Streamable HTTP
lifespan_manager = MCPLifespanManager()

# SSE transport for backward compatibility with older clients
# The SSE transport is deprecated but some clients still use it
sse_transport = SseServerTransport("/sse/messages/")


async def handle_sse_connection(request: Request) -> Response:
    """
    Handle SSE connection for deprecated SSE transport.

    This endpoint establishes an SSE stream and runs the MCP server
    to handle client requests sent via POST to /sse/messages/.
    """
    async with sse_transport.connect_sse(
        request.scope, request.receive, request._send
    ) as (read_stream, write_stream):
        await mcp_server.run(
            read_stream,
            write_stream,
            mcp_server.create_initialization_options(),
        )
    # Return empty response after SSE stream closes
    return Response()


# Create Starlette app for SSE transport routes
sse_starlette_app = Starlette(
    routes=[
        Route("/sse", endpoint=handle_sse_connection, methods=["GET"]),
        Mount("/sse/messages/", app=sse_transport.handle_post_message),
    ]
)


ASGIScope = MutableMapping[str, Any]
ASGIMessage = MutableMapping[str, Any]
ASGIReceive = Callable[[], Awaitable[ASGIMessage]]
ASGISend = Callable[[ASGIMessage], Awaitable[None]]
ASGIApp = Callable[[ASGIScope, ASGIReceive, ASGISend], Awaitable[None]]


def create_mcp_asgi_app() -> ASGIApp:
    """
    Create an ASGI application that handles MCP requests.

    Supports multiple transports and scoping modes:
    - Streamable HTTP at /mcp (recommended, stateless mode)
    - Corpus-scoped HTTP at /mcp/corpus/{creator_slug}/{corpus_slug}/ (scoped to
      single corpus); /mcp/corpus/{corpus_slug}/ also works while the slug matches
      one corpus the caller can read
    - SSE at /sse (deprecated, for backward compatibility)

    All requests are delegated to the appropriate transport handler.
    Telemetry context is set for each request to track client IP and transport.
    """
    # Regex to match corpus-scoped endpoints: /mcp/corpus/{corpus_address}, with or
    # without a trailing slash. Shares the address pattern of the resource URIs.
    corpus_path_pattern = re.compile(
        rf"^{MCP_SCOPED_PATH}/({URIParser.CORPUS_ADDRESS_PATTERN})/?$"
    )

    async def app(scope: ASGIScope, receive: ASGIReceive, send: ASGISend) -> None:
        if scope["type"] != "http":
            return

        # CORS — MCP requests bypass Django, so django-cors-headers never runs
        # here. Answer browser preflights and decorate every response below so
        # browser clients (and the MCP Inspector) can read the auth challenge.
        origin = _request_origin(scope)
        if scope.get("method") == "OPTIONS":
            preflight = (
                _cors_preflight_headers(origin)
                if (origin and origin in _mcp_cors_allowlist())
                else []
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 204,
                    "headers": preflight + [[b"content-length", b"0"]],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        # Wrap ``send`` BEFORE the rate-limit and JWT-validation branches below
        # so every error response (429, 401) also carries CORS headers. Do not
        # move this past those checks or the auth challenge becomes unreadable
        # to cross-origin browser clients.
        send = _wrap_send_with_cors(send, _cors_actual_headers(origin))

        # Store scope in ContextVar so tool handlers can access it
        # for per-tool rate limiting.  The token is saved so we can
        # reset it in the finally block, preventing stale scope data
        # from leaking into subsequent requests on the same task.
        _scope_token = _mcp_asgi_scope.set(scope)
        try:
            # Rate limit before JWT validation so invalid-token traffic still
            # consumes the same global MCP bucket as ordinary requests.
            is_limited, error_msg, retry_after = await check_mcp_rate_limit(scope)
            if is_limited:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            [b"content-type", b"application/json"],
                            [b"retry-after", str(retry_after).encode()],
                        ],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": json.dumps(
                            {
                                "error": error_msg,
                                "hint": "Please wait before making more requests",
                                "retry_after": retry_after,
                            }
                        ).encode(),
                    }
                )
                return

            # Resolve the per-request user up-front so we can use a single
            # _mcp_user.set() / .reset() pair.  Stacked sets are fragile —
            # adding another set between the original .set(None) and .set(user)
            # would silently break the reset chain.
            user_for_request: UserOrAnonymous | None = None
            token = _extract_bearer_token(scope)
            if token:
                try:
                    user_for_request = await sync_to_async(get_user_from_jwt_token)(
                        token
                    )
                    logger.info(
                        "MCP: authenticated user pk=%s",
                        getattr(user_for_request, "pk", None),
                    )
                except (JSONWebTokenExpired, JSONWebTokenError) as exc:
                    logger.warning(
                        "MCP: rejected invalid JWT (%s)", exc.__class__.__name__
                    )
                    await _send_auth_challenge(
                        scope,
                        send,
                        detail="Invalid or expired authentication token",
                    )
                    return
            elif _path_requires_auth(scope.get("path", "")):
                # Authenticated entrypoint (/mcp/me) with no credential: issue
                # the 401 challenge so interactive clients (Claude, ChatGPT)
                # start the OAuth flow. The public /mcp endpoint, by contrast,
                # falls through to anonymous (public-only) access below.
                logger.info(
                    "MCP: unauthenticated request to %s; issuing 401 challenge",
                    scope.get("path", ""),
                )
                await _send_auth_challenge(
                    scope, send, detail="Authentication required"
                )
                return

            _user_token = _mcp_user.set(user_for_request)
            try:
                path = scope.get("path", "")
                # Over SSE a call outlives its request, and its session lasts for hours.
                # There each call stores its own (``_answer``).
                over_sse = path == "/sse" or path.startswith("/sse/")
                with acting_as(user_for_request), coming_by("mcp", path):
                    async with (
                        nullcontext() if over_sse else refusals.stored_afterwards()
                    ):
                        await _handle_mcp_request(scope, receive, send)
            finally:
                _mcp_user.reset(_user_token)
        finally:
            _mcp_asgi_scope.reset(_scope_token)

    async def _handle_mcp_request(
        scope: ASGIScope, receive: ASGIReceive, send: ASGISend
    ) -> None:
        path = scope.get("path", "")

        # Check for corpus-scoped endpoint: /mcp/corpus/{corpus_address}/
        corpus_match = corpus_path_pattern.match(path)
        if corpus_match:
            corpus_address = corpus_match.group(1)

            # Set telemetry context for this request
            client_ip = get_client_ip_from_scope(scope)
            user_agent = get_user_agent_from_scope(scope)
            await aset_request_context(
                client_ip=client_ip,
                transport="streamable_http_scoped",
                user_agent=user_agent,
            )

            # Find the one corpus this address names for this request's user. Its
            # full address binds the scoped server, also when the URL has only
            # the corpus slug.
            scoped_address: str | None = None
            status = 404
            error = f"Corpus '{corpus_address}' not found or not accessible"
            try:
                scoped_address = await validate_corpus_slug(
                    corpus_address, _mcp_user.get()
                )
            except MultipleObjectsReturned as e:
                status, error = 409, str(e)
            if not scoped_address:
                try:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": status,
                            "headers": [[b"content-type", b"application/json"]],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": json.dumps(
                                {
                                    "error": error,
                                    "hint": (
                                        "Use /mcp/corpus/{creator_slug}/{corpus_slug}/ "
                                        "with the slugs of an accessible corpus"
                                    ),
                                }
                            ).encode(),
                        }
                    )
                finally:
                    clear_request_context()
                return

            # Ensure scoped session manager is running and get the manager
            scoped_lifespan = await get_scoped_lifespan_manager(scoped_address)
            scoped_manager = await scoped_lifespan.ensure_started()

            try:
                await scoped_manager.handle_request(scope, receive, send)
                await arecord_mcp_request(
                    MCP_SCOPED_PATH,
                    method=scope.get("method", "POST"),
                    success=True,
                )
            except Exception as e:
                logger.error(f"MCP Scoped Streamable HTTP request error: {e}")
                await arecord_mcp_request(
                    MCP_SCOPED_PATH,
                    method=scope.get("method", "POST"),
                    success=False,
                    error_type=type(e).__name__,
                )
                # Try to send error response; if this fails (client disconnect), log it
                try:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 500,
                            "headers": [[b"content-type", b"application/json"]],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": json.dumps({"error": str(e)}).encode(),
                        }
                    )
                except Exception as send_error:
                    logger.warning(
                        f"Failed to send error response for scoped MCP request: {send_error}"
                    )
            finally:
                clear_request_context()
            return

        # Handle global Streamable HTTP endpoint (recommended). The
        # authenticated variant (/mcp/me) shares the same stateless server and
        # tool set; the only difference is the 401-on-missing-token gate that
        # ran in ``app()`` above. Auth state is carried per-request via the
        # ``_mcp_user`` ContextVar, so one session manager serves both.
        # NOTE: this matches the authed entrypoint by EXACT path, while
        # ``_path_requires_auth`` (in ``app()``) gates the whole ``/mcp/me/``
        # subtree via ``startswith``. A future corpus-scoped sub-path like
        # ``/mcp/me/corpus/foo/`` therefore authenticates in ``app()`` and then
        # falls through to the endpoint-catalog 404 in the ``else`` branch
        # below — an intentional, benign outcome while ``/mcp/me`` sub-paths are
        # deferred (the caller gets a helpful list of real endpoints, not a bare
        # error). Extend this exact-match tuple when those sub-paths land.
        if path in ("/mcp/", "/mcp", "/mcp/me", "/mcp/me/"):
            authed = _path_requires_auth(path)
            endpoint_label = MCP_AUTHED_PATH if authed else "/mcp"
            # Set telemetry context for this request
            client_ip = get_client_ip_from_scope(scope)
            user_agent = get_user_agent_from_scope(scope)
            await aset_request_context(
                client_ip=client_ip,
                transport="streamable_http_authed" if authed else "streamable_http",
                user_agent=user_agent,
            )

            # Ensure session manager is running
            await lifespan_manager.ensure_started()

            manager = get_session_manager()
            try:
                await manager.handle_request(scope, receive, send)
                # Record successful request telemetry
                await arecord_mcp_request(
                    endpoint_label, method=scope.get("method", "POST"), success=True
                )
            except Exception as e:
                logger.error(f"MCP Streamable HTTP request error: {e}")
                # Record error telemetry before clearing context
                await arecord_mcp_request(
                    endpoint_label,
                    method=scope.get("method", "POST"),
                    success=False,
                    error_type=type(e).__name__,
                )
                # Try to send error response; if this fails (client disconnect), log it
                try:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 500,
                            "headers": [[b"content-type", b"application/json"]],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": json.dumps({"error": str(e)}).encode(),
                        }
                    )
                except Exception as send_error:
                    logger.warning(
                        f"Failed to send error response for MCP request: {send_error}"
                    )
            finally:
                clear_request_context()

        # Handle deprecated SSE transport for backward compatibility
        elif path == "/sse" or path.startswith("/sse/"):
            # Set telemetry context for this request
            client_ip = get_client_ip_from_scope(scope)
            user_agent = get_user_agent_from_scope(scope)
            await aset_request_context(
                client_ip=client_ip,
                transport="sse",
                user_agent=user_agent,
            )

            try:
                await sse_starlette_app(scope, receive, send)
                # Record successful request telemetry
                await arecord_mcp_request(
                    "/sse", method=scope.get("method", "GET"), success=True
                )
            except Exception as e:
                logger.error(f"MCP SSE request error: {e}")
                # Record error telemetry before clearing context
                await arecord_mcp_request(
                    "/sse",
                    method=scope.get("method", "GET"),
                    success=False,
                    error_type=type(e).__name__,
                )
                # Try to send error response; if this fails (client disconnect), log it
                try:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 500,
                            "headers": [[b"content-type", b"application/json"]],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": json.dumps({"error": str(e)}).encode(),
                        }
                    )
                except Exception as send_error:
                    logger.warning(
                        f"Failed to send error response for SSE request: {send_error}"
                    )
            finally:
                clear_request_context()

        else:
            # Return 404 with helpful information about available endpoints
            try:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 404,
                        "headers": [[b"content-type", b"application/json"]],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": json.dumps(
                            {
                                "error": "Not found",
                                "endpoints": {
                                    "streamable_http": {
                                        "path": "/mcp",
                                        "methods": ["POST", "GET"],
                                        "description": "MCP Streamable HTTP endpoint (recommended)",
                                    },
                                    "streamable_http_authenticated": {
                                        "path": "/mcp/me",
                                        "methods": ["POST", "GET"],
                                        "description": (
                                            "Authenticated MCP endpoint "
                                            "(Bearer/OAuth required; serves "
                                            "private + public resources)"
                                        ),
                                    },
                                    "corpus_scoped_qualified": {
                                        "path": "/mcp/corpus/{creator_slug}/{corpus_slug}/",
                                        "methods": ["POST", "GET"],
                                        "description": "Corpus-scoped MCP endpoint (shareable link for single corpus)",
                                    },
                                    "corpus_scoped": {
                                        "path": "/mcp/corpus/{corpus_slug}/",
                                        "methods": ["POST", "GET"],
                                        "description": (
                                            "Older shareable link for single corpus; "
                                            "refused when the slug is ambiguous"
                                        ),
                                    },
                                    "sse": {
                                        "path": "/sse",
                                        "methods": ["GET"],
                                        "description": "MCP SSE endpoint (deprecated, for backward compatibility)",
                                    },
                                },
                            }
                        ).encode(),
                    }
                )
            finally:
                # Ensure context is cleared even for 404 responses
                clear_request_context()

    return app


# ASGI application for mounting in Django
mcp_asgi_app = create_mcp_asgi_app()


async def main() -> None:
    """Run MCP server with stdio transport (for CLI usage)."""
    # Set telemetry context for stdio transport (no client IP available)
    set_request_context(client_ip=None, transport="stdio")
    try:
        async with stdio_server() as streams:
            await mcp_server.run(
                streams[0],  # read_stream
                streams[1],  # write_stream
                mcp_server.create_initialization_options(),
            )
    finally:
        clear_request_context()


if __name__ == "__main__":
    # Setup Django before running
    import os

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.local")

    import django

    django.setup()

    asyncio.run(main())
