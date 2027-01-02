"""Who moderates the threads of a corpus: its creator appoints them.

What a moderator may do with a thread is up to
``authorization/discussions.py::can_moderate``.
"""

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import own_row
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus


class ModeratorService(BaseService):
    """Everybody but the creator of the corpus gets the answer for a missing one."""

    CORPUS_NOT_FOUND = "Corpus not found"
    NO_MODERATOR = "User is not a moderator of this corpus"

    @staticmethod
    def _own_corpus(user: Any, corpus_pk: Any) -> "Corpus | None":
        from opencontractserver.corpuses.models import Corpus

        return own_row(
            Corpus.objects.all(), corpus_pk, user, PermissionTypes.PERMISSION
        )

    @staticmethod
    def _permissions_error(permissions: Collection[str]) -> str:
        """Which of them is no power of a moderator, or ``""``."""
        from opencontractserver.conversations.models import ModeratorPermissionChoices

        valid = ModeratorPermissionChoices.values
        for permission in permissions:
            if permission not in valid:
                return (
                    f"Invalid permission: {permission}. "
                    f"Valid options: {', '.join(valid)}"
                )
        return ""

    @classmethod
    def appoint(
        cls, user: Any, corpus_pk: Any, person_pk: Any, permissions: Collection[str]
    ) -> ServiceResult[bool]:
        """Make somebody a moderator with these powers, or give one others.

        The value is whether they are a new one. ``user`` has to see their profile. A
        private one and a deactivated account are not found.
        """
        from opencontractserver.conversations.models import CorpusModerator
        from opencontractserver.users.services import UserService

        corpus = cls._own_corpus(user, corpus_pk)
        if corpus is None:
            return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        person = cls.find(UserService.get_visible_users(user), person_pk, user)
        if person is None:
            return ServiceResult.failure("User not found")
        if error := cls._permissions_error(permissions):
            return ServiceResult.failure(error)
        _moderator, is_new = CorpusModerator.objects.update_or_create(
            corpus=corpus,
            user=person,
            defaults={
                "permissions": list(permissions),
                "assigned_by": user,
                "creator": user,
            },
        )
        return ServiceResult.success(is_new)

    @classmethod
    def dismiss(cls, user: Any, corpus_pk: Any, person_pk: Any) -> ServiceResult[bool]:
        """Somebody moderates a corpus no longer. The value is whether they did."""
        from opencontractserver.conversations.models import CorpusModerator

        corpus = cls._own_corpus(user, corpus_pk)
        if corpus is None:
            return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        moderator = CorpusModerator.objects.filter(
            corpus=corpus, user_id=person_pk
        ).first()
        if moderator is None:
            return ServiceResult.success(False)
        moderator.delete()
        return ServiceResult.success(True)

    @classmethod
    def change_permissions(
        cls, user: Any, corpus_pk: Any, person_pk: Any, permissions: Collection[str]
    ) -> ServiceResult[None]:
        """Give a moderator other powers."""
        from opencontractserver.conversations.models import CorpusModerator

        corpus = cls._own_corpus(user, corpus_pk)
        if corpus is None:
            return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        if error := cls._permissions_error(permissions):
            return ServiceResult.failure(error)
        moderator = CorpusModerator.objects.filter(
            corpus=corpus, user_id=person_pk
        ).first()
        if moderator is None:
            return ServiceResult.failure(cls.NO_MODERATOR)
        moderator.permissions = list(permissions)
        moderator.save(update_fields=["permissions"])
        return ServiceResult.success(None)


also_decides(
    "corpuses.Corpus",
    "appoint its moderators",
    "conversations/services/moderators.py::_own_corpus",
    lambda user, corpus: ModeratorService._own_corpus(user, corpus.pk),
)
