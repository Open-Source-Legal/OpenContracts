"""Views that let Django stand in for the frontend container."""

from __future__ import annotations

import json
from pathlib import Path

from django.conf import settings
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
)
from django.urls import is_valid_path, reverse
from django.utils.http import escape_leading_slashes
from django.views.decorators.http import require_safe
from django.views.static import serve

from opencontractserver.lite.media import is_valid_signature

_NO_FRONTEND_MESSAGE = (
    "OpenContracts (lite) is running, but no frontend build was found. "
    "Run 'yarn build' in frontend/ or set OC_LITE_FRONTEND_DIR. "
    "The API is at /graphql/ and the admin at /{admin_url}."
)

# The URL configuration without this package's catch-all route.
_API_URLCONF = "config.urls"

# Paths that never belong to a client-side route: a wrong one is an error, not
# the frontend's shell. ``assets/`` is the build's hashed bundles.
_NOT_CLIENT_ROUTES = ("api/", "graphql/", "static/", "ws/", "media/", "assets/")


def frontend_dir() -> Path:
    """Where the built frontend lives (``LITE_FRONTEND_DIR``)."""
    return Path(getattr(settings, "LITE_FRONTEND_DIR"))


@require_safe
def env_config(request):
    """The runtime configuration the frontend loads from ``/env-config.js``.

    The frontend container generates this file from its environment at start.
    Here the API is the origin that served the page. The browser fills that in
    itself: behind a proxy it knows the public address and this server may not.
    """
    config = {
        "REACT_APP_USE_AUTH0": settings.USE_AUTH0,
        "REACT_APP_USE_ANALYZERS": settings.USE_ANALYZER,
        "REACT_APP_ALLOW_IMPORTS": getattr(
            settings, "LITE_FRONTEND_ALLOW_IMPORTS", True
        ),
        # For the first-start dialog: not the hosted demo, and what it sends.
        "REACT_APP_LOCAL_INSTALL": True,
        "REACT_APP_USAGE_STATISTICS": settings.TELEMETRY_ENABLED,
        "REACT_APP_MAP_TILES": getattr(settings, "LITE_MAP_TILES", True),
    }
    response = HttpResponse(
        f"window._env_ = {json.dumps(config)};\n"
        "window._env_.REACT_APP_API_ROOT_URL = window.location.origin;\n",
        content_type="application/javascript",
    )
    response["Cache-Control"] = "no-store"
    return response


@require_safe
def media(request, path: str):
    """Serve an uploaded file to whoever holds a valid signed URL for it."""
    if not is_valid_signature(
        path, request.GET.get("expires", ""), request.GET.get("signature", "")
    ):
        return HttpResponseForbidden("This link is not valid or has expired.")
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    # Uploads share the application's origin, so a browser must not open one as
    # a page (an .html or .svg upload could then act as its reader).
    response["Content-Disposition"] = "attachment"
    response["Cache-Control"] = "private"
    return response


def _misdirected_api_path(request, path: str) -> HttpResponse | None:
    """The answer to a path that was meant for the API, or ``None``.

    The catch-all route matches everything, which keeps ``CommonMiddleware``
    from adding a missing trailing slash and Django from answering 404.
    """
    if path in ("admin", "admin/"):
        return HttpResponseRedirect(reverse("admin:index"))
    if not path.endswith("/") and is_valid_path(f"/{path}/", _API_URLCONF):
        # Escaped as in CommonMiddleware: a browser takes "//host/" for a site.
        return HttpResponseRedirect(
            escape_leading_slashes(request.get_full_path(force_append_slash=True))
        )
    if path.startswith(_NOT_CLIENT_ROUTES):
        raise Http404(path)
    return None


@require_safe
def frontend(request, path: str = ""):
    """Serve a file of the frontend build, or its ``index.html`` for any other
    path so client-side routes survive a reload or a deep link."""
    root = frontend_dir()
    index = root / "index.html"
    if path and index.exists():
        try:
            response = serve(request, path, document_root=str(root))
        except Http404:
            pass  # not a file: a client-side route
        else:
            # Not every file has a hashed name; have the browser revalidate, so
            # an upgraded server is not used with a stale stylesheet.
            response["Cache-Control"] = "no-cache"
            return response
    if (redirect := _misdirected_api_path(request, path)) is not None:
        return redirect
    if not index.exists():
        return HttpResponse(
            _NO_FRONTEND_MESSAGE.format(admin_url=settings.ADMIN_URL),
            content_type="text/plain",
        )
    response = FileResponse(index.open("rb"), content_type="text/html")
    response["Cache-Control"] = "no-cache"
    return response
