"""Generated strawberry GraphQL module (graphene migration).

Shape-generated from the graphene schema; stub functions marked PORT(...)
carry the ported business logic. See config/graphql_new/manifest.json.
"""

# mypy: disable-error-code="name-defined, valid-type, arg-type"
#   Code-generation artifacts of the strawberry schema bindings that
#   mypy's static pass cannot resolve, NOT real typing defects:
#     name-defined / valid-type — ``Annotated["XType", strawberry.lazy(...)]``
#       forward-reference strings + the runtime-generated ``*Connection``
#       types (``make_connection_types``).
#     arg-type — resolvers construct result types with ``to_global_id()``
#       (``str``) for ``strawberry.ID`` fields and return Django MODEL
#       instances where the field annotation names the strawberry type
#       (the graphene-django resolver contract). Both are correct at
#       runtime. Hand-written config/graphql/core/* stays fully checked.
# flake8: noqa: E501, F821 — generated strawberry schema module.
# E501: long GraphQL field/argument ``description=`` strings and the
# single-line generated resolver signatures (black cannot split string
# literals). F821: ``Annotated["XType", strawberry.lazy(...)]`` /
# ``cast("QuerySet", ...)`` forward-reference STRINGS that pyflakes
# resolves as names — the whole point of strawberry.lazy is to avoid the
# import (which would then be F401). Both are code-generation artifacts,
# not defects; hand-written modules (config/graphql/core/*, security.py,
# testing.py, filters.py, …) stay fully linted.

from __future__ import annotations

import logging
from typing import Annotated

import strawberry
from django.conf import settings
from django.db import DatabaseError

from config.graphql._util import strip_unset
from config.graphql.core.auth import PermissionDenied, require_authenticated
from config.graphql.core.mutations import drf_deletion, drf_mutation
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.core.scalars import GenericScalar
from config.graphql.ratelimits import RateLimited, RateLimits, graphql_ratelimit
from config.graphql.serializers import CorpusSerializer
from config.telemetry import record_event
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.agents.services import CorpusMemoryService
from opencontractserver.analyzer.models import Analyzer
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
)
from opencontractserver.corpuses.services import (
    CorpusActionService,
    CorpusDocumentService,
    CorpusService,
)
from opencontractserver.corpuses.services.branding import (
    corpus_readme_will_be_auto_branded,
)
from opencontractserver.corpuses.services.corpus_actions import NewAgent
from opencontractserver.corpuses.services.labels import CorpusLabelService
from opencontractserver.extracts.models import Fieldset
from opencontractserver.utils.ids import from_global_id, to_global_id

logger = logging.getLogger(__name__)


@strawberry.type(name="StartCorpusFork")
class StartCorpusFork:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    new_corpus: None | (
        Annotated[CorpusType, strawberry.lazy("config.graphql.corpus_types")]
    ) = strawberry.field(name="newCorpus", default=None)


register_type("StartCorpusFork", StartCorpusFork, model=None)


@strawberry.type(
    name="ReEmbedCorpus",
    description="Re-embed all annotations in a corpus with a different embedder (Issue #437).\n\nThis is the controlled migration path for changing a corpus's embedder\nafter documents have been added. It:\n1. Validates the new embedder exists in the registry\n2. Locks the corpus (backend_lock=True)\n3. Queues a background task that updates preferred_embedder and\n   generates new embeddings for all annotations\n4. The corpus unlocks automatically when re-embedding completes\n\nOnly the corpus creator can trigger re-embedding.",
)
class ReEmbedCorpus:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("ReEmbedCorpus", ReEmbedCorpus, model=None)


@strawberry.type(
    name="SetCorpusVisibility",
    description="Set corpus visibility (public/private).\n\nRequires one of:\n- User is the corpus creator (owner), OR\n- User has PERMISSION permission on the corpus\n\nSuperusers need the same.\n\nSecurity notes:\n- Permission check prevents users from escalating access\n- Uses existing make_corpus_public_task for cascading public visibility\n- Making private also closes the documents, extracts and analyses in the corpus",
)
class SetCorpusVisibility:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("SetCorpusVisibility", SetCorpusVisibility, model=None)


@strawberry.type(name="CreateCorpusMutation")
class CreateCorpusMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)


register_type("CreateCorpusMutation", CreateCorpusMutation, model=None)


@strawberry.type(name="UpdateCorpusMutation")
class UpdateCorpusMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)


register_type("UpdateCorpusMutation", UpdateCorpusMutation, model=None)


@strawberry.type(
    name="UpdateCorpusDescription",
    description="Mutation to update a corpus's markdown description, creating a new version in the process.\nOnly the corpus creator can update the description.",
)
class UpdateCorpusDescription:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[CorpusType, strawberry.lazy("config.graphql.corpus_types")]
    ) = strawberry.field(name="obj", default=None)
    version: int | None = strawberry.field(
        name="version", description="The new version number after update", default=None
    )


register_type("UpdateCorpusDescription", UpdateCorpusDescription, model=None)


@strawberry.type(name="DeleteCorpusMutation")
class DeleteCorpusMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteCorpusMutation", DeleteCorpusMutation, model=None)


@strawberry.type(
    name="AddDocumentsToCorpus",
    description="Add existing documents to a corpus.\n\nDelegates to CorpusDocumentService.add_documents_to_corpus() for:\n- Permission checking (corpus UPDATE permission)\n- Document validation (user owns or public)\n- Dual-system update (DocumentPath + corpus.add_document)",
)
class AddDocumentsToCorpus:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("AddDocumentsToCorpus", AddDocumentsToCorpus, model=None)


@strawberry.type(
    name="RemoveDocumentsFromCorpus",
    description="Remove documents from a corpus (soft-delete).\n\nDelegates to CorpusDocumentService.remove_documents_from_corpus() for:\n- Permission checking (corpus DELETE permission)\n- Soft-delete via DocumentPath (creates is_deleted=True record)\n- Audit trail",
)
class RemoveDocumentsFromCorpus:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("RemoveDocumentsFromCorpus", RemoveDocumentsFromCorpus, model=None)


