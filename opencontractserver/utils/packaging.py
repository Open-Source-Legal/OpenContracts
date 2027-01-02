from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile

from opencontractserver.annotations.models import LabelSet
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.corpus_service import CorpusService
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.dicts import (
    OpenContractCorpusType,
    OpenContractCorpusV2Type,
    OpenContractsLabelSetType,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.users.models import User as UserModel

logger = logging.getLogger(__name__)

User = get_user_model()


def package_corpus_for_export(
    corpus: Corpus, *, user, v2_format: bool = False
) -> OpenContractCorpusType | OpenContractCorpusV2Type | None:
    try:

        if corpus.icon:
            base64_encoded_icon = base64.b64encode(corpus.icon.read()).decode("utf-8")
        else:
            base64_encoded_icon = ""

        icon_basename = (
            Path(corpus.icon.name).name if corpus.icon and corpus.icon.name else ""
        )

        labelset = corpus.label_set
        labelset_id = (
            str(labelset.pk)
            if labelset and BaseService.user_has(labelset, user, PermissionTypes.READ)
            else ""
        )
        if v2_format:
            v2_export: OpenContractCorpusV2Type = {
                "id": corpus.id,
                "title": corpus.title,
                "description": corpus.description,
                "icon_name": icon_basename,
                "icon_data": base64_encoded_icon,
                "creator": corpus.creator.slug or "" if corpus.creator else "",
                "label_set": labelset_id,
                "slug": corpus.slug,
                "post_processors": corpus.post_processors or [],
                "preferred_embedder": corpus.preferred_embedder,
                "corpus_agent_instructions": corpus.corpus_agent_instructions,
                "document_agent_instructions": corpus.document_agent_instructions,
                "allow_comments": corpus.allow_comments,
            }
            return v2_export

        v1_export: OpenContractCorpusType = {
            "id": corpus.id,
            "title": corpus.title,
            "description": corpus.description,
            "icon_name": icon_basename,
            "icon_data": base64_encoded_icon,
            "creator": corpus.creator.slug or "" if corpus.creator else "",
            "label_set": labelset_id,
        }
        return v1_export

    except Exception as e:
        logger.error(f"Error packaging corpus {corpus.id} for export: {e}")
        return None


def package_label_set_for_export(
    corpus: Corpus,
    *,
    user,
) -> OpenContractsLabelSetType | None:
    try:
        labelset = corpus.label_set
        if labelset is None or not BaseService.user_has(
            labelset, user, PermissionTypes.READ
        ):
            # Re-import needs a container for visible labels even if the
            # source vocabulary's own metadata is unavailable.
            return {
                "id": 0,
                "title": f"{corpus.title} LabelSet",
                "description": "",
                "icon_name": "",
                "icon_data": "",
                "creator": "",
            }
        if labelset.icon:
            base64_encoded_icon = base64.b64encode(labelset.icon.read()).decode("utf-8")
        else:
            base64_encoded_icon = ""

        icon_basename = (
            Path(labelset.icon.name).name
            if labelset.icon and labelset.icon.name
            else ""
        )

        export: OpenContractsLabelSetType = {
            "id": labelset.id,
            "title": labelset.title,
            "description": labelset.description,
            "icon_name": icon_basename,
            "icon_data": base64_encoded_icon,
            "creator": labelset.creator.slug or "" if labelset.creator else "",
        }
        return export

    except Exception:
        return None


def turn_base64_encoded_file_to_django_content_file(
    base64_string: str, filename: str
) -> ContentFile:

    icon_base64_string = base64_string.encode("utf-8")
    icon_data = base64.decodebytes(icon_base64_string)
    icon_file = ContentFile(icon_data, name=filename)
    return icon_file


def unpack_label_set_from_export(
    data: OpenContractsLabelSetType, user: int | UserModel
) -> LabelSet | None:

    label_set = None
    try:
        icon_data = data["icon_data"] or ""
        # A null name means no icon, as an empty one does: Django refuses to
        # save a file whose name is None, and the label set would be lost.
        icon_file = turn_base64_encoded_file_to_django_content_file(
            base64_string=icon_data, filename=data["icon_name"] or ""
        )

        if isinstance(user, int):
            label_set = LabelSet.objects.create(
                icon=icon_file,
                creator_id=user,
                title=data["title"],
                description=data["description"],
            )
        else:
            label_set = LabelSet.objects.create(
                icon=icon_file,
                creator=user,
                title=data["title"],
                description=data["description"],
            )
        set_permissions_for_obj_to_user(user, label_set, [PermissionTypes.ALL])

    except Exception as e:
        logger.error(
            f"unpack_label_set_from_export() - Unable to unpack label_set: {e}"
        )

    return label_set


def unpack_corpus_from_export(
    data: OpenContractCorpusType,
    user: int | UserModel,
    label_set_id: int,
    corpus_id: int | None,
) -> Corpus | None:
    """
    Unpacks corpus (including base64 encoded icon) into a Corpus
    obj in the database. If you pass in a corpus_id, the imported
    corpus details are overwritten into the corpus with corpus_id
    """

    corpus = None
    try:
        icon_data_str = data["icon_data"] or ""
        icon_base64_string = icon_data_str.encode("utf-8")
        icon_data = base64.decodebytes(icon_base64_string)
        # A null name means no icon, as in unpack_label_set_from_export.
        icon_file = ContentFile(icon_data, name=data["icon_name"] or "")

        # V2-only fields live on OpenContractCorpusV2Type. Detect the V2
        # variant via duck-typing on a representative key so the typed dict
        # accessors below stay narrowed. Although the TypedDict declares
        # ``preferred_embedder``/``corpus_agent_instructions``/
        # ``document_agent_instructions``/``allow_comments`` as required keys,
        # we keep ``in v2_data`` guards on each one so legacy V2 exports that
        # predate one of those fields (e.g. produced before
        # ``allow_comments`` was added) still import cleanly.
        v2_data: OpenContractCorpusV2Type | None = (
            cast(OpenContractCorpusV2Type, data) if "post_processors" in data else None
        )

        v2_fields: dict[str, object] = {}
        if v2_data is not None:
            # ``post_processors`` is the V2 discriminator above so it is
            # guaranteed present here — copy it without a redundant guard.
            v2_fields["post_processors"] = v2_data["post_processors"]
            # One that this installation does not use leaves the corpus with the default.
            embedder = v2_data.get("preferred_embedder")
            if embedder and not CorpusService.embedder_error(embedder):
                v2_fields["preferred_embedder"] = embedder
            if "corpus_agent_instructions" in v2_data:
                v2_fields["corpus_agent_instructions"] = v2_data[
                    "corpus_agent_instructions"
                ]
            if "document_agent_instructions" in v2_data:
                v2_fields["document_agent_instructions"] = v2_data[
                    "document_agent_instructions"
                ]
            if "allow_comments" in v2_data:
                v2_fields["allow_comments"] = v2_data["allow_comments"]

        if corpus_id is not None:
            from opencontractserver.corpuses.services.import_destinations import (
                ImportDestinationService,
            )

            actor = User.objects.get(pk=user) if isinstance(user, int) else user
            corpus = ImportDestinationService.destination(
                actor, corpus_id, annotated=True
            )
            # Its documents are embedded already. reEmbedCorpus changes that.
            if corpus.has_documents():
                v2_fields.pop("preferred_embedder", None)
            corpus.icon = icon_file
            corpus.title = data["title"]
            corpus.description = data["description"]
            corpus.label_set_id = label_set_id
            # Update V2 fields if present
            for field_name, field_value in v2_fields.items():
                setattr(corpus, field_name, field_value)
            corpus.save()
        else:
            base_fields: dict[str, object] = {
                "icon": icon_file,
                "title": data["title"],
                "description": data["description"],
                "label_set_id": label_set_id,
            }
            # Add V2 fields if present
            base_fields.update(v2_fields)

            if isinstance(user, int):
                corpus = Corpus.objects.create(
                    creator_id=user,
                    **base_fields,
                )
            else:
                corpus = Corpus.objects.create(
                    creator=user,
                    **base_fields,
                )

            # Replacing the contents of an existing corpus never changes grants.
            set_permissions_for_obj_to_user(user, corpus, [PermissionTypes.ALL])

    except Exception as e:
        logger.error(f"unpack_corpus_from_export() - Unable to unpack corpus: {e}")

    return corpus
