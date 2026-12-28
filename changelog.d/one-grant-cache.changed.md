- The grants on single objects are remembered in one place, for the request being answered
  (`shared/grant_cache.py`). There were three: on each loaded row, on the request
  (`utils/permission_optimizer.py`), and as prefetched rows (`shared/prefetch_attrs.py`).
  The last two modules are gone, and so are the attributes on model instances. Outside a
  request, as in a Celery task, each check now looks the grants up again.
- Lists of documents no longer load the viewer's grants if nothing shows them, which saves
  two queries. `canViewHistory`, `canRetry`, `objectSharedWith` and `myPermissions` share
  one lookup for the whole page (`config/graphql/core/permissions.py::viewer_rights`).