@strawberry.type(
    name="CreateCorpusAction",
    description="Create a new CorpusAction that will be triggered when events occur in a corpus.\n\nAction types:\n- **Fieldset**: Run data extraction (fieldset_id)\n- **Analyzer**: Run classification/annotation (analyzer_id)\n- **Agent**: Execute an AI agent task. Provide task_instructions describing what the\n  agent should do. Optionally link an agent_config_id for custom persona/tool defaults,\n  or use create_agent_inline=True for thread/message moderation.\n- **Lightweight agent**: Just provide task_instructions (no agent_config needed).\n  The system auto-selects tools based on the trigger type.\n\nRequires CRUD permission on the corpus.",
)
class CreateCorpusAction:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[CorpusActionType, strawberry.lazy("config.graphql.agent_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateCorpusAction", CreateCorpusAction, model=None)


@strawberry.type(
    name="UpdateCorpusAction",
    description="Update an existing CorpusAction.\nAllows updating name, trigger, action type (fieldset/analyzer/agent), disabled state,\nand agent-specific settings.\nRequires the user to be the creator of the action.",
)
class UpdateCorpusAction:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[CorpusActionType, strawberry.lazy("config.graphql.agent_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("UpdateCorpusAction", UpdateCorpusAction, model=None)


@strawberry.type(
    name="DeleteCorpusAction",
    description="Mutation to delete a CorpusAction.\nTakes UPDATE on its corpus. One that runs on all corpuses also takes a superuser.",
)
class DeleteCorpusAction:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteCorpusAction", DeleteCorpusAction, model=None)


@strawberry.type(
    name="RunCorpusAction",
    description="Manually trigger a specific agent-based corpus action on a document.\n\nSuperuser-only. Creates a CorpusActionExecution record and dispatches\nthe run_agent_corpus_action Celery task.",
)
class RunCorpusAction:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[
            CorpusActionExecutionType, strawberry.lazy("config.graphql.agent_types")
        ]
    ) = strawberry.field(name="obj", default=None)


register_type("RunCorpusAction", RunCorpusAction, model=None)


@strawberry.type(
    name="StartCorpusActionBatchRun",
    description="Run an agent-based corpus action against every eligible document in the corpus.",
)
class StartCorpusActionBatchRun:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    queued_count: int | None = strawberry.field(
        name="queuedCount",
        description="Number of new CorpusActionExecution rows created.",
        default=None,
    )
    skipped_already_run_count: int | None = strawberry.field(
        name="skippedAlreadyRunCount",
        description="Active documents skipped because they already have a queued, running, or completed execution for this action.",
        default=None,
    )
    total_active_documents: int | None = strawberry.field(
        name="totalActiveDocuments",
        description="Total active documents in the corpus at evaluation time.",
        default=None,
    )
    executions: None | (
        list[
            None
            | (
                Annotated[
                    CorpusActionExecutionType,
                    strawberry.lazy("config.graphql.agent_types"),
                ]
            )
        ]
    ) = strawberry.field(
        name="executions",
        description="The freshly created execution rows (status=QUEUED).",
        default=None,
    )


register_type("StartCorpusActionBatchRun", StartCorpusActionBatchRun, model=None)


@strawberry.type(
    name="AddTemplateToCorpus",
    description="Add an action template to a corpus by cloning it into a CorpusAction.\n\nThis is the core of the Action Library feature: users browse available\ntemplates and opt-in per corpus. Once cloned, the action is a regular\nCorpusAction that can be edited/toggled/deleted like any other.\n\nPrevents duplicates: the same template cannot be added twice to the same\ncorpus (checked via source_template FK).\n\nRequires the user to be the corpus creator or have CRUD permission.",
)
class AddTemplateToCorpus:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[CorpusActionType, strawberry.lazy("config.graphql.agent_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("AddTemplateToCorpus", AddTemplateToCorpus, model=None)


@strawberry.type(
    name="SetupCorpusIntelligence",
    description="One-click collection-intelligence setup.\n\nComposes the default enrichment bundle in a single idempotent call:\ninstalls the reference-enrichment analyzer as an ``add_document`` action\nand starts the first weave (deterministic), then clones the description +\nsummary action templates and batch-runs each over every document already\nin the corpus (LLM). Safe to repeat — every step skips work that already\nexists. Requires CRUD permission on the corpus — the tier\nAddTemplateToCorpus and CreateCorpusAction gate the identical writes at.",
)
class SetupCorpusIntelligence:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    summary: None | (
        Annotated[
            CorpusIntelligenceSetupSummaryType,
            strawberry.lazy("config.graphql.corpus_types"),
        ]
    ) = strawberry.field(name="summary", default=None)


register_type("SetupCorpusIntelligence", SetupCorpusIntelligence, model=None)


@strawberry.type(
    name="ToggleCorpusMemory",
    description="Toggle the agent memory system on/off for a corpus.\n\nWhen enabled, each user's agent keeps private notes distilled from that\nuser's own conversations with the corpus. Only that user and\ntheir agent read them. The corpus also has a shared memory, which\neveryone who can read the corpus sees in its Memory tab. A conversation is\nnever distilled into it: people with write access add to it on purpose.\n\nRequires CRUD permission on the corpus.",
)
class ToggleCorpusMemory:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    corpus: None | (
        Annotated[CorpusType, strawberry.lazy("config.graphql.corpus_types")]
    ) = strawberry.field(name="corpus", default=None)


register_type("ToggleCorpusMemory", ToggleCorpusMemory, model=None)


@strawberry.type(
    name="CreateArtifact",
    description="Create a shareable poster (Artifact) of a corpus from a template.\n\nREAD-gated on the corpus (you can make a poster of any collection you can\nsee): its ``/a/<slug>`` link is shareable to anyone who can read the\nsource corpus (corpus-as-gate ONLY — there is no per-artifact visibility\noverride), and its data still only renders to viewers who can read the\ncorpus. ``template`` is validated against the service's registry.",
)
class CreateArtifact:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    artifact: None | (
        Annotated[ArtifactType, strawberry.lazy("config.graphql.corpus_types")]
    ) = strawberry.field(name="artifact", default=None)


register_type("CreateArtifact", CreateArtifact, model=None)


@strawberry.type(
    name="UpdateArtifact",
    description="Edit an artifact's configurable captions — creator only.",
)
class UpdateArtifact:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    artifact: None | (
        Annotated[ArtifactType, strawberry.lazy("config.graphql.corpus_types")]
    ) = strawberry.field(name="artifact", default=None)


register_type("UpdateArtifact", UpdateArtifact, model=None)


@strawberry.type(
    name="SetArtifactImage",
    description="Persist the rendered poster PNG so ``/a/<slug>`` has a stable og:image.\n\nThe poster is an SVG rendered client-side; the editor rasterises it and\nuploads the bytes here on save. (A production deploy can swap in a headless\nserver render behind the same field without changing the contract.)\nCreator-only.",
)
class SetArtifactImage:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    image_url: str | None = strawberry.field(name="imageUrl", default=None)


register_type("SetArtifactImage", SetArtifactImage, model=None)


def _mutate_StartCorpusFork(
    payload_cls, root, info, corpus_id, preferred_embedder=None
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:559

    Port of StartCorpusFork.mutate
    """
    # @login_required (graphql_jwt) — inlined because mutate stubs take
    # ``payload_cls`` as their first positional argument, which does not
    # match core.auth's ``(root, info, ...)`` calling convention.
    require_authenticated(info)

    ok = False
    message = ""
    new_corpus = None

    try:
        result = CorpusService.fork(
            info.context.user,
            from_global_id(corpus_id)[1],
            preferred_embedder=preferred_embedder,
        )
        if not result.ok:
            return payload_cls(ok=False, message=result.error, new_corpus=None)
        ok = True
        new_corpus = result.value

    except Exception as e:
        message = f"Error trying to fork corpus with id {corpus_id}: {e}"
        logger.error(message)

    record_event(
        "corpus_forked",
        {
            "env": settings.MODE,
            "user_id": info.context.user.id,
        },
    )

    return payload_cls(ok=ok, message=message, new_corpus=new_corpus)


def m_fork_corpus(
    info: strawberry.Info,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId",
            description="Graphene id of the corpus you want to package for export",
        ),
    ] = strawberry.UNSET,
    preferred_embedder: Annotated[
        str | None,
        strawberry.argument(
            name="preferredEmbedder",
            description="Override the embedder for the forked corpus. If provided and different from the source corpus, the fork will generate new embeddings using this embedder. If not provided, inherits the source corpus's preferred_embedder.",
        ),
    ] = strawberry.UNSET,
) -> StartCorpusFork | None:
    kwargs = strip_unset(
        {"corpus_id": corpus_id, "preferred_embedder": preferred_embedder}
    )
    return _mutate_StartCorpusFork(StartCorpusFork, None, info, **kwargs)


def _mutate_ReEmbedCorpus(payload_cls, root, info, corpus_id, new_embedder):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:700

    Port of ReEmbedCorpus.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    result = CorpusService.re_embed(
        info.context.user, from_global_id(corpus_id)[1], new_embedder
    )
    outstanding = result.value
    if not result.ok:
        message = result.error
    elif outstanding is None:
        message = (
            f"Re-embedding started. The corpus will use '{new_embedder}' once complete."
        )
    elif outstanding:
        message = (
            f"Resuming re-embedding: {outstanding} annotation(s) still need "
            f"'{new_embedder}' embeddings. Large corpora need more than one run."
        )
    else:
        message = "Corpus already uses this embedder. No re-embedding needed."
    return payload_cls(ok=result.ok, message=message)


def m_re_embed_corpus(
    info: strawberry.Info,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="Global ID of the corpus to re-embed"
        ),
    ] = strawberry.UNSET,
    new_embedder: Annotated[
        str,
        strawberry.argument(
            name="newEmbedder",
            description="Fully qualified Python path to the new embedder class (e.g., 'opencontractserver.pipeline.embedders.sent_transformer_microservice.MicroserviceEmbedder')",
        ),
    ] = strawberry.UNSET,
) -> ReEmbedCorpus | None:
    kwargs = strip_unset({"corpus_id": corpus_id, "new_embedder": new_embedder})
    return _mutate_ReEmbedCorpus(ReEmbedCorpus, None, info, **kwargs)


def _mutate_SetCorpusVisibility(payload_cls, root, info, corpus_id, is_public):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:83

    Port of SetCorpusVisibility.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit is applied to an inner ``mutate`` so the calling
    # convention (root, info, ...) and the rate-limit cache group ("mutate")
    # match the graphene original.
    @graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM)
    def mutate(root, info, corpus_id, is_public):
        result = CorpusService.set_visibility_by_id(
            info.context.user, from_global_id(corpus_id)[1], is_public
        )
        return payload_cls(
            ok=result.ok,
            message=result.value if result.ok else result.error,
        )

    return mutate(root, info, corpus_id=corpus_id, is_public=is_public)


def m_set_corpus_visibility(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="corpusId", description="ID of the corpus to change visibility for"
        ),
    ] = strawberry.UNSET,
    is_public: Annotated[
        bool,
        strawberry.argument(
            name="isPublic", description="True to make public, False to make private"
        ),
    ] = strawberry.UNSET,
) -> SetCorpusVisibility | None:
    kwargs = strip_unset({"corpus_id": corpus_id, "is_public": is_public})
    return _mutate_SetCorpusVisibility(SetCorpusVisibility, None, info, **kwargs)


def _mutate_CreateCorpusMutation(payload_cls, root, info, **kwargs):
    """PORT: config.graphql.corpus_mutations.CreateCorpusMutation.mutate

    Port of CreateCorpusMutation.mutate
    """
    # Pre-fill the install-wide default LabelSet when the caller didn't
    # pick one, so corpuses created through the API land with a usable
    # starter palette. We default here (mutation layer) rather than in
    # Corpus.save() to keep direct ORM creates in tests/scripts opt-in.
    if not kwargs.get("label_set"):
        default_labelset = CorpusLabelService.default_set(info.context.user)
        if default_labelset is not None:
            kwargs["label_set"] = to_global_id("LabelSetType", default_labelset.pk)

    # ``super().mutate()`` in the graphene original — the DRF create/update
    # recipe (login gate, WRITE_MEDIUM rate limit, serializer validation,
    # CRUD grant) now lives in ``config.graphql.core.mutations.drf_mutation``.
    result = drf_mutation(
        payload_cls=payload_cls,
        model=Corpus,
        serializer=CorpusSerializer,
        type_name="CorpusType",
        pk_fields=("label_set", "categories"),
        lookup_field="id",
        root=root,
        info=info,
        kwargs=kwargs,
    )

    if result.ok and result.obj_id:
        obj_pk = from_global_id(result.obj_id)[1]
        corpus = Corpus.objects.get(pk=obj_pk)
        # Grant creator full permissions including PERMISSION to manage access
        CorpusService.grant_creator_permissions(info.context.user, corpus)

        # Deterministic structural Readme.CAML so the corpus composes the
        # live intelligence overview by default. The LLM auto-branding agent
        # (queued by the post_save signal) writes its own README when it
        # runs, so only seed the structural default when branding will NOT
        # produce one — otherwise the default would pre-empt the agent (its
        # ``readme_caml_document_id`` guard skips if an article exists). The
        # README agent runs only when branding is eligible AND no icon was
        # uploaded (the signal skips the whole task on an uploaded icon), so
        # mirror that exact condition here. Creator-gated inside the service.
        readme_agent_will_run = (
            corpus_readme_will_be_auto_branded(corpus) and not corpus.icon
        )
        if not readme_agent_will_run:
            CorpusService.ensure_readme_caml_default(info.context.user, corpus)

    return result


def m_create_corpus(
    info: strawberry.Info,
    categories: Annotated[
        list[strawberry.ID | None] | None,
        strawberry.argument(name="categories", description="Category IDs to assign"),
    ] = strawberry.UNSET,
    description: Annotated[
        str | None, strawberry.argument(name="description")
    ] = strawberry.UNSET,
    icon: Annotated[str | None, strawberry.argument(name="icon")] = strawberry.UNSET,
    label_set: Annotated[
        str | None, strawberry.argument(name="labelSet")
    ] = strawberry.UNSET,
    license: Annotated[
        str | None,
        strawberry.argument(
            name="license", description="SPDX license identifier (e.g. CC-BY-4.0)"
        ),
    ] = strawberry.UNSET,
    license_link: Annotated[
        str | None,
        strawberry.argument(
            name="licenseLink",
            description="URL to full license text (required for CUSTOM license)",
        ),
    ] = strawberry.UNSET,
    preferred_embedder: Annotated[
        str | None, strawberry.argument(name="preferredEmbedder")
    ] = strawberry.UNSET,
    preferred_llm: Annotated[
        str | None,
        strawberry.argument(
            name="preferredLlm",
            description="Optional pydantic-ai model spec for this corpus's agents (e.g. 'anthropic:claude-opus-4-6'). When unset, agents fall back to settings.DEFAULT_LLM / settings.OPENAI_MODEL.",
        ),
    ] = strawberry.UNSET,
    slug: Annotated[str | None, strawberry.argument(name="slug")] = strawberry.UNSET,
    title: Annotated[str | None, strawberry.argument(name="title")] = strawberry.UNSET,
) -> CreateCorpusMutation | None:
    kwargs = strip_unset(
        {
            "categories": categories,
            "description": description,
            "icon": icon,
            "label_set": label_set,
            "license": license,
            "license_link": license_link,
            "preferred_embedder": preferred_embedder,
            "preferred_llm": preferred_llm,
            "slug": slug,
            "title": title,
        }
    )
    return _mutate_CreateCorpusMutation(CreateCorpusMutation, None, info, **kwargs)


def _mutate_UpdateCorpusMutation(payload_cls, root, info, **kwargs):
    """PORT: config.graphql.corpus_mutations.UpdateCorpusMutation.mutate

    Port of UpdateCorpusMutation.mutate
    """
    # Issue #437: once a corpus has documents, ``reEmbedCorpus`` changes its embedder.
    if "preferred_embedder" in kwargs:
        embedder_error = CorpusService.embedder_change_error(
            info.context.user,
            from_global_id(kwargs["id"])[1],
            kwargs["preferred_embedder"],
        )
        if embedder_error:
            return payload_cls(ok=False, message=embedder_error)

    # ``super().mutate()`` in the graphene original (see
    # _mutate_CreateCorpusMutation).
    return drf_mutation(
        payload_cls=payload_cls,
        model=Corpus,
        serializer=CorpusSerializer,
        type_name="CorpusType",
        pk_fields=("label_set", "categories"),
        lookup_field="id",
        root=root,
        info=info,
        kwargs=kwargs,
    )


def m_update_corpus(
    info: strawberry.Info,
    categories: Annotated[
        list[strawberry.ID | None] | None,
        strawberry.argument(
            name="categories", description="Category IDs to assign (replaces existing)"
        ),
    ] = strawberry.UNSET,
    corpus_agent_instructions: Annotated[
        str | None, strawberry.argument(name="corpusAgentInstructions")
    ] = strawberry.UNSET,
    description: Annotated[
        str | None, strawberry.argument(name="description")
    ] = strawberry.UNSET,
    document_agent_instructions: Annotated[
        str | None, strawberry.argument(name="documentAgentInstructions")
    ] = strawberry.UNSET,
    icon: Annotated[str | None, strawberry.argument(name="icon")] = strawberry.UNSET,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
    label_set: Annotated[
        str | None, strawberry.argument(name="labelSet")
    ] = strawberry.UNSET,
    license: Annotated[
        str | None,
        strawberry.argument(
            name="license", description="SPDX license identifier (e.g. CC-BY-4.0)"
        ),
    ] = strawberry.UNSET,
    license_link: Annotated[
        str | None,
        strawberry.argument(
            name="licenseLink",
            description="URL to full license text (required for CUSTOM license)",
        ),
    ] = strawberry.UNSET,
    preferred_embedder: Annotated[
        str | None, strawberry.argument(name="preferredEmbedder")
    ] = strawberry.UNSET,
    preferred_llm: Annotated[
        str | None,
        strawberry.argument(
            name="preferredLlm",
            description="Optional pydantic-ai model spec for this corpus's agents (e.g. 'anthropic:claude-opus-4-6'). Pass empty string to clear and fall back to settings.DEFAULT_LLM / settings.OPENAI_MODEL.",
        ),
    ] = strawberry.UNSET,
    slug: Annotated[str | None, strawberry.argument(name="slug")] = strawberry.UNSET,
    title: Annotated[str | None, strawberry.argument(name="title")] = strawberry.UNSET,
) -> UpdateCorpusMutation | None:
    kwargs = strip_unset(
        {
            "categories": categories,
            "corpus_agent_instructions": corpus_agent_instructions,
            "description": description,
            "document_agent_instructions": document_agent_instructions,
            "icon": icon,
            "id": id,
            "label_set": label_set,
            "license": license,
            "license_link": license_link,
            "preferred_embedder": preferred_embedder,
            "preferred_llm": preferred_llm,
            "slug": slug,
            "title": title,
        }
    )
    return _mutate_UpdateCorpusMutation(UpdateCorpusMutation, None, info, **kwargs)


def _mutate_UpdateCorpusDescription(payload_cls, root, info, corpus_id, new_content):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:279

    Port of UpdateCorpusDescription.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    try:
        result = CorpusService.update_description_by_id(
            info.context.user, from_global_id(corpus_id)[1], new_content
        )
        if result.value is None:
            return payload_cls(ok=False, message=result.error, obj=None, version=None)
        corpus, version, is_new = result.value
        return payload_cls(
            ok=True,
            message=(
                f"Corpus description updated successfully. Now at version {version}."
                if is_new
                else "No changes detected. Description remains at current version."
            ),
            obj=corpus,
            version=version,
        )

    except Exception as e:
        logger.error(f"Error updating corpus description: {e}")
        return payload_cls(
            ok=False,
            message=f"Failed to update corpus description: {str(e)}",
            obj=None,
            version=None,
        )


def m_update_corpus_description(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(name="corpusId", description="ID of the corpus to update"),
    ] = strawberry.UNSET,
    new_content: Annotated[
        str,
        strawberry.argument(
            name="newContent",
            description="New markdown content for the corpus description",
        ),
    ] = strawberry.UNSET,
) -> UpdateCorpusDescription | None:
    kwargs = strip_unset({"corpus_id": corpus_id, "new_content": new_content})
    return _mutate_UpdateCorpusDescription(
        UpdateCorpusDescription, None, info, **kwargs
    )


def _mutate_DeleteCorpusMutation(payload_cls, root, info, id):
    """PORT: config.graphql.corpus_mutations.DeleteCorpusMutation.mutate

    Port of DeleteCorpusMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.WRITE_LIGHT)
    def mutate(root, info, id):
        result = CorpusService.delete_corpus_by_id(
            info.context.user, from_global_id(id)[1]
        )
        return payload_cls(
            ok=result.ok,
            message="Success!" if result.ok else result.error,
        )

    return mutate(root, info, id=id)


def m_delete_corpus(
    info: strawberry.Info,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
) -> DeleteCorpusMutation | None:
    kwargs = strip_unset({"id": id})
    return _mutate_DeleteCorpusMutation(DeleteCorpusMutation, None, info, **kwargs)


def _mutate_AddDocumentsToCorpus(payload_cls, root, info, corpus_id, document_ids):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:412

    Port of AddDocumentsToCorpus.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    try:
        doc_pks = [int(from_global_id(doc_id)[1]) for doc_id in document_ids]
    except Exception:
        return payload_cls(message="One or more document ids are invalid", ok=False)
    try:
        result = CorpusDocumentService.add_documents_to_corpus_by_id(
            info.context.user, from_global_id(corpus_id)[1], doc_pks
        )
        return payload_cls(
            message=result.error or f"Successfully added {result.value} document(s)",
            ok=result.ok,
        )

    except Exception as e:
        return payload_cls(message=f"Error on upload: {e}", ok=False)


def m_link_documents_to_corpus(
    info: strawberry.Info,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of corpus to add documents to."
        ),
    ] = strawberry.UNSET,
    document_ids: Annotated[
        list[str | None],
        strawberry.argument(
            name="documentIds", description="List of ids of the docs to add to corpus."
        ),
    ] = strawberry.UNSET,
) -> AddDocumentsToCorpus | None:
    kwargs = strip_unset({"corpus_id": corpus_id, "document_ids": document_ids})
    return _mutate_AddDocumentsToCorpus(AddDocumentsToCorpus, None, info, **kwargs)


def _mutate_RemoveDocumentsFromCorpus(
    payload_cls, root, info, corpus_id, document_ids_to_remove
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:486

    Port of RemoveDocumentsFromCorpus.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    try:
        doc_pks = [int(from_global_id(doc_id)[1]) for doc_id in document_ids_to_remove]
    except Exception:
        return payload_cls(message="One or more document ids are invalid", ok=False)
    try:
        result = CorpusDocumentService.remove_documents_from_corpus_by_id(
            info.context.user, from_global_id(corpus_id)[1], doc_pks
        )
        return payload_cls(
            message=result.error or f"Successfully removed {result.value} document(s)",
            ok=result.ok,
        )

    except Exception as e:
        return payload_cls(message=f"Error on removal: {e}", ok=False)


def m_remove_documents_from_corpus(
    info: strawberry.Info,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of corpus to remove documents from."
        ),
    ] = strawberry.UNSET,
    document_ids_to_remove: Annotated[
        list[str | None],
        strawberry.argument(
            name="documentIdsToRemove",
            description="List of ids of the docs to remove from corpus.",
        ),
    ] = strawberry.UNSET,
) -> RemoveDocumentsFromCorpus | None:
    kwargs = strip_unset(
        {"corpus_id": corpus_id, "document_ids_to_remove": document_ids_to_remove}
    )
    return _mutate_RemoveDocumentsFromCorpus(
        RemoveDocumentsFromCorpus, None, info, **kwargs
    )


def _mutate_CreateCorpusAction(
    payload_cls,
    root,
    info,
    corpus_id: str,
    trigger: str,
    name: str | None = None,
    fieldset_id: str | None = None,
    analyzer_id: str | None = None,
    task_instructions: str | None = None,
    agent_config_id: str | None = None,
    pre_authorized_tools: list | None = None,
    create_agent_inline: bool = False,
    inline_agent_name: str | None = None,
    inline_agent_description: str | None = None,
    inline_agent_instructions: str | None = None,
    inline_agent_tools: list | None = None,
    disabled: bool = False,
    run_on_all_corpuses: bool = False,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:854

    Port of CreateCorpusAction.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    from opencontractserver.agents.models import AgentConfiguration

    try:
        result = CorpusActionService.create_action(
            info.context.user,
            from_global_id(corpus_id)[1],
            trigger=trigger,
            name=name,
            fieldset_pk=from_global_id(fieldset_id)[1] if fieldset_id else None,
            analyzer_pk=from_global_id(analyzer_id)[1] if analyzer_id else None,
            agent_config_pk=(
                from_global_id(agent_config_id)[1] if agent_config_id else None
            ),
            new_agent=(
                NewAgent(
                    name=inline_agent_name or "",
                    instructions=inline_agent_instructions or "",
                    description=inline_agent_description or "",
                    tools=inline_agent_tools or [],
                )
                if create_agent_inline
                else None
            ),
            task_instructions=task_instructions,
            pre_authorized_tools=pre_authorized_tools,
            disabled=disabled,
            run_on_all_corpuses=run_on_all_corpuses,
        )
        done = "Successfully created corpus action"
        if create_agent_inline:
            done += " with inline agent"
        return payload_cls(ok=result.ok, message=result.error or done, obj=result.value)

    except AgentConfiguration.DoesNotExist:
        return payload_cls(
            ok=False,
            message="Agent configuration not found",
            obj=None,
        )

    except Exception as e:
        return payload_cls(
            ok=False, message=f"Failed to create corpus action: {str(e)}", obj=None
        )


def m_create_corpus_action(
    info: strawberry.Info,
    agent_config_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="agentConfigId",
            description="Optional agent configuration for persona/tool defaults. Not required — task_instructions alone is sufficient for agent actions.",
        ),
    ] = strawberry.UNSET,
    analyzer_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(name="analyzerId", description="ID of the analyzer to run"),
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="corpusId", description="ID of the corpus this action is for"
        ),
    ] = strawberry.UNSET,
    create_agent_inline: Annotated[
        bool | None,
        strawberry.argument(
            name="createAgentInline",
            description="Create a new agent inline instead of using existing agent_config_id",
        ),
    ] = strawberry.UNSET,
    disabled: Annotated[
        bool | None,
        strawberry.argument(
            name="disabled", description="Whether the action is disabled"
        ),
    ] = strawberry.UNSET,
    fieldset_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(name="fieldsetId", description="ID of the fieldset to run"),
    ] = strawberry.UNSET,
    inline_agent_description: Annotated[
        str | None,
        strawberry.argument(
            name="inlineAgentDescription",
            description="Description for the new inline agent",
        ),
    ] = strawberry.UNSET,
    inline_agent_instructions: Annotated[
        str | None,
        strawberry.argument(
            name="inlineAgentInstructions",
            description="System instructions for the new inline agent (required if create_agent_inline=True)",
        ),
    ] = strawberry.UNSET,
    inline_agent_name: Annotated[
        str | None,
        strawberry.argument(
            name="inlineAgentName",
            description="Name for the new inline agent (required if create_agent_inline=True)",
        ),
    ] = strawberry.UNSET,
    inline_agent_tools: Annotated[
        list[str | None] | None,
        strawberry.argument(
            name="inlineAgentTools",
            description="Tools available to the new inline agent",
        ),
    ] = strawberry.UNSET,
    name: Annotated[
        str | None,
        strawberry.argument(name="name", description="Name of the action"),
    ] = strawberry.UNSET,
    pre_authorized_tools: Annotated[
        list[str | None] | None,
        strawberry.argument(
            name="preAuthorizedTools",
            description="Tools pre-authorized to run without approval. If empty, uses agent_config tools or trigger-appropriate defaults.",
        ),
    ] = strawberry.UNSET,
    run_on_all_corpuses: Annotated[
        bool | None,
        strawberry.argument(
            name="runOnAllCorpuses",
            description="Whether to run this action on all corpuses",
        ),
    ] = strawberry.UNSET,
    task_instructions: Annotated[
        str | None,
        strawberry.argument(
            name="taskInstructions",
            description="What the agent should do. This is the single required field for agent actions (e.g., 'Read this document and update its description with a one-paragraph summary').",
        ),
    ] = strawberry.UNSET,
    trigger: Annotated[
        str,
        strawberry.argument(
            name="trigger",
            description="When to trigger: add_document, edit_document, new_thread, new_message",
        ),
    ] = strawberry.UNSET,
) -> CreateCorpusAction | None:
    kwargs = strip_unset(
        {
            "agent_config_id": agent_config_id,
            "analyzer_id": analyzer_id,
            "corpus_id": corpus_id,
            "create_agent_inline": create_agent_inline,
            "disabled": disabled,
            "fieldset_id": fieldset_id,
            "inline_agent_description": inline_agent_description,
            "inline_agent_instructions": inline_agent_instructions,
            "inline_agent_name": inline_agent_name,
            "inline_agent_tools": inline_agent_tools,
            "name": name,
            "pre_authorized_tools": pre_authorized_tools,
            "run_on_all_corpuses": run_on_all_corpuses,
            "task_instructions": task_instructions,
            "trigger": trigger,
        }
    )
    return _mutate_CreateCorpusAction(CreateCorpusAction, None, info, **kwargs)


