"""User service — permission-aware user queries with profile privacy filtering.

``UserService`` centralises user-visibility logic: corpus-membership-based
privacy filtering for profiles, plus mention-autocomplete convenience helpers.

Visibility model:
- Own profile: always visible
- Public profiles (is_profile_public=True): visible to all
- Private profiles: visible to users who share corpus membership with > READ
  permission
- Inactive users: never visible (except to superusers)

Permission model for corpus membership visibility:
- Users with any of these permission codenames on the same corpus can see each
  other:
  - create_corpus (CREATE permission)
  - update_corpus (UPDATE permission)
  - remove_corpus (DELETE permission)
- READ-only permission does NOT enable seeing private profiles

Migrated from ``users/query_optimizer.py`` as Phase 4 of the service-layer
centralization roadmap — see
docs/refactor_plans/2026-05-19-service-layer-centralization-design.md.
"""

from typing import TYPE_CHECKING, Any, ClassVar, Optional, Union

from django.contrib.auth.models import AnonymousUser
from django.db.models import Q, QuerySet

from opencontractserver.shared.services import BaseService

if TYPE_CHECKING:
    from opencontractserver.users.models import User

#: The set of user types accepted by the visibility helpers. Resolvers
#: hand off whatever ``info.context.user`` happens to be — a concrete
#: :class:`~opencontractserver.users.models.User`, an object-permission
#: :class:`AnonymousUser`, or ``None`` for unauthenticated WebSocket
#: contexts. All three are normalised inside the helpers.
RequestingUser = Optional[Union["User", AnonymousUser]]


class UserService(BaseService):
    """Permission-aware user queries with profile privacy filtering.

    All public methods accept an optional ``request`` kwarg for service-layer
    API consistency (the standard ``BaseService`` convention). User visibility
    is computed entirely from ``Q``-object filtering rather than per-object
    ``user_can`` calls, so ``request`` is not currently forwarded — it is
    threaded in once a request-aware path exists, mirroring
    ``BaseService.filter_visible``.
    """

    # Permission codenames that indicate > READ access
    WRITE_PERMISSION_CODENAMES: ClassVar[list[str]] = [
        "create_corpus",
        "update_corpus",
        "remove_corpus",
    ]

    @classmethod
    def get_visible_users(
        cls,
        requesting_user: RequestingUser,
        corpus_id: Optional[int] = None,
        include_self: bool = True,
        *,
        request: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get users visible to requesting_user.

        Args:
            requesting_user: The user making the request
            corpus_id: Optional corpus to scope visibility (users with shared access)
            include_self: Whether to include the requesting user (default True)
            request: Accepted for service-layer API consistency (see class docstring).

        Returns:
            QuerySet of User objects visible to the requesting user
        """
        from opencontractserver.shared.services.authorization.discovery import profiles

        qs = profiles(
            requesting_user, corpus_id, include_self, cls.WRITE_PERMISSION_CODENAMES
        )

        # Optimize query - only select needed fields for typical use cases
        qs = qs.only(
            "id",
            "username",
            "email",
            "is_profile_public",
            "is_active",
            "slug",
            "name",
            "first_name",
            "last_name",
        )

        return qs

    @classmethod
    def check_user_visibility(
        cls,
        requesting_user: RequestingUser,
        target_user_id: int,
        *,
        request: Optional[Any] = None,
    ) -> bool:
        """
        Check if requesting_user can see target_user.

        Args:
            requesting_user: The user making the request
            target_user_id: The ID of the user to check visibility for
            request: Accepted for service-layer API consistency (see class docstring).

        Returns:
            True if target_user is visible to requesting_user, False otherwise
        """
        # Users are named on almost every row, so one request asks this often.
        answers = (
            {} if request is None else vars(request).setdefault("_user_visibility", {})
        )
        key = (getattr(requesting_user, "pk", None), target_user_id)
        if key not in answers:
            answers[key] = (
                cls.get_visible_users(requesting_user, request=request)
                .filter(id=target_user_id)
                .exists()
            )
        return answers[key]

    @classmethod
    def get_users_for_mention(
        cls,
        requesting_user: RequestingUser,
        text_search: Optional[str] = None,
        corpus_id: Optional[int] = None,
        limit: int = 20,
        *,
        request: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get users for @ mention autocomplete.

        This is a convenience method that combines visibility filtering with search.

        Args:
            requesting_user: The user making the request
            text_search: Optional text to filter by username or email
            corpus_id: Optional corpus to scope visibility
            limit: Maximum number of results to return
            request: Accepted for service-layer API consistency (see class docstring).

        Returns:
            QuerySet of User objects matching the search criteria
        """
        from django.contrib.auth.models import AnonymousUser

        # Anonymous users cannot mention
        if requesting_user is None or isinstance(requesting_user, AnonymousUser):
            from django.contrib.auth import get_user_model

            User = get_user_model()
            return User.objects.none()

        # Get visible users
        qs = cls.get_visible_users(
            requesting_user, corpus_id=corpus_id, request=request
        )

        # Apply text search if provided
        if text_search:
            qs = qs.filter(
                Q(username__icontains=text_search) | Q(email__icontains=text_search)
            )

        # Order by username and limit results
        return qs.order_by("username")[:limit]
