"""Badge service — permission-aware badge queries with profile privacy filtering.

Badge visibility follows the recipient's profile visibility rules.

Visibility model for UserBadge:
- Badge awards are visible if the recipient's profile is visible
- Follows ``UserService``'s visibility rules
- Corpus-specific badges: visible to users with access to that corpus
- Own badges: always visible regardless of profile privacy

The key insight is that badge visibility derives from user profile
visibility, not from direct badge permissions.

Migrated from ``badges/query_optimizer.py`` as Phase 4 of the service-layer
centralization roadmap — see
docs/refactor_plans/2026-05-19-service-layer-centralization-design.md.
"""

from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from django.db.models import QuerySet

from opencontractserver.badges.criteria_registry import BadgeCriteriaRegistry
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import refused
from opencontractserver.shared.services.authorization.ethical_walls import walled
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import administers
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.badges.models import Badge, UserBadge


class Award(NamedTuple):
    """A badge that somebody has, and whether they have just got it."""

    user_badge: "UserBadge"
    is_new: bool


class BadgeService(BaseService):
    """Permission-aware badge queries with profile privacy filtering.

    Whoever runs a badge changes, awards and revokes it: the corpus that it is of, or a
    site administrator if it is of none.
    """

    DEFAULT_COLOR = "#05313d"
    NOT_FOUND = "Badge not found"
    CORPUS_NOT_FOUND = "Corpus not found"
    AWARD_NOT_FOUND = "User badge not found"

    @classmethod
    def create(
        cls,
        user: Any,
        *,
        name: str,
        description: str,
        icon: str,
        badge_type: str,
        color: str | None = None,
        corpus_pk: Any = None,
        is_auto_awarded: bool = False,
        criteria_config: Any = None,
    ) -> "ServiceResult[Badge]":
        """A new badge, for everybody to see. It takes UPDATE on its corpus."""
        from opencontractserver.badges.models import Badge

        corpus = None
        if corpus_pk is not None:
            corpus = cls.get_or_none(Corpus, corpus_pk, user, PermissionTypes.UPDATE)
            if corpus is None:
                return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        elif not administers(user, Badge, PermissionTypes.CREATE):
            raise PermissionError("You must be a superuser to create global badges.")
        if error := cls._criteria_error(is_auto_awarded, criteria_config):
            return ServiceResult.failure(error)
        badge = Badge.objects.create(
            name=name,
            description=description,
            icon=icon,
            badge_type=badge_type,
            color=color or cls.DEFAULT_COLOR,
            corpus=corpus,
            is_auto_awarded=is_auto_awarded,
            criteria_config=criteria_config,
            creator=user,
            is_public=True,  # Badges are generally public
        )
        return ServiceResult.success(badge)

    @classmethod
    def update(cls, user: Any, badge_pk: Any, **changes: Any) -> "ServiceResult[Badge]":
        """Change these fields. One that is ``None`` stays as it is."""
        from opencontractserver.badges.models import Badge

        badge = cls.get_or_none(Badge, badge_pk, user, PermissionTypes.UPDATE)
        if badge is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        for field, value in changes.items():
            if value is not None:
                setattr(badge, field, value)
        if error := cls._criteria_error(badge.is_auto_awarded, badge.criteria_config):
            return ServiceResult.failure(error)
        badge.save()
        return ServiceResult.success(badge)

    @staticmethod
    def _criteria_error(is_auto_awarded: bool | None, criteria: Any) -> str:
        """What is wrong with the criteria of a badge, or ``""``."""
        if not is_auto_awarded:
            return (
                "Only auto-awarded badges can have criteria configuration"
                if criteria
                else ""
            )
        if not criteria:
            return "Auto-awarded badges must have criteria configuration"
        is_valid, error = BadgeCriteriaRegistry.validate_config(criteria)
        return "" if is_valid else f"Invalid criteria configuration: {error}"

    @classmethod
    def delete(cls, user: Any, badge_pk: Any) -> ServiceResult[None]:
        """The awards go with it."""
        from opencontractserver.badges.models import Badge

        badge = cls.get_or_none(Badge, badge_pk, user, PermissionTypes.DELETE)
        if badge is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        if kept := cls.require_deletable(badge, user):
            return ServiceResult.failure(kept)
        badge.delete()
        return ServiceResult.success(None)

    @classmethod
    def _runs(cls, user: Any, badge: "Badge") -> bool:
        """Whether ``user`` may award and revoke ``badge``."""
        if badge.badge_type == "CORPUS" and badge.corpus:
            crud = PermissionTypes.CRUD
            return not cls.require_permission(badge.corpus, user, crud)
        return administers(user, badge, PermissionTypes.UPDATE)

    @classmethod
    def award(
        cls, user: Any, badge_pk: Any, recipient_pk: Any, *, corpus_pk: Any = None
    ) -> ServiceResult[Award]:
        """Give a badge to somebody, in a corpus or not.

        Whoever may not award it gets the answer for a missing one, and hears nothing
        about the recipient.
        """
        from opencontractserver.badges.models import Badge, UserBadge
        from opencontractserver.users.services import UserService

        badge = cls.get_or_none(Badge, badge_pk, user)
        if badge is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        corpus = None
        if corpus_pk is not None:
            corpus = cls.get_or_none(Corpus, corpus_pk, user)
            if corpus is None:
                return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        if not cls._runs(user, badge):
            return ServiceResult.failure(cls.NOT_FOUND)
        recipients = UserService.get_award_recipients(user, badge.corpus)
        recipient = cls.find(recipients, recipient_pk, user)
        if recipient is None:
            return ServiceResult.failure("User not found")
        place = {"user": recipient, "badge": badge, "corpus": corpus}
        if existing := UserBadge.objects.filter(**place).first():
            return ServiceResult.success(Award(existing, False))
        awarded = UserBadge.objects.create(**place, awarded_by=user)
        return ServiceResult.success(Award(awarded, True))

    @classmethod
    def revoke(cls, user: Any, user_badge_pk: Any) -> ServiceResult[None]:
        """Take a badge back from somebody. The answer is the same for a missing award."""
        from opencontractserver.badges.models import UserBadge

        user_badge = (
            UserBadge.objects.select_related("badge").filter(pk=user_badge_pk).first()
        )
        if user_badge is None or not cls._runs(user, user_badge.badge):
            return ServiceResult.failure(cls.AWARD_NOT_FOUND)
        # Not ``get_or_none``: administrators also take back the badges that came
        # with the installation, which are not public.
        for row, action in (
            (user_badge.badge, PermissionTypes.UPDATE),
            (user_badge, PermissionTypes.DELETE),
        ):
            if walled(user, row, action):
                refused(user, row, action)
                return ServiceResult.failure(cls.AWARD_NOT_FOUND)
        user_badge.delete()
        return ServiceResult.success(None)

    @classmethod
    def get_visible_user_badges(
        cls,
        requesting_user,
        corpus_id: Optional[int] = None,
        user_id: Optional[int] = None,
    ) -> QuerySet:
        """
        Get user badge awards visible to requesting_user.

        Args:
            requesting_user: The user making the request
            corpus_id: Optional corpus to filter badges (for corpus-specific badges)
            user_id: Optional user ID to filter to a specific user's badges

        Returns:
            QuerySet of UserBadge objects visible to the requesting user
        """
        from opencontractserver.badges.models import UserBadge
        from opencontractserver.users.services import UserService

        qs = cls.filter_visible(UserBadge, requesting_user)
        if corpus_id:
            qs = qs.filter(
                user__in=UserService.get_visible_users(
                    requesting_user, corpus_id=corpus_id
                )
            )

        # Filter to specific user if requested
        if user_id:
            qs = qs.filter(user_id=user_id)

        # Optimize query with select_related
        return qs.select_related("user", "badge", "awarded_by", "corpus")

    @classmethod
    def check_user_badge_visibility(
        cls, requesting_user, user_badge_id: int
    ) -> tuple[bool, Optional["UserBadge"]]:
        """
        Check if requesting_user can see a specific user_badge.

        This method provides IDOR protection by returning the same result
        whether the badge doesn't exist or the user doesn't have permission.

        Args:
            requesting_user: The user making the request
            user_badge_id: The ID of the UserBadge to check

        Returns:
            Tuple of (has_permission, user_badge_object)
            - (True, UserBadge) if visible
            - (False, None) if not visible or doesn't exist
        """
        shown = cls.get_visible_user_badges(requesting_user)
        user_badge = cls.find(shown, user_badge_id, requesting_user)
        return user_badge is not None, user_badge


also_decides(
    "badges.Badge",
    "award it",
    "badges/services/badge_service.py::award",
    lambda user, badge: BadgeService.user_has(badge, user, PermissionTypes.READ)
    and BadgeService._runs(user, badge),
)
also_decides(
    "badges.Badge",
    "take it back from somebody",
    "badges/services/badge_service.py::revoke",
    lambda user, badge: BadgeService._runs(user, badge)
    and not walled(user, badge, PermissionTypes.UPDATE),
)
