import logging
import uuid
from typing import Any, ClassVar, Optional

import django
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import (
    AbstractBaseUser,
    AbstractUser,
    AnonymousUser,
    Group,
)
from django.contrib.auth.models import UserManager as DjangoUserManager
from django.db import IntegrityError
from django.db.models import Q, QuerySet
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from walls.models import GroupObjectPermissionBase, UserObjectPermissionBase

from opencontractserver.constants.users import (
    HANDLE_INSERT_RETRY_ATTEMPTS,
    USER_HANDLE_MAX_LENGTH,
)
from opencontractserver.shared.db_utils import table_has_column
from opencontractserver.shared.defaults import jsonfield_default_value
from opencontractserver.shared.fields import NullableJSONField
from opencontractserver.shared.Models import BaseOCModel
from opencontractserver.shared.slug_utils import (
    generate_unique_slug,
    get_reserved_user_slugs,
    sanitize_slug,
    validate_user_slug_or_raise,
)
from opencontractserver.shared.user_can_mixin import PermissionStateMixin
from opencontractserver.shared.utils import calc_oc_file_path
from opencontractserver.types.enums import ExportType
from opencontractserver.users.handle_generator import generate_handle
from opencontractserver.users.validators import UserUnicodeUsernameValidator

logger = logging.getLogger(__name__)


class AutomationCredential(django.db.models.Model):
    """A revocable capability ceiling on an existing user's permissions.

    ``corpus_ids=None`` explicitly permits any corpus; an empty list permits
    none. Secrets are random 256-bit values stored only as SHA-256 digests.
    Rotation preserves the ID so in-progress uploads retain their owner.
    """

    id = django.db.models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False
    )
    user = django.db.models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=django.db.models.CASCADE
    )
    name = django.db.models.CharField(max_length=100)
    secret_hash = django.db.models.CharField(max_length=64, editable=False)
    scopes = django.db.models.JSONField(default=list)
    corpus_ids = django.db.models.JSONField(default=list, null=True)
    expires_at = django.db.models.DateTimeField(null=True, blank=True)
    revoked_at = django.db.models.DateTimeField(null=True, blank=True)
    created_at = django.db.models.DateTimeField(default=timezone.now, editable=False)
    rotated_at = django.db.models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"AutomationCredential({self.pk}, actor={self.user_id})"


class UserProfileManager(DjangoUserManager["User"]):
    """
    Custom manager for User model that implements visible_to_user pattern.

    Issue: #611 - Create User Profile Page with badge display and stats
    Epic: #572 - Social Features Epic
    """

    def visible_to_user(
        self, user: Optional["AbstractBaseUser"] = None
    ) -> QuerySet["User"]:
        """
        Returns queryset filtered to users whose profiles are visible to the requesting user.

        Privacy rules:
        - Superusers are computed like any other user (scoped admin access,
          2026-05): no blanket bypass. Admin / moderation paths that legitimately
          need to reach a private-profile user (e.g. badge awarding) authorize
          the action first and then resolve the target with a direct,
          unfiltered lookup — they do NOT rely on this manager seeing every
          profile. Audit of arbitrary profiles is done via the Django admin site.
        - Own profile is always visible (even if private)
        - Public profiles are visible to everyone
        - Private profiles are only visible to the profile owner

        Args:
            user: The requesting user (or None for anonymous)

        Returns:
            QuerySet of User objects visible to the requesting user
        """
        # Handle None user as anonymous
        if user is None or isinstance(user, AnonymousUser):
            # Anonymous users can only see public profiles
            return self.filter(is_profile_public=True, is_active=True)

        # Authenticated users can see:
        # 1. Their own profile (even if private)
        # 2. All public profiles
        return self.filter(Q(id=user.pk) | Q(is_profile_public=True), is_active=True)


