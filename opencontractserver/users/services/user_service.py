"""User service — permission-aware user queries with profile privacy filtering.

``UserService`` centralises user-visibility logic: corpus-membership-based
privacy filtering for profiles.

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

from typing import TYPE_CHECKING, Optional, Union

from django.contrib.auth.models import AnonymousUser, Permission
from django.db.models import Q, QuerySet

from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.roles import site_admin

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.users.models import User

#: The set of user types accepted by the visibility helpers. Resolvers
#: hand off whatever ``info.context.user`` happens to be — a concrete
#: :class:`~opencontractserver.users.models.User`, an object-permission
#: :class:`AnonymousUser`, or ``None`` for unauthenticated WebSocket
#: contexts. All three are normalised inside the helpers.
RequestingUser = Optional[Union["User", AnonymousUser]]


class UserService(BaseService):
    """Permission-aware user queries with profile privacy filtering."""

    @staticmethod
    def may_do_more(account: "User", user: "User") -> bool:
        """Whether the admin site lets ``account`` do something that ``user`` may not.

        Goes by the rights that ``account`` holds, also while it is deactivated.
        """
        if site_admin(user):
            return False
        if account.is_superuser:
            return True
        held = Permission.objects.filter(Q(user=account) | Q(group__user=account))
        names = held.values_list("content_type__app_label", "codename")
        own = user.get_all_permissions()
        return any(f"{app}.{codename}" not in own for app, codename in names)

    @classmethod
    def get_visible_users(
        cls,
        requesting_user: RequestingUser,
        corpus_id: Optional[int] = None,
        include_self: bool = True,
    ) -> QuerySet:
        """
        Get users visible to requesting_user.

        Args:
            requesting_user: The user making the request
            corpus_id: Optional corpus to scope visibility (users with shared access)
            include_self: Whether to include the requesting user (default True)

        Returns:
            QuerySet of User objects visible to the requesting user
        """
        from opencontractserver.shared.services.authorization.discovery import profiles

        qs = profiles(requesting_user, corpus_id, include_self)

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
    def get_award_recipients(
        cls, awarder: "User", corpus: "Corpus | None"
    ) -> "QuerySet[User]":
        """Whom somebody who may award a badge gives it to.

        That is everyone whose profile they can open, and everyone with whom the
        ``corpus`` of the badge is shared. Administrators award badges to anybody.
        """
        from opencontractserver.shared.services.authorization.roles import site_admin
        from opencontractserver.users.models import User

        people = User.objects.filter(is_active=True)
        if site_admin(awarder):
            return people
        visible = Q(pk__in=cls.get_visible_users(awarder).values("pk"))
        if corpus is None:
            return people.filter(visible)
        return people.filter(visible | cls.shared_with(corpus, people))

    @classmethod
    def check_user_visibility(
        cls,
        requesting_user: RequestingUser,
        target_user_id: int,
    ) -> bool:
        """
        Check if requesting_user can see target_user.

        Args:
            requesting_user: The user making the request
            target_user_id: The ID of the user to check visibility for

        Returns:
            True if target_user is visible to requesting_user, False otherwise
        """
        # Users are named on almost every row, so one request asks this often.
        answers = request_memo("visible users")
        key = (getattr(requesting_user, "pk", None), target_user_id)
        if key not in answers:
            answers[key] = (
                cls.get_visible_users(requesting_user)
                .filter(id=target_user_id)
                .exists()
            )
        return answers[key]
