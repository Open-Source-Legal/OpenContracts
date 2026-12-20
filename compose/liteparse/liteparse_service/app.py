"""FastAPI app: ``POST /parse`` (PDF → LiteParse projection) and ``GET /health``.

Run with ``uvicorn --factory liteparse_service.app:build_app``. ``build_app``
refuses to start unless the pinned OCRia-nano model is installed, and always
selects the ``ocria-nano`` OCR backend explicitly (LiteParse would otherwise
fall back to Tesseract when the model is absent).
"""

from __future__ import annotations

import hmac
import logging
import os
import time
from contextlib import asynccontextmanager
from importlib.metadata import version as package_version
from threading import BoundedSemaphore
from typing import Any

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from liteparse import ParseError, ParseTimeoutError

from .projection import SCHEMA_VERSION, is_truncated, project_result
from .runtime import (
    MODEL_NAME,
    ServiceConfig,
    load_config,
    parser_options,
    require_model,
)

logger = logging.getLogger("liteparse_service")

PDF_MAGIC = b"%PDF-"

# LiteParse's worker pool re-raises a crashed/OOM-killed worker, a failed worker
# start and a closed pool as a plain ParseError (``liteparse/_pool.py``, 2.21.3).
# Those say nothing about the document, so they map to a retryable 503 instead of
# a permanent 422. A test pins these prefixes to the installed liteparse source.
WORKER_FAILURE_PREFIXES = (
    "liteparse worker process died while parsing",
    "liteparse worker failed to initialize",
    "parser pool is closed",
)
_BYTES_PER_MB = 1024 * 1024


def _authorized(supplied: str | None, expected: str) -> bool:
    return supplied is not None and hmac.compare_digest(
        supplied.encode(), expected.encode()
    )


def create_app(
    *, config: ServiceConfig, parser: Any, liteparse_version: str
) -> FastAPI:
    """Wire routes to an already-built parser (tests pass a fake)."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        close = getattr(parser, "close", None)
        if close is not None:
            close()

    app = FastAPI(title="OpenContracts LiteParse service", lifespan=lifespan)
    upload_limit = config.max_upload_mb * _BYTES_PER_MB
    available = BoundedSemaphore(config.pool_size)

    @app.middleware("http")
    async def admit_upload(request: Request, call_next):
        # FastAPI spools multipart bodies before calling a File endpoint.
        # Authenticate and reserve capacity before reading any file data.
        if request.method != "POST":
            return await call_next(request)
        if not _authorized(request.headers.get("x-api-key"), config.api_key):
            return JSONResponse(
                {"detail": "Invalid or missing API key"}, status_code=401
            )
        # The client sends one length-delimited file. Allow bounded space
        # for multipart framing and enforce the exact PDF size below.
        length = request.headers.get("content-length", "")
        if "transfer-encoding" in request.headers or not length.isdecimal():
            return JSONResponse({"detail": "Content-Length required"}, status_code=411)
        if len(length) > 20 or int(length) > upload_limit + 65536:
            return JSONResponse({"detail": "Upload too large"}, status_code=413)
        if not available.acquire(blocking=False):
            return JSONResponse({"detail": "All workers busy"}, status_code=429)
        try:
            return await call_next(request)
        finally:
            available.release()

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "liteparse_version": liteparse_version,
            "model_version": config.model_version,
            "schema_version": SCHEMA_VERSION,
        }

    # Sync handler: FastAPI runs it in its threadpool, and LiteParse's worker
    # pool hands each concurrent call its own worker process.
    @app.post("/parse")
    def parse(file: UploadFile = File(...)) -> dict:
        data = file.file.read(upload_limit + 1)
        if len(data) > upload_limit:
            raise HTTPException(
                status_code=413,
                detail=f"Upload exceeds the {config.max_upload_mb} MB limit",
            )
        if not data.startswith(PDF_MAGIC):
            raise HTTPException(
                status_code=415, detail="Only PDF uploads are supported"
            )

        started = time.monotonic()
        try:
            result = parser.parse(data)
        except ParseTimeoutError as e:
            raise HTTPException(
                status_code=504, detail=f"Parse exceeded {e.timeout}s"
            ) from e
        except ParseError as e:
            if str(e).startswith(WORKER_FAILURE_PREFIXES):
                raise HTTPException(
                    status_code=503, detail="LiteParse worker unavailable"
                ) from e
            raise HTTPException(
                status_code=422, detail="LiteParse rejected the document"
            ) from e

        if is_truncated(result):
            raise HTTPException(
                status_code=413,
                detail=(
                    f"Document has {result.total_pages} pages; this service parses "
                    f"at most {config.max_pages} (LITEPARSE_MAX_PAGES)"
                ),
            )

        logger.info(
            "Parsed %d pages in %.2fs", len(result.pages), time.monotonic() - started
        )
        return project_result(
            result,
            liteparse_version=liteparse_version,
            model_version=config.model_version,
        )

    return app


def build_app() -> FastAPI:
    """Build the production app: real config, model check, warmed worker pool."""
    from liteparse import LiteParse, models

    logging.basicConfig(level=logging.INFO)
    config = load_config(os.environ)
    model = require_model(models.list(), name=MODEL_NAME, version=config.model_version)
    logger.info("Using %s %s from %s", model.name, model.version, model.path)

    parser = LiteParse(**parser_options(config))
    parser.warm_up()
    return create_app(
        config=config, parser=parser, liteparse_version=package_version("liteparse")
    )