class User(PermissionStateMixin, AbstractUser):
    """Default user for OpenContractServer."""

    # Request-local capability context; never persisted or copied into tasks.
    automation_credential: AutomationCredential | None = None

    # Class attribute — referenced by Django admin forms (UserChangeForm,
    # UserCreationForm) directly, separate from the field validators list.
    username_validator = UserUnicodeUsernameValidator()

    # Declared at class body to avoid mutating the shared Field.validators list on every User() call.
    username = django.db.models.CharField(
        _("username"),
        max_length=150,
        unique=True,
        help_text=_(
            "Required. 150 characters or fewer. Letters, digits and "
            "@/./+/-/_/|/*/\\ only."
        ),
        validators=[UserUnicodeUsernameValidator()],
        error_messages={
            "unique": _("A user with that username already exists."),
        },
    )

    #: First and last name do not cover name patterns around the globe
    name = django.db.models.CharField(_("Name of User"), blank=True, max_length=255)
    first_name = django.db.models.CharField("First Name", blank=True, max_length=255)
    last_name = django.db.models.CharField("First Name", blank=True, max_length=255)

    given_name = django.db.models.CharField("First Name", blank=True, max_length=255)
    family_name = django.db.models.CharField("Last Name", blank=True, max_length=255)
    auth0_Id = django.db.models.CharField("Auth0 User ID", blank=True, max_length=255)
    phone = django.db.models.CharField("Phone Number", blank=True, max_length=255)
    # Informational only — NOT an identity field. Lacks ``unique=True``;
    # duplicate-email rows are allowed. Identity is ``username`` (Auth0 sub).
    # Do not use ``email`` as a join key for sharing, invites, or recovery.
    email = django.db.models.CharField("Email Address", blank=True, max_length=255)

    synced = django.db.models.BooleanField("Synced Remote User Data", default=False)
    is_active = django.db.models.BooleanField(
        "Disabled Account", default=True
    )  # This is the django RemoveUserBackend default field to disable external accounts.
    email_verified = django.db.models.BooleanField("Is email verified?", default=False)
    is_social_user = django.db.models.BooleanField("Social Sign-up", default=False)

    # Open Contracts is going to be deployed publicly on a shoestring budget initially.
    # I'd like to make full functionality available, but I also can't afford to support
    # unlimited usage for others. This flag, if True, will limit total doc count to 10 docs
    # and total private corpus count to 1. All other functionality will remain the same.
    is_usage_capped = django.db.models.BooleanField("Usage Capped?", default=True)

    last_synced = django.db.models.DateTimeField(
        "Last Sync with Remote User Data", blank=True, null=True
    )
    first_signed_in = django.db.models.DateTimeField(
        "First login", default=timezone.now
    )
    last_ip = django.db.models.CharField("Last IP Address", blank=True, max_length=255)
    # Locally signed API tokens issued before this moment are no longer accepted.
    password_changed_at = django.db.models.DateTimeField(
        "Last password change", blank=True, null=True, editable=False
    )

    # Slug for public/profile URLs (case-sensitive)
    slug = django.db.models.CharField(
        "Slug",
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text=(
            "Case-sensitive URL slug. Allowed characters: A-Z, a-z, 0-9, and hyphen (-)."
        ),
    )

    # Reddit-style display handle. Auto-assigned on save when missing;
    # surfaced via the ``UserType.displayName`` GraphQL resolver so users
    # without populated Auth0 ``name``/``given_name`` claims don't fall
    # through to the redacted ``user_<id>`` fallback.
    handle = django.db.models.CharField(
        "Display Handle",
        max_length=USER_HANDLE_MAX_LENGTH,
        unique=True,
        null=True,
        blank=True,
        help_text=(
            "Auto-assigned Reddit-style handle (e.g. 'cleverFox', 'cleverFox42'). "
            "Used by the displayName resolver when Auth0 name claims are absent. "
            "User-facing editing is out of scope for the initial rollout."
        ),
    )

    # Cookie consent tracking
    cookie_consent_accepted = django.db.models.BooleanField(
        "Cookie Consent Accepted",
        default=False,
        help_text="Whether the user has accepted cookie consent",
    )
    cookie_consent_date = django.db.models.DateTimeField(
        "Cookie Consent Date",
        blank=True,
        null=True,
        help_text="When the user accepted cookie consent",
    )

    # Profile visibility (Issue #611 - User Profile Page)
    is_profile_public = django.db.models.BooleanField(
        "Public Profile",
        default=True,
        help_text="Whether this user's profile is visible to other users",
    )

    # User-authored profile content (rendered as Markdown on the profile page).
    # Stored as plain text; sanitisation/rendering lives on the frontend
    # (SafeMarkdown) so the same string can be served to API consumers.
    #
    # NOTE on size enforcement: ``max_length`` on ``TextField`` is *only*
    # honoured by Django's model/form/serializer validators — Postgres maps
    # ``TextField`` to ``TEXT`` regardless, so the column itself has no length
    # cap. The only externally exposed write paths (``UpdateMe`` GraphQL
    # mutation, the DRF ``UserUpdateSerializer``) both go through the
    # serializer which auto-applies these validators, so oversized payloads
    # are rejected. A future contributor adding a code path that bypasses
    # the serializer (e.g. raw ``user.save()`` from a task) MUST validate
    # length explicitly or convert these to ``CharField(max_length=…)``.
    profile_headline = django.db.models.CharField(
        "Profile Headline",
        max_length=200,
        blank=True,
        default="",
        help_text="Short one-line tagline shown at the top of the profile page.",
    )
    profile_about_markdown = django.db.models.TextField(
        "Profile About (Markdown)",
        max_length=5000,
        blank=True,
        default="",
        help_text="Free-form Markdown bio rendered on the public profile.",
    )
    profile_links_markdown = django.db.models.TextField(
        "Profile Links (Markdown)",
        max_length=5000,
        blank=True,
        default="",
        help_text="Markdown list of links rendered on the public profile.",
    )

    # UI Preferences
    dismissed_getting_started = django.db.models.BooleanField(
        "Dismissed Getting Started",
        default=False,
        help_text="Whether the user has dismissed the Getting Started guide on the Discover page",
    )

    # Custom manager for profile visibility
    objects: ClassVar[UserProfileManager] = UserProfileManager()

    # Set until the next save, like ``_password`` after ``set_password``.
    _password_withdrawn = False

    def __str__(self) -> str:
        # Avoid leaking email into __repr__/admin/log surfaces. Slug is the
        # public handle; falls back to username only when slug is unset
        # (pre-migration rows or save() failures), then to ``user_<pk>`` so
        # admin/log lines never collapse to the empty string for users that
        # somehow have neither (matches the GraphQL ``redacted_handle`` shape).
        return self.slug or self.username or f"user_{self.pk}"

    def get_absolute_url(self) -> str:
        """Get url for user's detail view.

        Returns:
            str: URL for user detail.

        """
        return reverse("users:detail", kwargs={"username": self.username})

    def set_unusable_password(self) -> None:
        super().set_unusable_password()
        self._password_withdrawn = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        # ``set_password`` leaves the raw value here until the row is saved.
        changed = getattr(self, "_password", None) is not None
        changed = changed or self._password_withdrawn
        self._password_withdrawn = False
        if changed and not self._state.adding:
            self.password_changed_at = timezone.now()
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {
                    *kwargs["update_fields"],
                    "password_changed_at",
                }
        update_fields = kwargs.get("update_fields")

        # ── Step 1: pre-compute handle (without saving) ──────────────────────
        # Handle is generated before slug so that OAuth/social users can use
        # it as the slug base rather than falling back to "user-N".
        # The Django Walls Anonymous user is a system account that never
        # surfaces to other users and must never receive a handle.
        handle_column_exists = table_has_column(self._meta.db_table, "handle")
        handle_being_saved = update_fields is None or "handle" in update_fields
        needs_handle = (
            handle_column_exists
            and handle_being_saved
            and (not self.handle or not str(self.handle).strip())
            and self.username != "Anonymous"
        )

        user_cls = type(self)
        if needs_handle:
            # Assign the first candidate to ``self.handle`` now so the slug
            # generation below can use it. The actual save (with IntegrityError
            # retry) happens in Step 3.
            scope_qs = user_cls.objects.all()
            self.handle = generate_handle(
                scope_qs=scope_qs.exclude(pk=self.pk) if self.pk else scope_qs,
            )

        # ── Step 2: ensure slug exists and is valid ───────────────────────────
        # Avoid referencing the slug column before it exists in early migrations.
        slug_column_exists = table_has_column(self._meta.db_table, "slug")
        slug_being_saved = update_fields is None or "slug" in update_fields

        if slug_column_exists and slug_being_saved:
            if not self.slug or not isinstance(self.slug, str) or not self.slug.strip():
                # For social/OAuth users the Django ``username`` is the raw
                # provider sub (e.g. ``google-oauth2|114688...``). Sanitizing
                # that as a slug base strips the ``|`` separator and exposes
                # the OAuth identity publicly. Use the friendly handle instead;
                # Step 1 above pre-populates ``self.handle`` for new users so
                # it is already available here — no "user-N" fallback needed.
                is_oauth_user = "|" in (self.username or "") or bool(
                    getattr(self, "is_social_user", False)
                )
                if is_oauth_user:
                    base_value = self.handle or "user"
                else:
                    base_value = self.username or self.email or "user"
                scope_qs_slug = get_user_model().objects.all()
                self.slug = generate_unique_slug(
                    base_value=base_value,
                    scope_qs=(
                        scope_qs_slug.exclude(pk=self.pk) if self.pk else scope_qs_slug
                    ),
                    slug_field="slug",
                    max_length=64,
                    fallback_prefix="user",
                    reserved=get_reserved_user_slugs(),
                )
            else:
                sanitized = sanitize_slug(self.slug, max_length=64)
                if not sanitized:
                    from django.core.exceptions import ValidationError

                    raise ValidationError({"slug": "Slug cannot be empty."})
                # Accounts called "admin" and the like used to be given a
                # reserved slug. They keep it: rejecting the stored value would
                # make every later save of the account fail.
                already_theirs = (
                    sanitized in get_reserved_user_slugs()
                    and get_user_model()
                    .objects.filter(pk=self.pk, slug=sanitized)
                    .exists()
                )
                if not already_theirs:
                    validate_user_slug_or_raise(sanitized)
                self.slug = sanitized

        # ── Step 3: save (with handle collision retry when needed) ────────────
        created = self.id is None

        if needs_handle:
            # Bounded retry loop: ``generate_handle`` checks uniqueness with a
            # non-locking ``.exists()`` query, so two concurrent inserts can
            # sample the same candidate before either commits. Catch the
            # resulting unique-constraint IntegrityError on the ``handle``
            # column and re-roll. With the ~56k-pair namespace the first
            # attempt almost always wins; the bound prevents pathological
            # loops if the namespace is misconfigured.
            #
            # ``scope_qs`` excludes ``self.pk`` only when re-saving an existing
            # row. For a brand-new INSERT, ``self.pk`` is ``None`` and stays
            # ``None`` even across failed attempts: Django captures the
            # RETURNING id only on a successful INSERT, so an IntegrityError
            # leaves ``self.pk`` unset for the next iteration — there is no
            # committed row of ours to exclude from the uniqueness check.
            scope_qs = user_cls.objects.all()
            for attempt in range(HANDLE_INSERT_RETRY_ATTEMPTS):
                try:
                    super().save(*args, **kwargs)
                    break
                except IntegrityError:
                    # Don't string-parse the DB error message — formats vary
                    # across drivers and constraint names. Instead query for
                    # an existing row holding our chosen handle: a hit means
                    # this WAS a handle collision and we should re-roll; a
                    # miss means the IntegrityError came from another column
                    # (username, slug, …) and must propagate.
                    chosen = self.handle
                    self.handle = None
                    if not chosen or not (
                        user_cls.objects.exclude(pk=self.pk)
                        .filter(handle=chosen)
                        .exists()
                    ):
                        raise
                    if attempt == HANDLE_INSERT_RETRY_ATTEMPTS - 1:
                        raise
                    # Re-roll handle and regenerate any handle-derived slug.
                    self.handle = generate_handle(
                        scope_qs=scope_qs.exclude(pk=self.pk) if self.pk else scope_qs,
                    )
                    is_oauth_user = "|" in (self.username or "") or bool(
                        getattr(self, "is_social_user", False)
                    )
                    if (
                        is_oauth_user
                        and slug_column_exists
                        and slug_being_saved
                        and self.slug
                    ):
                        scope_qs_slug = get_user_model().objects.all()
                        self.slug = generate_unique_slug(
                            base_value=self.handle,
                            scope_qs=(
                                scope_qs_slug.exclude(pk=self.pk)
                                if self.pk
                                else scope_qs_slug
                            ),
                            slug_field="slug",
                            max_length=64,
                            fallback_prefix="user",
                        )
        else:
            super().save(*args, **kwargs)

        # after save user has ID
        # add user to group only after creating
        if created and not self.username == "Anonymous":
            logger.info(
                f"Adding user {self.username} to group {settings.DEFAULT_PERMISSIONS_GROUP}"
            )
            # Ensure the default permissions group is present even if database was flushed during tests.
            # Using get_or_create avoids breaking user creation when the group is missing.
            my_group, _ = Group.objects.get_or_create(
                name=settings.DEFAULT_PERMISSIONS_GROUP
            )
            self.groups.add(my_group)


