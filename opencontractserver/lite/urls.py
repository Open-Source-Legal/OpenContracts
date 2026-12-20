"""URL configuration for the lite profile: the normal API plus the frontend."""

from django.urls import path, re_path

from config.urls import urlpatterns as api_urlpatterns
from opencontractserver.lite import views

# ``home_redirect`` sends "/" to the frontend container's port, which does not
# exist here; Django serves the frontend itself.
_api_urlpatterns = [
    pattern
    for pattern in api_urlpatterns
    if getattr(pattern, "name", None) != "home_redirect"
]

urlpatterns = [
    path("env-config.js", views.env_config, name="lite_env_config"),
    *_api_urlpatterns,
    # Everything the API did not claim belongs to the single-page frontend.
    re_path(r"^(?P<path>.*)$", views.frontend, name="lite_frontend"),
]
