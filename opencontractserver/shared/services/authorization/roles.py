"""Roles for site administration and creator-only operations."""


def site_admin(user) -> bool:
    """Global settings, workers, categories and badges. Never a data READ bypass."""
    return bool(getattr(user, "is_superuser", False))


def is_creator(user, row) -> bool:
    """Some actions require actual authorship even when UPDATE is delegated."""
    return user is not None and user.pk is not None and row.creator_id == user.pk