class Assignment(django.db.models.Model):
    """
    This was included very early in an aspirational attempt to build some workflow
    functionality to assign and track review to specific users. Still a good idea, still
    not started, and still a lot of work ;-). Leaving this, but it's not used anywhere ATM.
    """

    name = django.db.models.CharField(max_length=1024, null=True, blank=True)
    document = django.db.models.ForeignKey(
        "documents.Document", null=False, on_delete=django.db.models.CASCADE
    )
    corpus = django.db.models.ForeignKey(
        "corpuses.Corpus", null=True, on_delete=django.db.models.CASCADE
    )

    resulting_annotations = django.db.models.ManyToManyField(
        "annotations.Annotation", blank=True
    )
    resulting_relationships = django.db.models.ManyToManyField(
        "annotations.Relationship", blank=True
    )

    comments = django.db.models.TextField(default="", blank=False)

    # Sharing
    assignor = django.db.models.ForeignKey(
        get_user_model(),
        on_delete=django.db.models.CASCADE,
        related_name="created_assignments",
        related_query_name="created_assignment",
        null=False,
        default=1,
    )
    assignee = django.db.models.ForeignKey(
        get_user_model(),
        related_name="my_assignments",
        related_query_name="my_assignment",
        on_delete=django.db.models.SET_NULL,
        null=True,
        blank=True,
    )

    # Timing variables
    completed_at = django.db.models.DateTimeField(
        "Creation Date and Time", default=None, blank=True, null=True
    )
    created = django.db.models.DateTimeField(
        "Creation Date and Time", default=timezone.now
    )
    modified = django.db.models.DateTimeField(default=timezone.now, blank=True)

    class Meta:
        permissions = (
            ("permission_assignment", "permission assignment"),
            ("publish_assignment", "publish assignment"),
            ("create_assignment", "create assignment"),
            ("read_assignment", "read assignment"),
            ("update_assignment", "update assignment"),
            ("remove_assignment", "delete assignment"),
            ("comment_assignment", "comment assignment"),
        )

    # Override save to update modified on save
    def save(self, *args: Any, **kwargs: Any) -> None:
        """On save, update timestamps"""
        if not self.pk:
            self.created = timezone.now()
        self.modified = timezone.now()

        return super().save(*args, **kwargs)


