# syntax=docker/dockerfile:1
#
# OpenContracts "lite": the whole application in ONE container and ONE process.
# SQLite instead of PostgreSQL, in-process task worker / cache / channel layer
# instead of Redis, in-process PDF parser and embedder instead of sidecars, and
# the frontend served by Django. See docs/configuration/lite_profile.md.
#
#   docker build -f compose/lite/Dockerfile -t opencontracts-lite .
#   docker run -p 8000:8000 -v oc-lite-data:/data opencontracts-lite
#
# The build context is the repository root; compose/lite/Dockerfile.dockerignore
# replaces the root .dockerignore (which excludes frontend/) for this file.

# ---------------------------------------------------------------------------- #
# Frontend build                                                               #
# ---------------------------------------------------------------------------- #
FROM node:26-alpine AS frontend-build

WORKDIR /frontend
COPY frontend/package.json frontend/yarn.lock ./
RUN npm install --global yarn@1.22.22 && yarn install --frozen-lockfile
COPY frontend/ ./
# The build peaks above 2 GB of heap, V8's default limit on a small Docker VM.
ARG NODE_MAX_OLD_SPACE_SIZE=4096
RUN NODE_OPTIONS=--max-old-space-size=${NODE_MAX_OLD_SPACE_SIZE} yarn build

# ---------------------------------------------------------------------------- #
# Python dependencies                                                          #
# ---------------------------------------------------------------------------- #
FROM python:3.12.16-slim-trixie AS python-build

ENV PIP_NO_CACHE_DIR=1 PIP_RETRIES=10 PIP_TIMEOUT=60
RUN apt-get update && apt-get install --no-install-recommends -y build-essential git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements /requirements
RUN python -m venv /venv \
    && /venv/bin/pip install --upgrade pip \
    && /venv/bin/pip install -r /requirements/lite.txt

# ---------------------------------------------------------------------------- #
# Runtime                                                                      #
# ---------------------------------------------------------------------------- #
# trixie, not bookworm: ethical walls need SQLite 3.46 (lite/checks.py).
FROM python:3.12.16-slim-trixie AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/venv/bin:${PATH} \
    DJANGO_SETTINGS_MODULE=config.settings.lite \
    DJANGO_READ_DOT_ENV_FILE=False \
    OC_LITE_DATA_DIR=/data \
    OC_LITE_FRONTEND_DIR=/app/frontend/dist \
    NLTK_DATA=/opt/opencontracts/nltk_data \
    LOCAL_EMBEDDER_CACHE_DIR=/opt/opencontracts/models

# poppler: PDF thumbnails / redaction (pdf2image). The rest are shared
# libraries opencv-python-headless and onnxruntime load at import.
RUN apt-get update && apt-get install --no-install-recommends -y \
      poppler-utils \
      libgl1 \
      libglib2.0-0 \
      libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=python-build /venv /venv

WORKDIR /app
COPY . /app
COPY --from=frontend-build /frontend/dist /app/frontend/dist

# Bake in what the in-process parser and embedder would otherwise download on
# first use, so the container also works offline. Skip the model with
# --build-arg PRELOAD_EMBEDDING_MODEL=false to fetch it on first use instead.
ARG PRELOAD_EMBEDDING_MODEL=true
RUN python -m nltk.downloader -d ${NLTK_DATA} stopwords punkt \
    && python -c "import cv2, warp_ingest.ingestor.pdf_ingestor" \
    && if [ "${PRELOAD_EMBEDDING_MODEL}" = "true" ]; then \
         python -c "from fastembed import TextEmbedding; \
from opencontractserver.constants.embeddings import LOCAL_ONNX_EMBEDDER_MODEL as model; \
list(TextEmbedding(model, cache_dir='${LOCAL_EMBEDDER_CACHE_DIR}').embed(['warm up']))"; \
       fi

RUN useradd --system --create-home --uid 1000 opencontracts \
    && mkdir -p /data \
    && chown -R opencontracts:opencontracts /data /opt/opencontracts
USER opencontracts

VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health/', timeout=3)"

CMD ["python", "manage.py", "run_lite", "--host", "0.0.0.0", "--port", "8000"]
