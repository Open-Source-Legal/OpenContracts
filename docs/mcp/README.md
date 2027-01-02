# OpenContracts MCP Server

## TL;DR

OpenContracts exposes a read-mostly [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for AI assistants to access corpuses, documents, annotations, relationships, and discussion threads. Anonymous callers can read public resources; authenticated callers can also access private resources available to them and post messages in visible, unlocked threads.

**Endpoints**:
- **Global** (all public corpuses, anonymous): `POST /mcp/` or `GET /mcp/`
- **Authenticated** (public + your private resources): `POST /mcp/me/` or `GET /mcp/me/`
- **Corpus-Scoped** (single corpus): `POST /mcp/corpus/{creator_slug}/{corpus_slug}/` or `GET /mcp/corpus/{creator_slug}/{corpus_slug}/`
- **SSE** (deprecated): `GET /sse/`, `POST /sse/messages/`

**Scope**: `/mcp/` and `/mcp/corpus/...` expose public resources to anonymous
callers; `/mcp/me/` requires sign-in and additionally exposes private resources
the authenticated user owns or is shared on. A valid `Authorization: Bearer
<JWT>` is honored on *any* endpoint.

**Auth**: Optional on `/mcp/` (anonymous = public only). Required on `/mcp/me/`,
which returns `401 + WWW-Authenticate` to unauthenticated callers so interactive
clients (Claude web/desktop, ChatGPT) start the OAuth 2.1 sign-in flow. See
[Authentication](#authentication) below.

### Claude Desktop Quick Start

**Global Access** (all public corpuses):

Add to `~/.config/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "opencontracts": {
      "command": "npx",
      "args": [
        "mcp-remote",
        "https://your-instance.com/mcp/"
      ]
    }
  }
}
```

**Corpus-Scoped Access** (single corpus - shareable link):

```json
{
  "mcpServers": {
    "my-legal-corpus": {
      "command": "npx",
      "args": [
        "mcp-remote",
        "https://your-instance.com/mcp/corpus/creator-slug/my-corpus-slug/"
      ]
    }
  }
}
```

> **Tip**: Corpus-scoped links are ideal for sharing with collaborators. They provide focused access to a specific corpus without needing to know the corpus slug. The MCP button on a corpus page copies the link.

---

## Naming a Corpus

A corpus slug is unique per creator only, so two users can each have a corpus
with the same slug. Two slugs together name one corpus, as in the web app's
`/c/{creator}/{corpus}` links. `list_public_corpuses` returns both for every
corpus, as `slug` and `creator_slug`.

| Where | One corpus | Corpus slug alone |
|-------|------------|-------------------|
| Scoped endpoint | `/mcp/corpus/{creator_slug}/{corpus_slug}/` | `/mcp/corpus/{corpus_slug}/` |
| Global tools | `corpus_slug` and `creator_slug` | `corpus_slug` |
| Resource URIs | `document://{creator_slug}/{corpus_slug}/{document_slug}` | `document://{corpus_slug}/{document_slug}` |
| `GET /api/search/` | `corpus` and `creator` | `corpus` |

The corpus slug alone keeps older links and clients working. It means the
caller's own corpus first, or else the only one with that slug that the caller
can read. If several match and none is the caller's own, the request fails with
an error that lists the full form of each (HTTP `409` on the scoped endpoint and
`/api/search/`). If the caller can read none, the answer is the same whether or
not such a corpus exists.

> **Share the full form.** A link with only the corpus slug can lead each person
> to a different corpus: their own, or another user's public one if they cannot
> read yours. `get_corpus_info` shows whose
> corpus a link leads to, as `creator_slug`.

The lookup is
[`CorpusService.get_by_slug`](https://github.com/Open-Source-Legal/OpenContracts/blob/main/opencontractserver/corpuses/services/corpus_service.py).

## Naming a Document

Document slugs are unique per creator only too. Everyone who can write to a corpus
can add documents to it, so two documents in one corpus can have the same slug.
The slug and the creator of the document together name one. `list_documents` and
`search_corpus` return both, the creator as `document_creator_slug`.

| Where | One document | Document slug alone |
|-------|--------------|---------------------|
| Tools, on every endpoint | `document_slug` and `document_creator_slug` | `document_slug` |
| Resource URIs | `document://{creator_slug}/{corpus_slug}/{document_creator_slug}:{document_slug}` | `document://{creator_slug}/{corpus_slug}/{document_slug}` |

`creator_slug` is always the creator of the corpus, who need not be the creator of
the document.

The document slug alone works as long as it matches one document that the caller can
read in the corpus. If it matches several, the request fails with an error that
lists `{document_creator_slug}:{document_slug}` for each. Unlike for a corpus, the
caller's own document does not come first: in a shared corpus they may well mean the
other one. A document that the caller cannot read is never counted or listed, and
naming it gets the answer for one that does not exist.

`resources/list` on a corpus-scoped endpoint gives the long form for documents that
share a slug, and the short one for all others.

The lookup is
[`CorpusDocumentService.get_corpus_document_by_slug`](https://github.com/Open-Source-Legal/OpenContracts/blob/main/opencontractserver/corpuses/services/corpus_documents.py).
In the web app's links the query names the creator of the document:
`/d/{creator}/{corpus}/{document}?creator={document_creator}`. They always do, also where
the slug is not shared, because a link is passed on to people who may see other documents
than the one who made it. A link without it does not fail as it does here. It opens the
oldest document with that slug that the reader can read there. With `?v=`, documents
that they can also read outside the corpus come first
(`opencontractserver/documents/services/addresses.py::DocumentAddressService.resolve`).

---

## Available Tools

### Global and Authenticated Endpoints (`/mcp/`, `/mcp/me/`)

Both endpoints advertise the same tools. Authentication determines which
resources the caller can access; `create_thread_message` always requires an
authenticated session. Every tool that takes a `corpus_slug` also takes an
optional `creator_slug`; see [Naming a Corpus](#naming-a-corpus). Every tool that
takes a `document_slug`, here and on the scoped endpoint, also takes an optional
`document_creator_slug`; see [Naming a Document](#naming-a-document).

| Tool | Description |
|------|-------------|
| `list_public_corpuses` | List visible corpuses (public for anonymous callers; also accessible private corpuses for authenticated callers) with their `slug` and `creator_slug`, paginated and searchable |
| `get_corpus_memory` | Get a corpus's shared memory (requires `corpus_slug`; see [Corpus memory](#corpus-memory)) |
| `get_my_corpus_notes` | Get the signed-in user's own private notes on a corpus (requires `corpus_slug`) |
| `list_documents` | List documents in a corpus with their `slug` and `document_creator_slug` (requires `corpus_slug`) |
| `get_document_text` | Get a bounded slice of extracted text (`char_offset`, `max_chars`) |
| `list_annotations` | List annotations on a document (filter by `page`, `label_text`, `text_contains`, `structural`) |
| `list_relationships` | List labeled source-to-target relationships in a corpus, optionally filtered by document, label, or structural status |
| `search_corpus` | Search passages and/or blocks (`granularity`), with a text fallback for passages |
| `list_threads` | List discussion threads in a corpus |
| `get_thread_messages` | Get messages in a thread (flat or hierarchical) |
| `create_thread_message` | Post to a visible, unlocked thread, up to 50,000 characters; requires authentication, `corpus_slug`, `thread_id`, and `content`, with optional `parent_message_id` |

### Corpus-Scoped Endpoint (`/mcp/corpus/{creator_slug}/{corpus_slug}/`)

When using a corpus-scoped endpoint, tools are simplified - no `corpus_slug` or `creator_slug` parameter needed:

| Tool | Description |
|------|-------------|
| `get_corpus_info` | Get detailed info about the scoped corpus (replaces `list_public_corpuses`) |
| `get_corpus_memory` | Get the corpus's shared memory |
| `get_my_corpus_notes` | Get the signed-in user's own private notes on the corpus |
| `list_documents` | List documents (no `corpus_slug` needed) |
| `get_document_text` | Get a bounded text slice (`document_slug` required; optional `char_offset`, `max_chars`) |
| `list_annotations` | List annotations (`document_slug` required; same filters as the global tool) |
| `list_relationships` | List corpus relationships; optional document, label, or structural filters |
| `search_corpus` | Search passages and/or blocks (`query` required; same search options as the global tool) |
| `list_threads` | List threads (no `corpus_slug` needed) |
| `get_thread_messages` | Get messages (only `thread_id` needed) |
| `create_thread_message` | Post to a visible, unlocked thread, up to 50,000 characters; requires authentication, `thread_id`, and `content`, with optional `parent_message_id` |

The authoritative input schemas are
[`server.py::get_tool_definitions` and `get_scoped_tool_definitions`](https://github.com/Open-Source-Legal/OpenContracts/blob/main/opencontractserver/mcp/server.py).

### Text retrieval and search

`get_document_text` returns `text`, `total_chars`, `char_offset`, `next_offset`,
and `truncated`. To continue reading, pass the returned `next_offset` as the
next request's `char_offset`; stop when `next_offset` is `null`. Use a positive
`max_chars` to make progress. Default and maximum slice sizes are defined in
[`constants/mcp.py`](https://github.com/Open-Source-Legal/OpenContracts/blob/main/opencontractserver/constants/mcp.py).
The `document://` resource still returns full extracted text.

`search_corpus` accepts `granularity="passage"`, `"block"`, or `"both"`
(default). Results are tagged with `type`. Passage search falls back to
case-insensitive substring matching on annotation text when vector search is
unavailable, fails, or returns no passages; those hits have a `null`
`similarity_score`. Block search requires embeddings and has no text fallback.
The optional `structural` filter applies to passages. See
[`tools.py::get_document_text` and `search_corpus`](https://github.com/Open-Source-Legal/OpenContracts/blob/main/opencontractserver/mcp/tools.py)
for retrieval behavior and
[`formatters.py`](https://github.com/Open-Source-Legal/OpenContracts/blob/main/opencontractserver/mcp/formatters.py) for result shapes.

### Corpus memory

A corpus with memory switched on has two memories
([what they are](../architecture/llms/README.md#memory-shared-and-personal)):

| Caller | Shared memory | Personal memory |
|--------|---------------|-----------------|
| Anonymous, public corpus | Yes | No |
| Signed in, can read the corpus | Yes | Their own only |
| Cannot read the corpus | No | No, not even notes they wrote while they could |

A client gets them in two ways:

- **On request**, on every endpoint: `get_corpus_memory` returns
  `shared_memory` and `get_my_corpus_notes` returns `personal_memory`, each as
  `{about, content}`. Both are `null` when memory is off, and `personal_memory`
  is `null` for an anonymous caller.
- **With the handshake**, on the corpus-scoped endpoint only: the server's
  `instructions` carry the shared memory. Clients cut long `instructions`
  silently, so the whole text stays within `MCP_INSTRUCTIONS_MAX_CHARS`
  (`constants/mcp.py`) and says so when the memory was shortened. If the memory
  cannot be read, the `instructions` say that too. The other endpoints cover many
  corpuses, so their `instructions` only point to the tools.

Personal notes come only on request and from their own tool. Anywhere else they
would sit next to text that other people wrote, on a server that can also post
messages. It also lets a client ask its user before it reads them. This narrows
the risk that such text talks an agent into repeating the notes, but an agent can
still call both tools.

Both ways tell the agent whose words it is reading: shared memory comes from
other people, and personal notes must not be repeated where others can read.
Shared memory is untrusted text in a client's system prompt, so every line of a
memory in the `instructions` is quoted (`mcp/memory.py::_with_quoted_memory`).

All callers of a corpus share one scoped `Server`. Memory is therefore added to
each response for that request's user (`server.py::_build_memory_injector`) and
never kept on the server. MCP clients cannot write memory.

The scoped endpoint does not ask a caller to sign in. Without a bearer token it
serves a public corpus anonymously, with no personal notes. To sign in
interactively, use `/mcp/me/` and the tools.

## Available Resources

Resources use URI patterns for direct access:

| URI Pattern | Description |
|-------------|-------------|
| `corpus://{creator_slug}/{corpus_slug}` | Corpus metadata and document list |
| `document://{creator_slug}/{corpus_slug}/{document_slug}` | Document with extracted text |
| `annotation://{creator_slug}/{corpus_slug}/{document_slug}/{annotation_id}` | Specific annotation |
| `thread://{creator_slug}/{corpus_slug}/threads/{thread_id}` | Thread with messages |

Each pattern also works without `{creator_slug}/`; see
[Naming a Corpus](#naming-a-corpus). `{document_slug}` can be
`{document_creator_slug}:{document_slug}`; see
[Naming a Document](#naming-a-document).

A corpus-scoped endpoint reads the resources of its own corpus only. A URI
without the creator means that corpus there.

---

## Transport Options

### Streamable HTTP - Global (Recommended)

The primary transport, introduced in MCP spec 2025-03-26. Stateless mode - each request is independent.

```bash
# Test with curl
curl -X POST https://your-instance.com/mcp/ \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "method": "tools/list", "id": 1}'
```

### Streamable HTTP - Corpus-Scoped (Shareable Links)

Scoped endpoints provide access to a single corpus. Perfect for sharing with collaborators:

```bash
# Get corpus info (no corpus_slug needed in arguments)
curl -X POST https://your-instance.com/mcp/corpus/creator-slug/my-corpus-slug/ \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "get_corpus_info", "arguments": {}}, "id": 1}'

# Search within the scoped corpus
curl -X POST https://your-instance.com/mcp/corpus/creator-slug/my-corpus-slug/ \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "search_corpus", "arguments": {"query": "indemnification clause"}}, "id": 2}'
```

### SSE (Deprecated, Backward Compatible)

For older MCP clients that use the deprecated SSE transport (pre-2025-03-26 spec):

```bash
# SSE connection (GET) - establishes SSE stream
curl https://your-instance.com/sse/

# Messages endpoint (POST) - send messages to the server
curl -X POST https://your-instance.com/sse/messages/?session_id=<id> \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "method": "tools/list", "id": 1}'
```

### stdio (CLI)

For local development or direct integration:

```bash
cd /path/to/OpenContracts
python -m opencontractserver.mcp.server
```

---

## Example Usage

### List Public Corpuses

```json
{
  "jsonrpc": "2.0",
  "method": "tools/call",
  "params": {
    "name": "list_public_corpuses",
    "arguments": {"limit": 10}
  },
  "id": 1
}
```

### Corpus Search

```json
{
  "jsonrpc": "2.0",
  "method": "tools/call",
  "params": {
    "name": "search_corpus",
    "arguments": {
      "corpus_slug": "my-corpus",
      "creator_slug": "jane-doe",
      "query": "indemnification clause",
      "limit": 5
    }
  },
  "id": 2
}
```

### Read Resource

```json
{
  "jsonrpc": "2.0",
  "method": "resources/read",
  "params": {
    "uri": "document://jane-doe/my-corpus/contract-2024"
  },
  "id": 3
}
```

---

## Architecture

HTTP requests are routed through ASGI to the global or corpus-scoped MCP
server; SSE remains available for older clients, and stdio supports local
use. Both servers advertise eleven tools and URI patterns for four kinds of
resource.
Handlers use the anonymous or authenticated user context for resource
visibility checks.

### Scoped vs Global Endpoints

| Aspect | Global (`/mcp/`) | Corpus-Scoped (`/mcp/corpus/{creator_slug}/{corpus_slug}/`) |
|--------|------------------|--------------------------------------------------------------|
| **Use Case** | Discover and explore all public corpuses | Share focused access to specific corpus |
| **Tool Parameters** | Requires `corpus_slug` for most tools, with `creator_slug` | Both auto-injected |
| **Server Instance** | Single global server | One server per corpus, cached by creator and corpus slug |
| **Shareable** | Yes, but requires knowing the corpus | Yes, link contains the corpus |

**Key files**:
- `opencontractserver/mcp/server.py` - Server setup, ASGI app, URI parsing, transport handlers
- `opencontractserver/mcp/tools.py` - Tool implementations
- `opencontractserver/mcp/resources.py` - Resource handlers
- `opencontractserver/mcp/formatters.py` - Response formatters
- `config/asgi.py` - HTTP routing (`/mcp/*` and `/sse/*` → MCP app)
- `compose/production/traefik/traefik.yml` - Production routing (Traefik)

### SDK integration

Both servers are `mcp.server.Server` instances from the official
[python-sdk](https://github.com/modelcontextprotocol/python-sdk) **2.x**
(`requirements/base.txt` pins `mcp>=2.2.0,<3`). Request handlers are passed as
`on_*=` constructor kwargs and return typed result models; the 1.x decorator
API no longer exists. The adapters in `server.py` (section `MCP SDK HANDLER
ADAPTERS`: `_build_on_call_tool`, `_build_on_list_tools`,
`_build_on_list_resource_templates`, `_on_read_resource`) are the only code
that touches that SDK surface — `create_mcp_server` and
`create_scoped_mcp_server` compose them over the transport-agnostic
dispatchers (`call_tool_handler`, `read_resource_handler`, the scoped
`call_tool` closure), so a future SDK change is a one-place edit.

Contract preserved from 1.x and pinned by `MCPSdkClientRoundTripTest`
(`opencontractserver/mcp/tests/test_mcp.py`):

- Tool arguments are validated against the advertised `inputSchema`; a
  mismatch returns an `isError` result (`Input validation error: ...`) and
  still consumes the per-tool rate-limit bucket and records telemetry.
- Exceptions escaping a dispatcher (unknown tool, rate limit, ambiguous corpus
  or document slug) become `isError` results, never transport errors. Django
  `PermissionDenied` / `ValidationError` / `DoesNotExist` are structured
  `{"error": ...}` payloads.
- `resources/read` returns `application/json` text contents; a URI the caller
  cannot resolve (unknown pattern, invisible corpus, ambiguous slug) is a
  JSON-RPC `INVALID_PARAMS` error carrying the message.

---

## Authentication

The server accepts an OAuth 2.1 / JWT **Bearer** token on the standard
`Authorization` header and validates it through the same pipeline as the rest of
the app (`config/jwt_utils.py` → Auth0 RS256/JWKS when `USE_AUTH0=True`,
otherwise the local `graphql_jwt` HS256 token).

- **`/mcp/` (and `/mcp/corpus/...`)** — auth is *optional*. No token ⇒ anonymous
  (public resources only). A valid token ⇒ that user's private resources are
  also visible.
- **`/mcp/me/`** — auth is *required*. An unauthenticated request gets `401`
  with a `WWW-Authenticate: Bearer resource_metadata="…"` header (RFC 6750 /
  RFC 9728). Interactive MCP clients follow that pointer to
  `/.well-known/oauth-protected-resource[/mcp/me]`, discover the authorization
  server (Auth0), and run Authorization-Code + PKCE — no preconfigured token
  needed. **Register `/mcp/me/` as the server URL in Claude web/desktop or
  ChatGPT to get the "Connect / Sign in" prompt.**

### Discovery endpoints

| URL | Purpose |
|-----|---------|
| `/.well-known/mcp.json` | Lists the MCP servers (incl. `cite-authenticated` when Auth0 is on) |
| `/.well-known/oauth-protected-resource` | RFC 9728 metadata for the canonical `/mcp` resource |
| `/.well-known/oauth-protected-resource/mcp/me` | RFC 9728 path-based metadata for the authed resource |

### Auth0 configuration notes

For the interactive flow to complete end-to-end, the access token Auth0 issues
must validate here:

- The Auth0 **API Identifier (audience)** must equal `AUTH0_API_AUDIENCE` — the
  server validates `aud` on every token. Map the advertised resource to that API
  so the RFC 8707 `resource`/`audience` the client sends yields a JWT (not an
  opaque token).
- Enable **Dynamic Client Registration** on the tenant — Claude/ChatGPT register
  themselves on the fly (RFC 7591).
- Set `MCP_PUBLIC_BASE_URL` (e.g. `https://contracts.opensource.legal`) so the
  challenge advertises a trusted absolute URL rather than one derived from the
  request `Host` (MCP bypasses `ALLOWED_HOSTS`).
- Browser clients / the MCP Inspector additionally need the calling origin in
  `MCP_CORS_ALLOWED_ORIGINS` (defaults to Claude, ChatGPT, and the Inspector).

## Security Model

- **Read-mostly**: the only write tool (`create_thread_message`) requires an
  authenticated caller with visibility of the corpus and thread. A separate
  WRITE permission is not required; locked threads reject posting. Optional
  parent messages must be visible and belong to the same thread. See
  [`tools.py::create_thread_message`](https://github.com/Open-Source-Legal/OpenContracts/blob/main/opencontractserver/mcp/tools.py).
- **Permission-filtered**: anonymous callers resolve through `AnonymousUser`;
  authenticated callers see only resources they own or are shared on
- **Identifiers**: corpuses and documents use URL-safe slugs; annotations,
  relationships, threads, and messages also expose numeric identifiers.
  Knowing an identifier does not bypass the relevant visibility checks. A corpus
  slug is looked up only among the corpuses the caller can read, and a document
  slug only among the documents they can read there, so an error never reveals
  that a hidden one uses it.
- **Personal notes**: only `get_my_corpus_notes` returns a user's notes on a
  corpus, only to a session with that user's valid token, and only while that
  user can read the corpus. No argument names another user.
- **Bearer auth**: optional on `/mcp/`, required on `/mcp/me/` (see above)

---

## Limitations

- No streaming of document text: `get_document_text` uses bounded slices,
  while the `document://` resource returns full text
- Semantic passage search and block search require embeddings; passage text
  fallback searches annotation text, not the entire extracted document
- Interactive OAuth sign-in requires `USE_AUTH0=True`; without it, `/mcp/me/`
  still accepts a bearer token but cannot advertise an interactive login