# Model for Django Walls permissions.
class AssignmentUserObjectPermission(UserObjectPermissionBase):
    content_object = django.db.models.ForeignKey(
        "Assignment", on_delete=django.db.models.CASCADE
    )
    # enabled = False


# Model for Django Walls permissions.
class AssignmentGroupObjectPermission(GroupObjectPermissionBase):
    content_object = django.db.models.ForeignKey(
        "Assignment", on_delete=django.db.models.CASCADE
    )
    # enabled = False


# Can't use lambdas in migrations, sadly, so need to wrap underlying function
def calculate_export_filename(instance: "UserExport", filename: str) -> str:
    return calc_oc_file_path(
        instance, filename, f"user_{instance.creator.id}/exports/{filename}"
    )


class UserExport(BaseOCModel):

    file = django.db.models.FileField(blank=True, upload_to=calculate_export_filename)
    name = django.db.models.CharField(max_length=1024, null=True, blank=True)
    created = django.db.models.DateTimeField(default=timezone.now)
    started = django.db.models.DateTimeField(null=True)
    finished = django.db.models.DateTimeField(null=True)
    errors = django.db.models.TextField(blank=True)
    post_processors = django.db.models.JSONField(
        default=list,
        blank=True,
        help_text="List of fully qualified Python paths to post-processor functions",
    )
    input_kwargs = NullableJSONField(
        default=jsonfield_default_value,
        null=True,
        blank=True,
        help_text="Additional keyword arguments to pass to post-processors",
    )

    format = django.db.models.CharField(
        max_length=128,
        blank=False,
        null=False,
        choices=ExportType.choices(),
        default=ExportType.OPEN_CONTRACTS,
    )

    # Backend stuff
    backend_lock = django.db.models.BooleanField(
        default=False
    )  # If this is being processed by backend

    # Sharing
    is_public = django.db.models.BooleanField(default=False)
    creator = django.db.models.ForeignKey(
        get_user_model(),
        on_delete=django.db.models.CASCADE,
        null=False,
        default=1,
    )

    class Meta:
        permissions = (
            ("permission_userexport", "permission user export"),
            ("publish_userexport", "publish user export"),
            ("create_userexport", "create user export"),
            ("read_userexport", "read user export"),
            ("update_userexport", "update user export"),
            ("remove_userexport", "delete user export"),
            ("comment_userexport", "comment user export"),
        )

    # Override save to update modified on save
    def save(self, *args: Any, **kwargs: Any) -> None:
        """On save, update timestamps"""
        if not self.pk:
            self.created = timezone.now()

        return super().save(*args, **kwargs)


