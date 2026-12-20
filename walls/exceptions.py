"""Exceptions raised by Django Walls.

The names match django-guardian's so ``except`` clauses keep working after
the import path is changed. ``GuardianError`` is kept as an alias of
:class:`WallsError`.
"""


class WallsError(Exception):
    """Base class for every Walls-specific error."""


#: django-guardian compatible alias.
GuardianError = WallsError


class NotUserNorGroup(WallsError):
    """The identity passed in is neither a user nor a group."""


class ObjectNotPersisted(WallsError):
    """The object has no primary key yet, so it cannot carry permissions."""


class WrongAppError(WallsError):
    """The app label of a permission does not match the object's app."""


class MixedContentTypeError(WallsError):
    """Permissions and/or models of different content types were mixed."""


class MultipleIdentityAndObjectError(WallsError):
    """A bulk call received several identities *and* several objects."""


class WallViolation(WallsError):
    """Raised by :func:`walls.barriers.require_unwalled` when an ethical wall
    stands between a principal and an object."""
