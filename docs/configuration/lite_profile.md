# Lite run profile (one process, no other services)

The lite profile runs all of OpenContracts as **one Python process**: no
PostgreSQL, Redis, Celery worker, parser, embedder or frontend container. It is
meant for a single user or a small team on one machine: a laptop, one
container, or a desktop shell. The standard multi-container stack
([Choose Docker Stack](choose-and-configure-docker-stack.md)) remains the
deployment for anything shared or large.

It is a settings module, `config/settings/lite.py`, plus the
`opencontractserver/lite/` package. No application code branches on "lite";
the few places that were PostgreSQL-only now go through a vendor-neutral
layer that emits the same SQL as before on PostgreSQL.

## Run it

**From source**

```bash
pip install -r requirements/lite.txt
python -m nltk.downloader stopwords punkt        # data the PDF parser needs
(cd frontend && yarn install && yarn build)      # optional: the web UI

export DJANGO_SETTINGS_MODULE=config.settings.lite
export DJANGO_SUPERUSER_USERNAME=admin DJANGO_SUPERUSER_EMAIL=you@example.com \
       DJANGO_SUPERUSER_PASSWORD=change-me       # used until there is an administrator
python manage.py run_lite                        # http://127.0.0.1:8000
```

**As one container**

```bash
DJANGO_SUPERUSER_USERNAME=admin DJANGO_SUPERUSER_EMAIL=you@example.com \
DJANGO_SUPERUSER_PASSWORD=change-me docker compose -f lite.yml up --build
```

`run_lite` creates the database on first start (about 7 seconds), starts the
task worker on a thread pool and serves HTTP and WebSockets with Daphne.
Without `DJANGO_SUPERUSER_*` it says that nobody can sign in yet; set them and
start again to create the administrator and the defaults that need one.

The container is published on `127.0.0.1` only, because the server speaks plain
HTTP. To let others in, put a TLS proxy that sets `X-Forwarded-Proto` in front
of it, and set `OC_LITE_BIND`, `DJANGO_ALLOWED_HOSTS` and
`LITE_BEHIND_TLS_PROXY=true`.

`/admin/settings` belongs to the frontend, so the Django admin is at
`/django-admin/` (`DJANGO_ADMIN_URL`).

## What replaces what

| Standard stack | Lite profile | Where |
|---|---|---|
| PostgreSQL + pgvector | SQLite file (WAL), vectors as float32 BLOBs, cosine distance as a registered SQL function | `opencontractserver/lite/db/` |
| Redis as Celery broker + worker and beat containers | Celery's in-memory broker, consumed by a worker on a thread pool in the same process; beat runs on a thread too | `opencontractserver/lite/worker.py` |
| Redis as channel layer | In-memory layer that can be sent to from the worker thread | `opencontractserver/lite/channel_layer.py` |
| Redis as cache | Django's local-memory cache | `config/settings/lite.py` |
| Docling / Warp-Ingest parser container | Warp-Ingest imported as a library | `pipeline/parsers/warp_ingest_local_parser.py` |
| Sentence-transformer embedder container | 384-dimension ONNX model run by `fastembed` | `pipeline/embedders/local_onnx_embedder.py` |
| Poppler's command-line tools (thumbnails, redaction, page images) | PDFium, from the `pypdfium2` wheel, in a child process | `opencontractserver/lite/pdf_rendering.py` |
| nginx frontend container + Traefik | Django serves the `yarn build` output and `/env-config.js` | `opencontractserver/lite/views.py`, `urls.py` |
| Object storage with presigned URLs | `MEDIA_ROOT` inside the data directory, served through signed URLs that expire | `opencontractserver/lite/media.py` |

Everything the profile persists is in one directory, `OC_LITE_DATA_DIR`: the
SQLite database, uploaded files, the generated secret key, installed authority
packs and the embedding model cache. Back it up or move it as a unit. The
installation itself can be read-only.

Measured on a 4-core machine: a 23-page contract is parsed (211 structural
annotations), embedded and searchable about 8 seconds after upload.

## How it works

### Database