def _mutate_UpdateCorpusAction(
    payload_cls,
    root,
    info,
    id: str,
    name: str | None = None,
    trigger: str | None = None,
    fieldset_id: str | None = None,
    analyzer_id: str | None = None,
    agent_config_id: str | None = None,
    task_instructions: str | None = None,
    pre_authorized_tools: list | None = None,
    disabled: bool | None = None,
    run_on_all_corpuses: bool | None = None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1196

    Port of UpdateCorpusAction.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    from opencontractserver.agents.models import AgentConfiguration

    try:
        result = CorpusActionService.update_action(
            info.context.user,
            from_global_id(id)[1],
            name=name,
            trigger=trigger,
            fieldset_pk=(
                from_global_id(fieldset_id)[1] if fieldset_id is not None else None
            ),
            analyzer_pk=(
                from_global_id(analyzer_id)[1] if analyzer_id is not None else None
            ),
            agent_config_pk=(
                from_global_id(agent_config_id)[1]
                if agent_config_id is not None
                else None
            ),
            task_instructions=task_instructions,
            pre_authorized_tools=pre_authorized_tools,
            disabled=disabled,
            run_on_all_corpuses=run_on_all_corpuses,
        )
        return payload_cls(
            ok=result.ok,
            message=result.error or "Successfully updated corpus action",
            obj=result.value,
        )

    except AgentConfiguration.DoesNotExist:
        return payload_cls(
            ok=False,
            message="Agent configuration not found",
            obj=None,
        )

    except Fieldset.DoesNotExist:
        return payload_cls(
            ok=False,
            message="Fieldset not found",
            obj=None,
        )

    except Analyzer.DoesNotExist:
        return payload_cls(
            ok=False,
            message="Analyzer not found",
            obj=None,
        )

    except Exception as e:
        return payload_cls(
            ok=False, message=f"Failed to update corpus action: {str(e)}", obj=None
        )


def m_update_corpus_action(
    info: strawberry.Info,
    agent_config_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="agentConfigId",
            description="ID of the agent configuration (clears other action types)",
        ),
    ] = strawberry.UNSET,
    analyzer_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="analyzerId",
            description="ID of the analyzer to run (clears other action types)",
        ),
    ] = strawberry.UNSET,
    disabled: Annotated[
        bool | None,
        strawberry.argument(
            name="disabled", description="Whether the action is disabled"
        ),
    ] = strawberry.UNSET,
    fieldset_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="fieldsetId",
            description="ID of the fieldset to run (clears other action types)",
        ),
    ] = strawberry.UNSET,
    id: Annotated[
        strawberry.ID,
        strawberry.argument(name="id", description="ID of the corpus action to update"),
    ] = strawberry.UNSET,
    name: Annotated[
        str | None,
        strawberry.argument(name="name", description="Updated name of the action"),
    ] = strawberry.UNSET,
    pre_authorized_tools: Annotated[
        list[str | None] | None,
        strawberry.argument(
            name="preAuthorizedTools",
            description="Tools pre-authorized to run without approval",
        ),
    ] = strawberry.UNSET,
    run_on_all_corpuses: Annotated[
        bool | None,
        strawberry.argument(
            name="runOnAllCorpuses",
            description="Whether to run this action on all corpuses",
        ),
    ] = strawberry.UNSET,
    task_instructions: Annotated[
        str | None,
        strawberry.argument(
            name="taskInstructions", description="What the agent should do"
        ),
    ] = strawberry.UNSET,
    trigger: Annotated[
        str | None,
        strawberry.argument(
            name="trigger",
            description="Updated trigger (add_document, edit_document, new_thread, new_message)",
        ),
    ] = strawberry.UNSET,
) -> UpdateCorpusAction | None:
    kwargs = strip_unset(
        {
            "agent_config_id": agent_config_id,
            "analyzer_id": analyzer_id,
            "disabled": disabled,
            "fieldset_id": fieldset_id,
            "id": id,
            "name": name,
            "pre_authorized_tools": pre_authorized_tools,
            "run_on_all_corpuses": run_on_all_corpuses,
            "task_instructions": task_instructions,
            "trigger": trigger,
        }
    )
    return _mutate_UpdateCorpusAction(UpdateCorpusAction, None, info, **kwargs)


