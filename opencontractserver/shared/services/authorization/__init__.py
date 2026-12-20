"""Shared authorization rules. Domain services choose the operation and own side effects."""

from opencontractserver.types.enums import PermissionTypes


def lookup(manager, pk, user, permission=None, *, request=None):
    """Keep missing and inaccessible keys indistinguishable. Writes need their own action."""
    if pk is None:
        return None
    if permission is None or permission == PermissionTypes.READ:
        if not hasattr(manager, "visible_to_user"):
            raise TypeError(
                f"{manager.model.__name__} manager does not implement visible_to_user()."
            )
        try:
            return manager.visible_to_user(user).filter(pk=pk).first()
        except (ValueError, TypeError, OverflowError):
            return None
    try:
        instance = manager.get(pk=pk)
    except (manager.model.DoesNotExist, ValueError, TypeError, OverflowError):
        return None
    return (
        instance
        if manager.user_can(user, instance, permission, request=request)
        else None
    )