# Model for Django Walls permissions.
class UserExportUserObjectPermission(UserObjectPermissionBase):
    content_object = django.db.models.ForeignKey(
        "UserExport", on_delete=django.db.models.CASCADE
    )
    # enabled = False


# Model for Django Walls permissions.
class UserExportGroupObjectPermission(GroupObjectPermissionBase):
    content_object = django.db.models.ForeignKey(
        "UserExport", on_delete=django.db.models.CASCADE
    )
    # enabled = False


# Can't use lambda functions so need a wrapper
def calculate_import_filename(instance: "UserImport", filename: str) -> str:
    return calc_oc_file_path(
        instance, filename, f"user_{instance.creator.id}/imports/{filename}"
    )


class UserImport(BaseOCModel):
    zip = django.db.models.FileField(blank=True, upload_to=calculate_import_filename)
    name = django.db.models.CharField(max_length=1024, null=True, blank=True)
    created = django.db.models.DateTimeField(default=timezone.now)
    started = django.db.models.DateTimeField(null=True)
    finished = django.db.models.DateTimeField(null=True)
    errors = django.db.models.TextField(blank=True)

    # Sharing
    is_public = django.db.models.BooleanField(default=False)
    creator = django.db.models.ForeignKey(
        get_user_model(),
        on_delete=django.db.models.CASCADE,
        null=False,
        default=1,
    )

    class Meta:
        permissions = (
            ("permission_userimport", "permission user import"),
            ("publish_userimport", "publish user import"),
            ("create_userimport", "create user import"),
            ("read_userimport", "read user import"),
            ("update_userimport", "update user import"),
            ("remove_userimport", "delete user import"),
            ("comment_userimport", "comment user import"),
        )

    # Override save to update modified on save
    def save(self, *args: Any, **kwargs: Any) -> None:
        """On save, update timestamps"""
        if not self.pk:
            self.created = timezone.now()

        return super().save(*args, **kwargs)


