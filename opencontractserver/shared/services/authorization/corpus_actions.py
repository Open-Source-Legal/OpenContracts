"""Authorizations for configuring actions and processing their events."""

from opencontractserver.types.enums import PermissionTypes as P

from .roles import site_admin


def can_manage(user, corpus, *, request=None):
    return bool(
        user
        and user.is_active
        and corpus
        and corpus.user_can(user, P.READ, request=request)
        and corpus.user_can(user, P.UPDATE, request=request)
    )


def can_use_resource(user, resource, corpus_id, *, global_action=False):
    """A corpus-bound schema or agent cannot be installed on another corpus."""
    bound_id = getattr(resource, "corpus_id", None)
    if bound_id is not None and (global_action or bound_id != corpus_id):
        return False
    return getattr(resource, "is_active", True) and resource.user_can(user, P.READ)


def configuration_allowed(action):
    """Automation is delegated by the installer, even when another user triggers it."""
    owner = action.creator
    if action.run_on_all_corpuses and not site_admin(owner):
        return False
    if not can_manage(owner, action.corpus):
        return False
    return all(
        can_use_resource(
            owner, resource, action.corpus_id, global_action=action.run_on_all_corpuses
        )
        for resource in (action.fieldset, action.analyzer, action.agent_config)
        if resource is not None
    )


def can_start(user, action, *, request=None):
    """Manual invocations need the action's own READ in addition to corpus access."""
    return (
        can_manage(user, action.corpus, request=request)
        and action.user_can(user, P.READ, request=request)
        and configuration_allowed(action)
    )