def m_delete_corpus_action(
    info: strawberry.Info,
    id: Annotated[
        str,
        strawberry.argument(name="id", description="ID of the corpus action to delete"),
    ] = strawberry.UNSET,
) -> DeleteCorpusAction | None:
    require_authenticated(info)
    found = CorpusActionService.for_deletion(info.context.user, from_global_id(id)[1])
    if not found.ok:
        return DeleteCorpusAction(ok=False, message=found.error)
    kwargs = strip_unset({"id": id})
    return drf_deletion(
        payload_cls=DeleteCorpusAction,
        model=CorpusAction,
        lookup_field="id",
        root=None,
        info=info,
        kwargs=kwargs,
    )


def _mutate_RunCorpusAction(
    payload_cls, root, info, corpus_action_id: str, document_id: str
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1389

    Port of RunCorpusAction.mutate
    """
    user, action_pk = info.context.user, from_global_id(corpus_action_id)[1]
    if not CorpusActionService.runs_by_hand(user, action_pk):
        raise PermissionDenied()

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.ADMIN_OPERATION)
    def mutate(root, info, document_id: str):
        result = CorpusActionService.run_action(
            user, action_pk, from_global_id(document_id)[1]
        )
        return payload_cls(
            ok=result.ok,
            message=result.error or "Action queued successfully.",
            obj=result.value,
        )

    return mutate(root, info, document_id=document_id)


def m_run_corpus_action(
    info: strawberry.Info,
    corpus_action_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="corpusActionId", description="ID of the CorpusAction to run"
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="documentId",
            description="ID of the Document to run the action against",
        ),
    ] = strawberry.UNSET,
) -> RunCorpusAction | None:
    kwargs = strip_unset(
        {"corpus_action_id": corpus_action_id, "document_id": document_id}
    )
    return _mutate_RunCorpusAction(RunCorpusAction, None, info, **kwargs)


def _mutate_StartCorpusActionBatchRun(payload_cls, root, info, corpus_action_id: str):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1505

    Port of StartCorpusActionBatchRun.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.WRITE_HEAVY)
    def mutate(root, info, corpus_action_id: str):
        user = info.context.user

        try:
            _, action_pk = from_global_id(corpus_action_id)
            action_id = int(action_pk)
        except (ValueError, TypeError):
            # Malformed Relay global id — same generic error as the not-found
            # branch so it isn't a side channel for enumeration.
            return payload_cls(ok=False, message="Corpus action not found.")

        result = CorpusActionService.batch_run_on_corpus(
            user=user,
            action_id=action_id,
        )
        if not result.ok or result.value is None:
            return payload_cls(ok=False, message=result.error)

        summary = result.value
        if summary.queued_count == 0:
            message = (
                "No eligible documents — every active document in this corpus "
                f"has already been run through this action "
                f"({summary.skipped_already_run_count} skipped)."
            )
        else:
            message = (
                f"Queued {summary.queued_count} document(s) for processing; "
                f"skipped {summary.skipped_already_run_count} already-run."
            )

        return payload_cls(
            ok=True,
            message=message,
            queued_count=summary.queued_count,
            skipped_already_run_count=summary.skipped_already_run_count,
            total_active_documents=summary.total_active_documents,
            executions=summary.executions,
        )

    return mutate(root, info, corpus_action_id=corpus_action_id)


def m_start_corpus_action_batch_run(
    info: strawberry.Info,
    corpus_action_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="corpusActionId",
            description="ID of the agent-based CorpusAction to batch-run",
        ),
    ] = strawberry.UNSET,
) -> StartCorpusActionBatchRun | None:
    kwargs = strip_unset({"corpus_action_id": corpus_action_id})
    return _mutate_StartCorpusActionBatchRun(
        StartCorpusActionBatchRun, None, info, **kwargs
    )


def _mutate_AddTemplateToCorpus(
    payload_cls, root, info, template_id: str, corpus_id: str
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1576

    Port of AddTemplateToCorpus.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    try:
        result = CorpusActionService.add_template(
            info.context.user,
            from_global_id(corpus_id)[1],
            from_global_id(template_id)[1],
        )
        return payload_cls(
            ok=result.ok,
            message=result.error or "Template added to corpus successfully",
            obj=result.value,
        )

    except DatabaseError:
        logger.exception("Database error adding template to corpus")
        return payload_cls(
            ok=False,
            message="Failed to add template. Please try again.",
            obj=None,
        )


def m_add_template_to_corpus(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="corpusId", description="ID of the corpus to add the template to"
        ),
    ] = strawberry.UNSET,
    template_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="templateId", description="ID of the CorpusActionTemplate to clone"
        ),
    ] = strawberry.UNSET,
) -> AddTemplateToCorpus | None:
    kwargs = strip_unset({"corpus_id": corpus_id, "template_id": template_id})
    return _mutate_AddTemplateToCorpus(AddTemplateToCorpus, None, info, **kwargs)


def _mutate_SetupCorpusIntelligence(payload_cls, root, info, corpus_id: str):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1667

    Port of SetupCorpusIntelligence.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.WRITE_HEAVY)
    def mutate(root, info, corpus_id: str):
        from opencontractserver.corpuses.services import (
            CorpusIntelligenceSetupService,
        )

        failure_msg = "Corpus not found or you don't have permission."
        try:
            corpus_pk = int(from_global_id(corpus_id)[1])
        except Exception:
            return payload_cls(ok=False, message=failure_msg, summary=None)

        result = CorpusIntelligenceSetupService.setup(info.context.user, corpus_pk)
        if not result.ok:
            return payload_cls(ok=False, message=result.error, summary=None)
        return payload_cls(
            ok=True,
            message="Collection intelligence setup started.",
            summary=result.value,
        )

    return mutate(root, info, corpus_id=corpus_id)


def m_setup_corpus_intelligence(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(name="corpusId", description="ID of the corpus to set up."),
    ] = strawberry.UNSET,
) -> SetupCorpusIntelligence | None:
    kwargs = strip_unset({"corpus_id": corpus_id})
    return _mutate_SetupCorpusIntelligence(
        SetupCorpusIntelligence, None, info, **kwargs
    )


def _mutate_ToggleCorpusMemory(payload_cls, root, info, corpus_id, enabled):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1721

    Port of ToggleCorpusMemory.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.WRITE_LIGHT)
    def mutate(root, info, corpus_id, enabled):
        result = CorpusMemoryService.switch(
            info.context.user, from_global_id(corpus_id)[1], on=enabled
        )
        corpus = result.value
        if corpus is None:
            return payload_cls(ok=False, message=result.error, corpus=None)
        status = "enabled" if enabled else "disabled"
        return payload_cls(
            ok=True,
            message=f"Agent memory {status} for corpus '{corpus.title}'",
            corpus=corpus,
        )

    return mutate(root, info, corpus_id=corpus_id, enabled=enabled)


def m_toggle_corpus_memory(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="corpusId",
            description="The global ID of the corpus to toggle memory for",
        ),
    ] = strawberry.UNSET,
    enabled: Annotated[
        bool,
        strawberry.argument(
            name="enabled",
            description="Whether to enable (true) or disable (false) memory",
        ),
    ] = strawberry.UNSET,
) -> ToggleCorpusMemory | None:
    kwargs = strip_unset({"corpus_id": corpus_id, "enabled": enabled})
    return _mutate_ToggleCorpusMemory(ToggleCorpusMemory, None, info, **kwargs)


def _mutate_CreateArtifact(
    payload_cls,
    root,
    info,
    corpus_id,
    template,
    title="",
    subtitle="",
    byline="",
    config=None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1778

    Port of CreateArtifact.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM)
    def mutate(
        root, info, corpus_id, template, title="", subtitle="", byline="", config=None
    ):
        import json

        from config.graphql.corpus_queries import _artifact_to_type
        from opencontractserver.constants.artifacts import MAX_ARTIFACT_CONFIG_BYTES
        from opencontractserver.corpuses.services.artifact_service import (
            ArtifactService,
        )

        fail = "Couldn't create artifact (unknown template or no access)."
        try:
            corpus_pk = int(from_global_id(corpus_id)[1])
        except Exception:
            return payload_cls(ok=False, message="Invalid corpus id.", artifact=None)
        if config and len(json.dumps(config)) > MAX_ARTIFACT_CONFIG_BYTES:
            return payload_cls(
                ok=False, message="Config payload too large.", artifact=None
            )
        artifact = ArtifactService.create(
            info.context.user,
            corpus_pk,
            template,
            title=title or "",
            subtitle=subtitle or "",
            byline=byline or "",
            config=config or {},
        )
        if artifact is None:
            return payload_cls(ok=False, message=fail, artifact=None)
        return payload_cls(
            ok=True, message="Artifact created.", artifact=_artifact_to_type(artifact)
        )

    return mutate(
        root,
        info,
        corpus_id=corpus_id,
        template=template,
        title=title,
        subtitle=subtitle,
        byline=byline,
        config=config,
    )


def m_create_artifact(
    info: strawberry.Info,
    byline: Annotated[
        str | None, strawberry.argument(name="byline")
    ] = strawberry.UNSET,
    config: Annotated[
        GenericScalar | None, strawberry.argument(name="config")
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        strawberry.ID, strawberry.argument(name="corpusId")
    ] = strawberry.UNSET,
    subtitle: Annotated[
        str | None, strawberry.argument(name="subtitle")
    ] = strawberry.UNSET,
    template: Annotated[str, strawberry.argument(name="template")] = strawberry.UNSET,
    title: Annotated[str | None, strawberry.argument(name="title")] = strawberry.UNSET,
) -> CreateArtifact | None:
    kwargs = strip_unset(
        {
            "byline": byline,
            "config": config,
            "corpus_id": corpus_id,
            "subtitle": subtitle,
            "template": template,
            "title": title,
        }
    )
    return _mutate_CreateArtifact(CreateArtifact, None, info, **kwargs)


def _mutate_UpdateArtifact(
    payload_cls, root, info, slug, title=None, subtitle=None, byline=None, config=None
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1838

    Port of UpdateArtifact.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM)
    def mutate(root, info, slug, title=None, subtitle=None, byline=None, config=None):
        import json

        from config.graphql.corpus_queries import _artifact_to_type
        from opencontractserver.constants.artifacts import MAX_ARTIFACT_CONFIG_BYTES
        from opencontractserver.corpuses.services.artifact_service import (
            ArtifactService,
        )

        if config and len(json.dumps(config)) > MAX_ARTIFACT_CONFIG_BYTES:
            return payload_cls(
                ok=False, message="Config payload too large.", artifact=None
            )
        artifact = ArtifactService.update_captions(
            info.context.user,
            slug,
            title=title,
            subtitle=subtitle,
            byline=byline,
            config=config,
        )
        if artifact is None:
            return payload_cls(
                ok=False,
                message="Artifact not found or you don't have permission.",
                artifact=None,
            )
        return payload_cls(
            ok=True, message="Artifact updated.", artifact=_artifact_to_type(artifact)
        )

    return mutate(
        root,
        info,
        slug=slug,
        title=title,
        subtitle=subtitle,
        byline=byline,
        config=config,
    )


def m_update_artifact(
    info: strawberry.Info,
    byline: Annotated[
        str | None, strawberry.argument(name="byline")
    ] = strawberry.UNSET,
    config: Annotated[
        GenericScalar | None, strawberry.argument(name="config")
    ] = strawberry.UNSET,
    slug: Annotated[str, strawberry.argument(name="slug")] = strawberry.UNSET,
    subtitle: Annotated[
        str | None, strawberry.argument(name="subtitle")
    ] = strawberry.UNSET,
    title: Annotated[str | None, strawberry.argument(name="title")] = strawberry.UNSET,
) -> UpdateArtifact | None:
    kwargs = strip_unset(
        {
            "byline": byline,
            "config": config,
            "slug": slug,
            "subtitle": subtitle,
            "title": title,
        }
    )
    return _mutate_UpdateArtifact(UpdateArtifact, None, info, **kwargs)


def _mutate_SetArtifactImage(payload_cls, root, info, slug, base64_png):
    """PORT: /home/user/oc-graphene-ref/config/graphql/corpus_mutations.py:1894

    Port of SetArtifactImage.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_StartCorpusFork.
    require_authenticated(info)

    # @graphql_ratelimit on an inner ``mutate`` — see _mutate_SetCorpusVisibility.
    @graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM)
    def mutate(root, info, slug, base64_png):
        import base64

        from opencontractserver.constants.artifacts import (
            MAX_ARTIFACT_IMAGE_BASE64_BYTES,
        )
        from opencontractserver.corpuses.services.artifact_service import (
            ArtifactService,
        )

        # Reject oversized payloads before the decode allocates them in memory.
        if len(base64_png) > MAX_ARTIFACT_IMAGE_BASE64_BYTES:
            return payload_cls(ok=False, message="Image too large.", image_url=None)
        raw = base64_png.split(",", 1)[-1] if "," in base64_png else base64_png
        try:
            data = base64.b64decode(raw)
        except Exception:
            return payload_cls(ok=False, message="Bad image data.", image_url=None)
        # PNG-format validation lives in ArtifactService.set_image (single home
        # for image handling, per its docstring) so any future caller — not
        # just this mutation — is protected.
        try:
            artifact = ArtifactService.set_image(info.context.user, slug, data)
        except ValueError as exc:
            return payload_cls(ok=False, message=str(exc), image_url=None)
        if artifact is None:
            return payload_cls(
                ok=False, message="Artifact not found or not yours.", image_url=None
            )
        return payload_cls(
            ok=True, message="Image saved.", image_url=artifact.image.url
        )

    return mutate(root, info, slug=slug, base64_png=base64_png)