class Auth0APIToken(django.db.models.Model):
    token = django.db.models.TextField("Auth0 Token")
    expiration_Date = django.db.models.DateTimeField("Token Expiration Date:")
    refreshing = django.db.models.BooleanField("Refreshing Token", default=False)
    auth0_Response = django.db.models.TextField("Last Response from Auth0")


class Installation(django.db.models.Model):
    """
    Singleton model to track installation-specific information for telemetry.
    Only one instance of this model should ever exist.
    """

    id = django.db.models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier for this installation",
    )
    created = django.db.models.DateTimeField(
        "Installation Date", default=timezone.now, editable=False
    )

    class Meta:
        verbose_name = "Installation"
        verbose_name_plural = "Installation"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Ensure only one instance exists"""
        if Installation.objects.exists() and not self.pk:
            raise ValueError("Cannot create multiple Installation instances")
        return super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "Installation":
        """Get or create the singleton installation instance"""
        instance, _ = cls.objects.get_or_create()
        return instance


class SystemStats(django.db.models.Model):
    """Materialised install-wide aggregate metrics (issue #1908).

    A singleton snapshot refreshed on a schedule by
    ``opencontractserver.tasks.stats_tasks.refresh_system_stats`` so headline
    surfaces (dashboards, landing tiles) read pre-computed counts in one
    indexed PK lookup instead of running full-table ``COUNT``s on every page
    load. Once annotation volume reaches the hundreds of thousands those
    on-request counts dominate latency.

    IMPORTANT: these are GLOBAL counts — they are NOT permission-scoped. Use
    them for install-level metrics, never as a per-user "what can I see"
    figure (the Browse-annotations "Total" tile stays per-user and exact via
    the cached-count queryset, not this model).

    ``compute_values()`` is the single source of truth for the count
    definitions and is shared with the telemetry heartbeat so the two never
    drift.
    """

    # Fixed primary key for the lone row — readers fetch it with
    # ``SystemStats.get()`` rather than ordering/filtering.
    SINGLETON_PK = 1

    # The aggregate count fields, in one place so ``compute_values`` and any
    # consumer (the refresh task, GraphQL type) iterate the same set.
    COUNT_FIELDS = (
        "user_count",
        "document_count",
        "corpus_count",
        "annotation_count",
        "conversation_count",
        "message_count",
    )

    id = django.db.models.PositiveSmallIntegerField(
        primary_key=True, default=SINGLETON_PK, editable=False
    )
    # Counts use BigInteger so the snapshot never overflows as the install
    # grows (annotation counts in particular can climb past the ~2.1B
    # PositiveInteger ceiling over a deployment's lifetime).
    user_count = django.db.models.PositiveBigIntegerField(default=0)
    document_count = django.db.models.PositiveBigIntegerField(default=0)
    corpus_count = django.db.models.PositiveBigIntegerField(default=0)
    annotation_count = django.db.models.PositiveBigIntegerField(
        default=0, help_text="Non-structural annotations (matches telemetry)."
    )
    conversation_count = django.db.models.PositiveBigIntegerField(default=0)
    message_count = django.db.models.PositiveBigIntegerField(default=0)
    computed_at = django.db.models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the snapshot was last recomputed; null until first run.",
    )
    created = django.db.models.DateTimeField(default=timezone.now, editable=False)
    modified = django.db.models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "System Stats"
        verbose_name_plural = "System Stats"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Pin every instance to the singleton primary key."""
        self.id = self.SINGLETON_PK
        return super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "SystemStats":
        """Get or create the singleton stats row (zeros until first refresh)."""
        instance, _ = cls.objects.get_or_create(pk=cls.SINGLETON_PK)
        return instance

    @staticmethod
    def compute_values() -> dict[str, int]:
        """Compute the live aggregate counts — the single source of truth.

        Shared by :meth:`refresh` and by the telemetry heartbeat
        (``opencontractserver.tasks.telemetry_tasks.send_usage_heartbeat``) so
        the materialised snapshot and the telemetry payload always agree on
        what each count means. Imports are deferred to avoid import cycles
        (this module is loaded early in app startup).
        """
        from opencontractserver.annotations.models import Annotation
        from opencontractserver.conversations.models import ChatMessage, Conversation
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import DocumentPath

        return {
            "user_count": get_user_model().objects.filter(is_active=True).count(),
            "document_count": (
                DocumentPath.objects.filter(is_deleted=False, is_current=True)
                .values("document_id")
                .distinct()
                .count()
            ),
            "corpus_count": Corpus.objects.count(),
            "annotation_count": Annotation.objects.filter(structural=False).count(),
            "conversation_count": Conversation.objects.filter(
                deleted_at__isnull=True
            ).count(),
            "message_count": ChatMessage.objects.filter(
                deleted_at__isnull=True
            ).count(),
        }

    @classmethod
    def refresh(cls) -> "SystemStats":
        """Recompute the aggregate counts and persist them on the singleton."""
        instance = cls.get()
        for field, value in cls.compute_values().items():
            setattr(instance, field, value)
        instance.computed_at = timezone.now()
        instance.save()
        return instance
