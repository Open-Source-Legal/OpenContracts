"""Views that let Django stand in for the frontend container."""

from __future__ import annotations

import json
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse
from django.views.decorators.http import require_GET
from django.views.static import serve

_NO_FRONTEND_MESSAGE = (
    "OpenContracts (lite) is running, but no frontend build was found. "
    "Run 'yarn build' in frontend/ or set OC_LITE_FRONTEND_DIR. "
    "The API is at /graphql/ and the admin at /admin/."
)


def frontend_dir() -> Path:
    """Where the built frontend lives (``LITE_FRONTEND_DIR``)."""
    return Path(getattr(settings, "LITE_FRONTEND_DIR"))


@require_GET
def env_config(request):
    """The runtime configuration the frontend loads from ``/env-config.js``.

    The frontend container generates this file from its environment at start.
    Here the API is the origin that served the page, so nothing needs setting.
    """
    config = {
        "REACT_APP_API_ROOT_URL": f"{request.scheme}://{request.get_host()}",
        "REACT_APP_USE_AUTH0": settings.USE_AUTH0,
        "REACT_APP_USE_ANALYZERS": settings.USE_ANALYZER,
        "REACT_APP_ALLOW_IMPORTS": getattr(
            settings, "LITE_FRONTEND_ALLOW_IMPORTS", True
        ),
    }
    response = HttpResponse(
        f"window._env_ = {json.dumps(config)};", content_type="application/javascript"
    )
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def frontend(request, path: str = ""):
    """Serve a file of the frontend build, or its ``index.html`` for any other
    path so client-side routes survive a reload or a deep link."""
    root = frontend_dir()
    index = root / "index.html"
    if not index.exists():
        return HttpResponse(_NO_FRONTEND_MESSAGE, content_type="text/plain")
    if path:
        try:
            return serve(request, path, document_root=str(root))
        except Http404:
            pass  # not a file: a client-side route
    response = FileResponse(index.open("rb"), content_type="text/html")
    response["Cache-Control"] = "no-cache"
    return response
