"""A small law-firm shaped schema that exercises every storage variant.

``Matter``   - direct permission tables, integer key
``Artifact`` - direct permission tables, child of ``Matter`` (cascade target).
               Anything a matter holds: a document, a recording, an exhibit.
``Note``     - generic permission tables, UUID key, child of ``Artifact``
``Tag``      - generic permission tables, text key
``Memo``     - a direct table that is switched off (falls back to generic)

The direct permission models are called ``...Grant`` rather than the usual
``...ObjectPermission`` so that their reverse accessors on the user, group and
permission models cannot collide with a host project that installs this app
to run the suite and has a ``Matter`` or ``Artifact`` model of its own.
"""

import uuid

from django.db import models

from walls.models import GroupObjectPermissionBase, UserObjectPermissionBase


class Matter(models.Model):
    name = models.CharField(max_length=100)

    class Meta:
        permissions = [("review_matter", "Can review matter")]

    def __str__(self):
        return self.name


class MatterUserGrant(UserObjectPermissionBase):
    content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)


class MatterGroupGrant(GroupObjectPermissionBase):
    content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)


class Artifact(models.Model):
    matter = models.ForeignKey(
        Matter,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="artifacts",
    )
    title = models.CharField(max_length=100)

    def __str__(self):
        return self.title


class ArtifactUserGrant(UserObjectPermissionBase):
    content_object = models.ForeignKey(Artifact, on_delete=models.CASCADE)


class ArtifactGroupGrant(GroupObjectPermissionBase):
    content_object = models.ForeignKey(Artifact, on_delete=models.CASCADE)


class Note(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    artifact = models.ForeignKey(
        Artifact, null=True, blank=True, on_delete=models.CASCADE, related_name="notes"
    )
    text = models.CharField(max_length=100)

    def __str__(self):
        return self.text


class Tag(models.Model):
    slug = models.CharField(max_length=50, primary_key=True)

    def __str__(self):
        return self.slug


class Memo(models.Model):
    title = models.CharField(max_length=100)

    def __str__(self):
        return self.title


class MemoUserGrant(UserObjectPermissionBase):
    content_object = models.ForeignKey(Memo, on_delete=models.CASCADE)

    enabled = False