def m_set_artifact_image(
    info: strawberry.Info,
    base64_png: Annotated[
        str,
        strawberry.argument(
            name="base64Png", description="data-URL or raw base64 PNG bytes."
        ),
    ] = strawberry.UNSET,
    slug: Annotated[str, strawberry.argument(name="slug")] = strawberry.UNSET,
) -> SetArtifactImage | None:
    kwargs = strip_unset({"base64_png": base64_png, "slug": slug})
    return _mutate_SetArtifactImage(SetArtifactImage, None, info, **kwargs)


MUTATION_FIELDS = {
    "fork_corpus": strawberry.field(
        resolver=m_fork_corpus,
        name="forkCorpus",
        extensions=[RateLimited("WRITE_HEAVY")],
    ),
    "re_embed_corpus": strawberry.field(
        resolver=m_re_embed_corpus,
        name="reEmbedCorpus",
        description="Re-embed all annotations in a corpus with a different embedder (Issue #437).\n\nThis is the controlled migration path for changing a corpus's embedder\nafter documents have been added. It:\n1. Validates the new embedder exists in the registry\n2. Locks the corpus (backend_lock=True)\n3. Queues a background task that updates preferred_embedder and\n   generates new embeddings for all annotations\n4. The corpus unlocks automatically when re-embedding completes\n\nOnly the corpus creator can trigger re-embedding.",
        extensions=[RateLimited("WRITE_HEAVY")],
    ),
    "set_corpus_visibility": strawberry.field(
        resolver=m_set_corpus_visibility,
        name="setCorpusVisibility",
        description="Set corpus visibility (public/private).\n\nRequires one of:\n- User is the corpus creator (owner), OR\n- User has PERMISSION permission on the corpus\n\nSuperusers need the same.\n\nSecurity notes:\n- Permission check prevents users from escalating access\n- Uses existing make_corpus_public_task for cascading public visibility\n- Making private also closes the documents, extracts and analyses in the corpus",
    ),
    "create_corpus": strawberry.field(resolver=m_create_corpus, name="createCorpus"),
    "update_corpus": strawberry.field(resolver=m_update_corpus, name="updateCorpus"),
    "update_corpus_description": strawberry.field(
        resolver=m_update_corpus_description,
        name="updateCorpusDescription",
        description="Mutation to update a corpus's markdown description, creating a new version in the process.\nOnly the corpus creator can update the description.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "delete_corpus": strawberry.field(resolver=m_delete_corpus, name="deleteCorpus"),
    "link_documents_to_corpus": strawberry.field(
        resolver=m_link_documents_to_corpus,
        name="linkDocumentsToCorpus",
        description="Add existing documents to a corpus.\n\nDelegates to CorpusDocumentService.add_documents_to_corpus() for:\n- Permission checking (corpus UPDATE permission)\n- Document validation (user owns or public)\n- Dual-system update (DocumentPath + corpus.add_document)",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "remove_documents_from_corpus": strawberry.field(
        resolver=m_remove_documents_from_corpus,
        name="removeDocumentsFromCorpus",
        description="Remove documents from a corpus (soft-delete).\n\nDelegates to CorpusDocumentService.remove_documents_from_corpus() for:\n- Permission checking (corpus DELETE permission)\n- Soft-delete via DocumentPath (creates is_deleted=True record)\n- Audit trail",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "create_corpus_action": strawberry.field(
        resolver=m_create_corpus_action,
        name="createCorpusAction",
        description="Create a new CorpusAction that will be triggered when events occur in a corpus.\n\nAction types:\n- **Fieldset**: Run data extraction (fieldset_id)\n- **Analyzer**: Run classification/annotation (analyzer_id)\n- **Agent**: Execute an AI agent task. Provide task_instructions describing what the\n  agent should do. Optionally link an agent_config_id for custom persona/tool defaults,\n  or use create_agent_inline=True for thread/message moderation.\n- **Lightweight agent**: Just provide task_instructions (no agent_config needed).\n  The system auto-selects tools based on the trigger type.\n\nRequires CRUD permission on the corpus.",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "update_corpus_action": strawberry.field(
        resolver=m_update_corpus_action,
        name="updateCorpusAction",
        description="Update an existing CorpusAction.\nAllows updating name, trigger, action type (fieldset/analyzer/agent), disabled state,\nand agent-specific settings.\nRequires the user to be the creator of the action.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "delete_corpus_action": strawberry.field(
        resolver=m_delete_corpus_action,
        name="deleteCorpusAction",
        description="Mutation to delete a CorpusAction.\nTakes UPDATE on its corpus. One that runs on all corpuses also takes a superuser.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "run_corpus_action": strawberry.field(
        resolver=m_run_corpus_action,
        name="runCorpusAction",
        description="Manually trigger a specific agent-based corpus action on a document.\n\nSuperuser-only. Creates a CorpusActionExecution record and dispatches\nthe run_agent_corpus_action Celery task.",
    ),
    "start_corpus_action_batch_run": strawberry.field(
        resolver=m_start_corpus_action_batch_run,
        name="startCorpusActionBatchRun",
        description="Run an agent-based corpus action against every eligible document in the corpus.",
    ),
    "add_template_to_corpus": strawberry.field(
        resolver=m_add_template_to_corpus,
        name="addTemplateToCorpus",
        description="Add an action template to a corpus by cloning it into a CorpusAction.\n\nThis is the core of the Action Library feature: users browse available\ntemplates and opt-in per corpus. Once cloned, the action is a regular\nCorpusAction that can be edited/toggled/deleted like any other.\n\nPrevents duplicates: the same template cannot be added twice to the same\ncorpus (checked via source_template FK).\n\nRequires the user to be the corpus creator or have CRUD permission.",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "setup_corpus_intelligence": strawberry.field(
        resolver=m_setup_corpus_intelligence,
        name="setupCorpusIntelligence",
        description="One-click collection-intelligence setup.\n\nComposes the default enrichment bundle in a single idempotent call:\ninstalls the reference-enrichment analyzer as an ``add_document`` action\nand starts the first weave (deterministic), then clones the description +\nsummary action templates and batch-runs each over every document already\nin the corpus (LLM). Safe to repeat — every step skips work that already\nexists. Requires CRUD permission on the corpus — the tier\nAddTemplateToCorpus and CreateCorpusAction gate the identical writes at.",
    ),
    "toggle_corpus_memory": strawberry.field(
        resolver=m_toggle_corpus_memory,
        name="toggleCorpusMemory",
        description="Toggle the agent memory system on/off for a corpus.\n\nWhen enabled, each user's agent keeps private notes distilled from that\nuser's own conversations with the corpus. Only that user and\ntheir agent read them. The corpus also has a shared memory, which\neveryone who can read the corpus sees in its Memory tab. A conversation is\nnever distilled into it: people with write access add to it on purpose.\n\nRequires CRUD permission on the corpus.",
    ),
    "create_artifact": strawberry.field(
        resolver=m_create_artifact,
        name="createArtifact",
        description="Create a shareable poster (Artifact) of a corpus from a template.\n\nREAD-gated on the corpus (you can make a poster of any collection you can\nsee): its ``/a/<slug>`` link is shareable to anyone who can read the\nsource corpus (corpus-as-gate ONLY — there is no per-artifact visibility\noverride), and its data still only renders to viewers who can read the\ncorpus. ``template`` is validated against the service's registry.",
    ),
    "update_artifact": strawberry.field(
        resolver=m_update_artifact,
        name="updateArtifact",
        description="Edit an artifact's configurable captions — creator only.",
    ),
    "set_artifact_image": strawberry.field(
        resolver=m_set_artifact_image,
        name="setArtifactImage",
        description="Persist the rendered poster PNG so ``/a/<slug>`` has a stable og:image.\n\nThe poster is an SVG rendered client-side; the editor rasterises it and\nuploads the bytes here on save. (A production deploy can swap in a headless\nserver render behind the same field without changing the contract.)\nCreator-only.",
    ),
}
