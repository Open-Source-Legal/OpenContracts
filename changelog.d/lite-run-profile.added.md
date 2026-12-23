- **Lite run profile: the whole application as one process, with no PostgreSQL,
  Redis, Celery worker or sidecar container.** `python manage.py run_lite`
  under `config/settings/lite.py` (or `docker compose -f lite.yml up`) bootstraps
  a SQLite database, starts the task worker on a thread pool inside the server
  and serves the API, WebSockets and the built frontend. See
  `docs/configuration/lite_profile.md`.
  - **SQLite database backend** `opencontractserver/lite/db/` (vectors as float32
    BLOBs, `oc_cosine_distance` / `oc_vector_norm` SQL functions, a schema editor
    that omits GIN / HNSW indexes and the exclusion constraint) and
    `opencontractserver/lite/bootstrap.py` + `seeds.py`, which build the schema
    from the models and re-run the seeding data migrations so a fresh database
    has the same rows as a migrated PostgreSQL one.
  - **Redis replacements**: `opencontractserver/lite/worker.py` (in-process
    Celery worker on the in-memory broker, beat embedded) and
    `opencontractserver/lite/channel_layer.py` (an in-memory channel layer that
    delivers `group_send` calls made from the worker thread).
  - **In-process pipeline components**, selectable in any deployment that
    installs `requirements/lite.txt`:
    `pipeline/parsers/warp_ingest_local_parser.py::WarpIngestLocalParser`
    (Warp-Ingest as a library) and
    `pipeline/embedders/local_onnx_embedder.py::LocalOnnxEmbedder` (384-dimension
    ONNX model via `fastembed`).
  - **Restart recovery** `opencontractserver/lite/recovery.py`: queued tasks are
    in memory, so `run_lite` restarts interrupted documents, waiting
    research runs and missing embeddings from what the database says, and marks other interrupted jobs
    failed. `lite/instance.py` keeps a second server off the same data.
  - **Signed media URLs** `opencontractserver/lite/media.py`: uploaded files are
    served only through expiring signed URLs, like the presigned ones of S3 / GCS.
  - **Reference Electron shell** `desktop/` (`main.js`, `backend.js`): starts the
    lite backend on a free port, shows it in a window, stops it on quit. Not
    packaged.
  - **Single-container image** `compose/lite/Dockerfile` and `lite.yml`; the
    `Lite Profile` CI workflow runs the profile's tests and the search suites on
    SQLite.