- **Backend.** `opencontractserver/lite/db/` subclasses Django's SQLite backend.
  Its schema editor (`schema.py`) rewrites the column types SQLite has no
  spelling for and leaves out GIN / HNSW / trigram indexes and the exclusion
  constraint. Unique constraints with `nulls_distinct=False`, which Django drops
  silently on SQLite, become expression indexes. `functions.py` registers
  `oc_cosine_distance` and `oc_vector_norm` (numpy) on every connection,
  `JSON_CONTAINS` for a `JSONField`'s `contains`, and a `LIKE` that ignores case
  in every script (SQLite's own does for ASCII only).
- **Portability layer.** `opencontractserver/shared/db_portability.py` holds
  `VectorField`, `ArrayField`, `ArraySubquery`, `CosineDistance`, `VectorNorm`,
  `full_text_q` and `rank_any_term_matches`. On PostgreSQL each compiles to exactly what the
  pgvector / `django.contrib.postgres` original does; the fields deconstruct as
  their parents, so the migration history is unchanged. New queries that need a
  PostgreSQL feature belong here:
  `tests/test_db_portability.py::PostgresImportsStayBehindThePortabilityLayerTests`
  fails on a direct import elsewhere.
- **Schema.** A fresh database is built from the current models
  (`lite/bootstrap.py`), every migration is recorded as applied, and the rows
  that data migrations create are written by re-running those migrations' own
  `RunPython` steps (`lite/seeds.py::SEED_MIGRATIONS`). A bootstrapped database
  has the same seed rows as a migrated PostgreSQL one. Rows made that way have no
  slug, which their pages are found by; `lite/seeds.py::assign_missing_slugs`
  gives them one, also on every later start. An existing database is
  upgraded by a normal `migrate`, so new migrations have to run on SQLite too:
  use `PostgresRunSQL` for SQL that only PostgreSQL needs.
  `tests/lite/test_upgrade.py` upgrades a database from the profile's first
  release and compares it with a new one.
- **Concurrency.** WAL mode, `BEGIN IMMEDIATE` and a 60-second busy timeout
  (`constants/lite.py`). SQLite has one writer: web requests and worker threads
  queue for it rather than fail.
- **`one_corpus_per_document`** is enforced by triggers that the bootstrap
  re-installs on every start.

### Background tasks

`LITE_TASK_MODE=worker` (default) starts a Celery worker inside the server
process, and the beat scheduler on a thread next to it (not Celery's own
embedded beat, which forks a child that cannot reach an in-memory broker).
Chains, chords, countdowns, retries and periodic tasks behave as on a real
broker, so no task code changes. `LITE_TASK_MODE=eager` runs tasks in
the calling thread instead, for hosts that cannot start threads.

**Stopping and restarting.** Queued tasks live in memory, so before the worker
starts `lite/recovery.py` reads from the database what a stopped or killed
server left undone. Documents are processed again (one that was being parsed
both times the server died is marked failed instead) and missing embeddings are
computed. Research runs that had not begun are queued again; the periodic
`reap_stalled_research` resumes the others. Extracts, analyses, corpus actions
and exports are marked failed, to be started again by hand, because they may
call a paid model. ZIP and corpus imports are not resumed, and their
uploaded archives are deleted: upload the file again.

A lock file keeps a second server off the same data directory
(`lite/instance.py`). `run_lite --stop-with-stdin` stops the server when its
standard input closes; a parent process can use that on every platform, and the
server never outlives a parent that crashed.

### Parsing and embedding

PDFs use `WarpIngestLocalParser`, pinned to the same `warp-ingest` release as
the sidecar image, so both produce identical output. Text and Markdown already
parse in-process; text is split with spaCy's `en_core_web_sm`, which
`requirements/lite.txt` installs, instead of the 400 MB `en_core_web_lg`. DOCX still needs the Docxodus service
(`DOCXODUS_PARSER_SERVICE_URL`); OCR needs the `warp-ingest[ocr]` extra.

Embeddings default to `LocalOnnxEmbedder` (all-MiniLM-L6-v2, 87 MB, downloaded
once into the data directory or baked into the image). Set `LITE_EMBEDDER` to
any other embedder class path, for example the OpenAI one.

LLM features (agents, extracts, corpus branding) call the configured provider
exactly as in the standard stack and need its API key.

### The page's security policy

Django serves the page here, so its Content-Security-Policy decides what the
frontend may do; behind the frontend container it does not apply to the page.
`config/settings/lite.py` adds what the frontend needs to `base.py`'s policy:
`blob:` for PDFs from the browser's own copy, WebAssembly for the Word viewer,
and two outside hosts, Google Fonts and OpenStreetMap. Something new in the
frontend that loads from another host or runs code in a new way needs an entry
there.

**A map tells OpenStreetMap where its places are.** Tiles are fetched only while
a map is open, and no text of a document is sent. But a corpus's map opens zoomed
to the places found in its documents, so the tiles it asks for, together with the
computer's IP address, reveal that area. If that is confidential, set
`LITE_MAP_TILES=false`: the frontend then asks for no tiles, the policy blocks
them, and the places are shown on an empty background.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `OC_LITE_DATA_DIR` | `<repo>/lite_data` (`/data` in the image) | Database, media, secret key, model cache |
| `OC_LITE_DATABASE` | `<data dir>/opencontracts.sqlite3` | SQLite file |
| `OC_LITE_FRONTEND_DIR` | `<repo>/frontend/dist` | Built frontend to serve |
| `LITE_TASK_MODE` | `worker` | `worker` or `eager` |
| `LITE_WORKER_CONCURRENCY` | `2` | Worker threads |
| `LITE_EMBEDDER` | `LocalOnnxEmbedder` | Embedder class path |
| `LOCAL_EMBEDDER_CACHE_DIR` | `<data dir>/models` | Embedding model files |
| `LOCAL_EMBEDDER_BUNDLED_DIR` | unset | Read-only folder with the default embedding model, used without a download (the desktop app sets it) |
| `WARP_FE_WORKERS` | `1` | Warp-Ingest page-rendering processes |
| `DJANGO_SECRET_KEY` | generated into the data directory | Signing and secret encryption |
| `DJANGO_SUPERUSER_USERNAME` / `_PASSWORD` (`_EMAIL` optional) | unset | Administrator to create while there is none |
| `DJANGO_ALLOWED_HOSTS` | loopback | Other host names the server is opened at; loopback always works |
| `DJANGO_ADMIN_URL` | `django-admin/` | Path of the Django admin |
| `LITE_BEHIND_TLS_PROXY` | `false` | Trust `X-Forwarded-Proto` and require HTTPS for cookies |
| `LITE_MAP_TILES` | `true` | Draw maps on OpenStreetMap's tiles, which tells it the area a map shows |
| `TELEMETRY_ENABLED` | `false` | Send usage statistics to PostHog; the first-start dialog then lists them. Daily counts are included only if it is on at the first start |
| `OC_LITE_BIND` / `OC_LITE_PORT` | `127.0.0.1` / `8000` | Where `lite.yml` publishes the container |

All other settings (`OPENAI_API_KEY`, `USE_AUTH0`, ...) work as in the standard
stack.

## Hosts

| Host | Status | What it takes |
|---|---|---|
| **One container** | Works | `compose/lite/Dockerfile`, `lite.yml`. Healthy about 10 seconds after `docker run`; runs offline once built. |
| **Desktop app (Electron)** | Installers for macOS, Windows and Linux with each release | [`desktop/`](https://github.com/Open-Source-Legal/OpenContracts/tree/main/desktop) brings its own Python, models and frontend, runs `manage.py run_lite` on a free port with its data in the user's folder, and opens signed in. Not signed yet. |
| **Browser only (WebAssembly)** | Not possible yet | See below. |

### What a browser-only build still needs

Running the backend under Pyodide is the one target the profile does not reach.
It removes several obstacles (SQLite instead of PostgreSQL, pure-Python vector
functions rather than a loadable extension, `LITE_TASK_MODE=eager` for a
runtime without threads, a pure-Python parser that runs serially), and leaves
these:

1. **Native packages with no WebAssembly build**: spaCy and its stack,
   `onnxruntime` (the embedder), `pypdfium2` (thumbnails), and `psycopg2`
   (imported by `django.contrib.postgres`, never used).
2. **No sockets.** HTTP can be routed to Django's WSGI handler from a service
   worker, but the agent chat and notification WebSockets need another
   transport.
3. **Persistence.** The SQLite file and media have to live in OPFS / IndexedDB.
4. **Provider calls** have to go through `fetch`, subject to each provider's
   browser CORS policy.

## Limits

- **Search.** No stemming: full-text search matches each non-stop-word term as
  a substring (`full_text_q`). Vector search is an exact scan, about 0.1 s per
  20,000 vectors; there is no HNSW index. `sqlite-vec` reads the same BLOB
  layout and is the upgrade path if that becomes too slow.
- **One writer.** A long write transaction delays other writes; the profile is
  not meant for many concurrent users.
- **Database upgrades** cannot be undone. Copy the data directory first.
- **Ethical walls** need SQLite 3.46 or later; older versions cannot parse the
  queries. With `WALLS_ENFORCE_WALLS` on, the server refuses to start on one
  (`lite/checks.py`). The image has 3.46.
- **Row locks.** `select_for_update` is a no-op on SQLite. `BEGIN IMMEDIATE`
  serializes writers instead, which is stricter. The plpgsql triggers that
  guard ingestion-run immutability do not exist.
- **One process.** The cache, rate-limit counters and channel layer are
  process-local, which is why only one server may use a data directory.
- **Task time limits** are not enforced: a thread cannot be killed.
- **Install size.** `requirements/lite.txt` builds on `base.txt`, so the Python
  environment is about 900 MB and the image 2.75 GB; trimming it is future work.

## Decisions

- **SQLite, not an embedded PostgreSQL.** Bundling PostgreSQL + pgvector needs
  per-platform binaries and a second process to supervise, and rules out a
  browser build. The PostgreSQL-specific surface was small enough to abstract:
  8 vector columns, 5 full-text query sites, 1 array field.
- **Schema from models, not a migration replay.** A replay takes minutes on
  SQLite and fails on historical data migrations that query through
  PostgreSQL-only fields.
- **An in-process worker, not eager tasks, by default.** Eager mode runs
  parsing and LLM calls inside the upload request.
- **numpy distance function, not `sqlite-vec`, for now.** It needs no loadable
  extension, which some Python builds disable.

## Tests

- `opencontractserver/tests/test_db_portability.py` and `test_lite_*.py` run in
  the main (PostgreSQL) suite.
- `opencontractserver/tests/lite/` needs SQLite: bootstrap, upgrade, real
  queries, and two modules that drive a real `run_lite` process:
  `test_server_smoke.py` uploads, searches and receives a WebSocket push;
  `test_restart.py` kills the server in the middle of its work.
- The `Lite Profile` workflow runs those plus the main suite's search and
  citation tests on SQLite: `pytest --ds=config.settings.lite ...`. Tests that cannot pass
  there are listed in `tests/lite/postgres_only.py`.
- Manual check: [`docs/test_scripts/lite_profile_smoke.md`](../test_scripts/lite_profile_smoke.md).
