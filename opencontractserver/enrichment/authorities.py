"""Bootstrap "authority corpora" — statute / regulation reference targets.

An authority corpus holds one text document per statute section (e.g. DGCL
§ 145). Each document carries its canonical key in ``Document.custom_meta``
(``{"canonical_key": "dgcl:145", "authority": "dgcl"}``) so the cross-corpus
resolution pass can upgrade EXTERNAL law references (emitted by the
enrichment engine with the same canonical keys) into RESOLVED links that
point at a concrete document in another corpus.

Document creation is delegated to the existing text-import tool
(``create_or_update_text_document`` -> ``Corpus.import_content``), so
authority documents get real versioning, paths, and permissions like any
other corpus document.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, OuterRef, Q, Subquery, When

from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.corpus_documents import CorpusDocumentService
from opencontractserver.corpuses.services.paths import CorpusPathService
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.documents.models import Document
from opencontractserver.documents.services.versions import DocumentVersionService
from opencontractserver.documents.versioning import matches_stored_or_original_content
from opencontractserver.enrichment import constants as C
from opencontractserver.enrichment.authority_sources import (
    AuthoritySourceRecord,
    SourceRelationship,
)
from opencontractserver.shared.QuerySets import is_live
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.corpuses import active_paths
from opencontractserver.shared.services.authorization.roles import is_authority_admin
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.files import read_field_file_text

logger = logging.getLogger(__name__)
User = get_user_model()

# Subsection canonical keys fall back to their root section: the authority
# corpus stores one document per *section* (dgcl:122, cfr-40:261.4), while
# citations may be subsection-precise (dgcl:122(17), cfr-40:261.4(a)). The root
# is the key with trailing parenthetical SUBSECTION groups stripped. Dotted /
# hyphenated SECTION numbers (cfr-40:261.4, usc-15:80a-1, cfr-17:240.10b-5,
# sec-rule:10b-5) are WHOLE sections and must be preserved intact — the old
# "digits + optional letter" root pattern wrongly truncated them at the first
# "." or "-".
_SUBSECTION_SUFFIX_RE = re.compile(r"(?:\([0-9a-zA-Z]+\))+$")


@dataclass
class AuthoritySection:
    """One statute section destined to become an authority document."""

    key: str  # canonical key, e.g. "dgcl:145"
    heading: str  # document title, e.g. "DGCL § 145 — Indemnification"
    text: str  # full section text
    source_url: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    relationships: tuple[SourceRelationship, ...] = ()
    metadata_defaults: Mapping[str, object] = field(default_factory=dict)


def parse_section_spec(
    spec: Mapping, *, label: str = "spec"
) -> tuple[list[AuthoritySection], list[str] | None]:
    """Validate a parsed section-spec mapping into ``AuthoritySection`` objects.

    The single section-spec contract, shared by the ``bootstrap_authority`` and
    ``load_authority_pack`` management commands so a standalone spec and a pack
    spec are held to exactly the same schema. Raises ``ValueError`` on any
    violation (callers wrap it into a ``CommandError``); ``label`` prefixes the
    message so a multi-spec pack run names the offending file. Returns
    ``(sections, aliases)``.
    """
    raw_sections = spec.get("sections")
    if not isinstance(raw_sections, list) or not raw_sections:
        raise ValueError(f"{label}: must contain a non-empty 'sections' list.")

    sections: list[AuthoritySection] = []
    seen_keys: set[str] = set()
    for i, sec in enumerate(raw_sections):
        if not isinstance(sec, dict) or not all(
            isinstance(sec.get(f), str) and sec[f].strip()
            for f in ("key", "heading", "text")
        ):
            raise ValueError(
                f"{label}: sections[{i}] must have non-empty 'key', 'heading' "
                "and 'text' (optional 'source_url')."
            )
        key = sec["key"].strip()
        if key in seen_keys:
            raise ValueError(f"{label}: duplicate section key {key!r}.")
        seen_keys.add(key)
        source_url = sec.get("source_url")
        if source_url is not None and (
            not isinstance(source_url, str)
            or not source_url.startswith(("https://", "http://"))
        ):
            raise ValueError(
                f"{label}: sections[{i}].source_url must be an HTTP(S) URL."
            )
        raw_metadata = sec.get("metadata", {})
        if not isinstance(raw_metadata, dict):
            raise ValueError(f"{label}: sections[{i}].metadata must be an object.")
        raw_relationships = sec.get("relationships", [])
        if not isinstance(raw_relationships, list):
            raise ValueError(f"{label}: sections[{i}].relationships must be a list.")
        try:
            relationships = tuple(
                SourceRelationship(
                    target_key=relationship["target_key"],
                    relationship_type=relationship["relationship_type"],
                    verified=relationship.get("verified", False),
                    metadata=relationship.get("metadata", {}),
                )
                for relationship in raw_relationships
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"{label}: sections[{i}] has an invalid relationship: {exc}"
            ) from exc
        sections.append(
            AuthoritySection(
                key=key,
                heading=sec["heading"].strip(),
                text=sec["text"],
                source_url=source_url,
                metadata=raw_metadata,
                relationships=relationships,
            )
        )

    # ``aliases`` flows untouched into ``custom_meta.authority_aliases``, which
    # ``authority_alias_registry`` iterates as ``for alias in aliases or []``. A
    # bare string there is truthy, so ``or []`` is skipped and Python iterates it
    # character-by-character — registering 'C','P','E' as separate alias keys
    # from "CPE" and corrupting the alias map. Reject any non-list-of-strings
    # here so a malformed spec fails loudly instead of silently corrupting state.
    raw_aliases = spec.get("aliases")
    if raw_aliases is not None and not (
        isinstance(raw_aliases, list) and all(isinstance(a, str) for a in raw_aliases)
    ):
        raise ValueError(
            f"{label}: 'aliases' must be a list of strings, got "
            f"{type(raw_aliases).__name__!r}."
        )
    return sections, raw_aliases


def read_section_spec(
    path, *, label: str | None = None
) -> tuple[list[AuthoritySection], list[str] | None]:
    """Read a JSON section-spec file and validate it via :func:`parse_section_spec`.

    Raises ``ValueError`` on an unreadable/invalid-JSON file or a schema
    violation, so both authority-bootstrap commands share one read-and-validate
    path. ``label`` defaults to the file path.
    """
    path = Path(path)
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read spec {path}: {exc}") from exc
    return parse_section_spec(spec, label=label or str(path))


def candidate_keys(canonical_key: str) -> list[str]:
    """Keys to try when resolving a citation.

    Order: the exact key first; then — if the key contains an underscore —
    the same key with every ``_`` replaced by ``-``. Real canonical keys use
    hyphens exclusively in their namespace prefix (``exchange-act:16``,
    ``sec-rule:144``) and never an underscore, but an LLM occasionally emits
    an underscore-separated variant anyway, pattern-matching Python-identifier
    conventions instead of the real hyphenated key grammar — so we try the
    normalized form as a fallback rather than silently returning nothing.
    Finally, the section-root fallback (trailing parenthetical subsection
    groups stripped) is applied to BOTH the exact key and the
    normalized-underscore variant, so a subsection citation with an
    underscore typo still rolls up to its section root. Order is preserved
    (exact key first) and no duplicate entries are returned.
    """
    keys = [canonical_key]
    normalized = canonical_key.replace("_", "-")
    if normalized != canonical_key:
        keys.append(normalized)

    for base in (canonical_key, normalized):
        root = _SUBSECTION_SUFFIX_RE.sub("", base)
        if root and root != base and root not in keys:
            keys.append(root)

    return keys


def namespace_classification_cache(prefixes) -> dict[str, tuple]:
    """Prefetch ``{prefix: (jurisdiction, authority_type)}`` from AuthorityNamespace.

    One query for a whole batch — pass the result to
    :func:`classify_canonical_key` as ``namespace_cache`` so a batch writer
    resolves the namespace tier once instead of per row (no N+1).
    """
    from opencontractserver.annotations.models import AuthorityNamespace

    return {
        p: (j, t)
        for p, j, t in AuthorityNamespace.objects.filter(
            prefix__in=set(prefixes)
        ).values_list("prefix", "jurisdiction", "authority_type")
    }


def classify_canonical_key(
    canonical_key: str | None,
    jurisdiction: str | None = None,
    authority_type: str | None = None,
    *,
    namespace_cache: dict[str, tuple] | None = None,
) -> tuple:
    """Resolve ``(jurisdiction, authority_type)`` for a canonical key.

    The single classification ladder used at BOTH read time (``discover()``)
    and persist time (``EnrichmentWriter``), so a stored ``CorpusReference``
    carries exactly the taxonomy the inventory reports. Precedence:

    1. values already on the candidate (passed in) — the detector knows best;
    2. the ``AuthorityNamespace`` registry row for the key's prefix;
    3. the static ``classify_prefix`` shape rules
       (``usc-NN`` / ``cfr-NN`` / ``fedreg`` / ``act`` / ``publ`` / ``stat`` / …).

    ``namespace_cache`` (``{prefix: (jur, typ)}`` from
    :func:`namespace_classification_cache`) skips the per-row AuthorityNamespace
    query; omit it for a single lookup.
    """
    if jurisdiction is not None and authority_type is not None:
        return (jurisdiction, authority_type)
    prefix = canonical_key.split(":", 1)[0] if canonical_key else ""
    ns_jur = ns_typ = None
    if prefix:
        if namespace_cache is not None:
            ns_jur, ns_typ = namespace_cache.get(prefix, (None, None))
        else:
            ns_jur, ns_typ = namespace_classification_cache([prefix]).get(
                prefix, (None, None)
            )
        if ns_jur is None and ns_typ is None:
            ns_jur, ns_typ = C.classify_prefix(prefix)
    return (jurisdiction or ns_jur, authority_type or ns_typ)


def authority_alias_registry(user=None) -> dict[str, str]:
    """Build the authority alias -> canonical-prefix map for extraction.

    Static defaults (``constants.AUTHORITY_PREFIX``) merged with aliases
    declared by authority corpora: the bootstrapper stamps each section
    document with ``custom_meta.authority_aliases``, so adding a body of law
    is a bootstrap call, not a code change. DB-declared aliases override
    static entries on collision. When ``user`` is given, only aliases on
    documents visible to that user are included.
    """
    from opencontractserver.annotations.models import AuthorityNamespace

    mapping: dict[str, str] = dict(C.AUTHORITY_PREFIX)

    # Namespace registry (Phase 0): global namespaces always; corpus-linked
    # namespaces only when their corpus is visible to ``user``. Fail closed —
    # without a user, contribute only global namespaces (no private leak).
    ns_qs = AuthorityNamespace.objects.all()
    if user is None:
        ns_qs = ns_qs.filter(is_global=True)
    else:
        ns_qs = ns_qs.filter(
            Q(is_global=True)
            | Q(authority_corpus__in=BaseService.filter_visible(Corpus, user))
        )
    for ns_prefix, aliases in ns_qs.values_list("prefix", "aliases"):
        for alias in aliases or []:
            if isinstance(alias, str) and alias.strip():
                mapping[alias.strip().lower()] = ns_prefix

    # Legacy per-document alias source (authority corpora stamp custom_meta).
    # Fail closed: without a user contribute only the static + global rows.
    qs = (
        Document.objects.none()
        if user is None
        else BaseService.filter_visible(Document, user)
    )
    rows = qs.filter(custom_meta__has_key="authority_aliases").values_list(
        "custom_meta", flat=True
    )
    for meta in rows:
        meta = meta or {}
        prefix = meta.get("authority")
        if not prefix:
            continue
        for alias in meta.get("authority_aliases") or []:
            if isinstance(alias, str) and alias.strip():
                mapping[alias.strip().lower()] = prefix
    return mapping


def _order_of_preference(user, key: str) -> tuple[Case, Subquery, str]:
    """An order for documents that puts first what best stands for ``key``.

    ``custom_meta`` is open to anyone who can edit a document, so a match alone
    doesn't say whose text it is. In order of preference: a document in the
    corpus that the namespace registry binds to the key's prefix, one that
    ``user`` created, then any other. Within each, the oldest, by its first
    version: a new one would otherwise make way for the next document. A
    document in a fork is not counted as the user's own, because it is a private
    copy of a text that others may be able to open at its source.
    """
    from opencontractserver.annotations.models import AuthorityNamespace

    registered = AuthorityNamespace.objects.filter(
        prefix=key.split(":", 1)[0], authority_corpus__isnull=False
    ).values("authority_corpus")
    versions = Document.objects.filter(version_tree_id=OuterRef("version_tree_id"))
    return (
        Case(
            When(path_records__corpus__in=registered, then=0),
            When(
                creator_id=getattr(user, "pk", None),
                path_records__corpus__parent=None,
                then=1,
            ),
            default=2,
        ),
        Subquery(versions.order_by("id").values("id")[:1]),
        "id",
    )


def _preferred_authority_document(user, key: str, **meta: str) -> Document | None:
    """The document ``user`` can see that best stands for ``key``."""
    return (
        BaseService.filter_visible(Document, user)
        .filter(
            # Version-ups create a new Document row; only the current
            # (non-superseded) version has a live path record.
            is_live("path_records__"),
            **{f"custom_meta__{name}": value for name, value in meta.items()},
        )
        .order_by(*_order_of_preference(user, key))
        .first()
    )


def find_authority_target(canonical_key: str, user) -> Document | None:
    """Find the authority document for a canonical key, visible to ``user``.

    Falls back from subsection keys (``dgcl:122(17)``) to the root section
    (``dgcl:122``).  Also follows ``AuthorityKeyEquivalence`` rows so that
    an act-section citation (``exchange-act:10(b)``) resolves to the USC
    document materialised under the equivalent USC key (``usc-15:78j``).

    Returns ``None`` when no visible authority document carries any of the
    candidate keys.
    """
    from opencontractserver.annotations.models import AuthorityKeyEquivalence

    # Start with direct candidates (exact + section root).
    keys: list[str] = list(candidate_keys(canonical_key))

    # Hop across namespaces via the equivalence table (act-section <-> USC).
    # NOTE: This is a single-pass (non-recursive) hop, sufficient for the
    # hub-and-spoke seed (act-section → USC). Transitive chains (A→B→C) would
    # require iterating until the key set stabilises.
    # Query both directions (from_key and to_key) in one round-trip. Membership
    # is tested against the *original* candidate set (snapshot here) so that the
    # "other" side is unambiguous even when both ends of an equivalence row
    # happen to be present, and we skip re-adding a side already covered.
    original_keys: set[str] = set(keys)
    equivs = AuthorityKeyEquivalence.objects.filter(
        Q(from_key__in=keys) | Q(to_key__in=keys)
    )
    for equiv in equivs:
        # Follow whichever side is NOT already among the original keys.
        other = equiv.to_key if equiv.from_key in original_keys else equiv.from_key
        if other in original_keys:
            continue
        keys.extend(candidate_keys(other))

    # Prefix rewrite-rule fallback (Phase 4): extend the candidate set with
    # mechanical rewrites (e.g. irc:N -> usc-26:N), tried AFTER explicit
    # equivalence hops so a per-key row always wins. Snapshot ``keys`` first so
    # we rewrite the originals, not keys we just appended.
    from opencontractserver.enrichment.data import mappings as _enrichment_mappings

    for key in list(keys):
        for rewritten in _enrichment_mappings.apply_rewrite_rules(key):
            keys.extend(candidate_keys(rewritten))

    # Deduplicate preserving insertion order.
    seen: set[str] = set()
    deduped: list[str] = []
    for k in keys:
        if k not in seen:
            seen.add(k)
            deduped.append(k)

    for key in deduped:
        doc = _preferred_authority_document(user, key, canonical_key=key)
        if doc is not None:
            return doc

    # Whole-act fallback. A bare authority key with no section (e.g.
    # ``exchange-act``, emitted by the popular-name grammar for "the Exchange
    # Act") references the WHOLE body of law. Authority corpora hold one
    # document per section and no section-less "whole act" document, so resolve
    # such a citation to a representative section — the preferred current
    # document carrying that authority — so a whole-act citation links into the
    # existing corpus instead of stranding as a wanted/unsupported frontier
    # entry. Scoped to colon-less keys: a section-precise citation we don't hold
    # (e.g. ``dgcl:999``) must stay genuinely unresolved, never silently
    # resolving to a different section of the same body.
    if ":" not in canonical_key:
        return _preferred_authority_document(
            user, canonical_key, authority=canonical_key
        )
    return None


def bootstrap_authority_corpus(
    *,
    creator_id: int,
    corpus_title: str,
    sections: Sequence[AuthoritySection | AuthoritySourceRecord],
    aliases: list[str] | None = None,
    corpus_id: int | None = None,
    corpus_slug: str | None = None,
    corpus_description: str | None = None,
    pack_origin: str | None = None,
    relationship_origin: str | None = None,
    make_public: bool = False,
    relink: bool = True,
    relink_async: bool = False,
) -> dict:
    """Production entry point: bootstrap an authority, then converge filings.

    Wraps :class:`AuthorityCorpusBootstrapper` with the two behaviours every
    real backfill wants (and tests usually don't):

    * ``make_public`` — publish the corpus and its documents, so the authority
      resolves citations for *every* user. That takes the same rights of the
      creator as ``CorpusService.set_visibility``. Without them this raises
      ``PermissionDenied`` before it writes a document. If they are lost while
      it writes, the corpus stays private;
    * ``relink`` (default on) — reactive re-link: immediately upgrade
      EXTERNAL references in every corpus citing the bootstrapped keys,
      each under its own creator's visibility.

    When ``relink_async`` is set, the relink sweep is enqueued as a Celery
    task and ``result["relink"]`` carries ``{"queued": True, "task_id": ...}``
    instead of the inline summary — the async agent-tool path uses this so a
    large authority set doesn't hold its thread-pool slot for minutes. The
    management command keeps the inline path (``relink_async=False``).

    The agent tool and the ``bootstrap_authority`` management command both
    route through here so the workflow exists exactly once.
    """
    from opencontractserver.enrichment.services import EnrichmentService

    result = AuthorityCorpusBootstrapper().bootstrap(
        creator_id=creator_id,
        corpus_title=corpus_title,
        sections=sections,
        corpus_id=corpus_id,
        corpus_slug=corpus_slug,
        corpus_description=corpus_description,
        pack_origin=pack_origin,
        relationship_origin=relationship_origin,
        aliases=aliases,
        make_public=make_public,
    )
    if make_public:
        CorpusVisibilityService.publish_documents(result["corpus_id"], creator_id)
        result["made_public"] = True
    if relink:
        keys = [sec.key for sec in sections]
        if relink_async:
            from opencontractserver.tasks.corpus_tasks import (
                relink_corpora_for_keys_task,
            )

            async_result = relink_corpora_for_keys_task.delay(keys)
            result["relink"] = {"queued": True, "task_id": async_result.id}
        else:
            result["relink"] = EnrichmentService().relink_corpora_for_keys(keys)
    return result


class AuthorityCorpusBootstrapper:
    """Create or refresh an authority corpus from a section spec."""

    def bootstrap(
        self,
        *,
        creator_id: int,
        corpus_title: str,
        sections: Sequence[AuthoritySection | AuthoritySourceRecord],
        corpus_id: int | None = None,
        corpus_slug: str | None = None,
        corpus_description: str | None = None,
        pack_origin: str | None = None,
        relationship_origin: str | None = None,
        aliases: list[str] | None = None,
        make_public: bool = False,
    ) -> dict:
        """Idempotently materialise ``sections`` as keyed documents.

        Unchanged sections are skipped; changed text version-ups the existing
        document at the same path (title-derived). A section that has changed and is
        not the creator's to replace stays as it is, and ``refused_keys`` of the
        summary dict that this returns has its key.
        With ``make_public`` it refuses a creator who may not publish the corpus.
        """
        # Local import: the tool module imports services that import models —
        # keep the engine importable without dragging the whole tool package.
        from opencontractserver.llms.tools.core_tools.text_document_import import (
            create_or_update_text_document,
        )

        user = User.objects.get(pk=creator_id)
        if corpus_id is not None:
            # A corpus that is missing, hidden or not the user's to change
            # raises the same ``Corpus.DoesNotExist``.
            corpus = BaseService.get_or_none(
                Corpus, corpus_id, user, PermissionTypes.UPDATE
            )
            if corpus is None:
                raise Corpus.DoesNotExist
            corpus_created = False
        elif corpus_slug is not None:
            corpus, corpus_created = Corpus.objects.get_or_create(
                slug=corpus_slug,
                creator=user,
                defaults={
                    "title": corpus_title,
                    "description": corpus_description or "",
                },
            )
        else:
            corpus, corpus_created = Corpus.objects.get_or_create(
                title=corpus_title, creator=user
            )
        if corpus_id is None and BaseService.require_permission(
            corpus, user, PermissionTypes.UPDATE
        ):
            raise Corpus.DoesNotExist
        if make_public and not corpus.is_public:
            CorpusVisibilityService.check_publisher(corpus, creator_id)

        created = updated = skipped = restamped = metadata_updated = 0
        document_ids: list[int] = []
        refused_keys: list[str] = []
        # Of documents that the user may not replace, whether or not the section changed.
        kept_keys: set[str] = set()
        relationship_batches: dict[str, list[SourceRelationship]] = {}
        managed_relationship_origin = relationship_origin or pack_origin or "provider"
        relationships_are_baseline = (
            pack_origin is not None and relationship_origin is None
        )
        for sec in sections:
            relationship_batches.setdefault(sec.key, []).extend(sec.relationships)
            if isinstance(sec, AuthoritySourceRecord):
                status, document_id = self._import_source_record(
                    user=user,
                    corpus=corpus,
                    record=sec,
                    aliases=aliases,
                    pack_origin=pack_origin,
                )
                if status == "created":
                    created += 1
                elif status == "updated":
                    updated += 1
                elif status == "metadata_updated":
                    metadata_updated += 1
                elif status == "refused":
                    refused_keys.append(sec.key)
                else:
                    skipped += 1
                if status in ("refused", "kept"):
                    kept_keys.add(sec.key)
                document_ids.append(document_id)
                continue

            # Match by key, falling back to title: a concurrent full-row save
            # from the document-processing pipeline can clobber a freshly
            # stamped custom_meta (lost update), so a re-run must recognise
            # the document by title and restamp rather than re-import it. Any
            # document can have that title, so it has to be the user's to replace.
            existing, replaceable = self._find_by_key(user, corpus, sec.key)
            if existing is None:
                existing = self._find_by_title(user, corpus, sec.heading)
                replaceable = existing is not None
            if existing is not None:
                if not replaceable:
                    kept_keys.add(sec.key)
                try:
                    current = read_field_file_text(existing.txt_extract_file)
                except (OSError, ValueError, AttributeError):
                    # Unreadable (missing file / no file associated / decode
                    # error) -> treat as needs-rewrite below. Narrow on purpose
                    # so genuine bugs surface instead of being swallowed.
                    current = None
                if current == sec.text:
                    meta = existing.custom_meta or {}
                    if (
                        existing.title == sec.heading
                        and meta == self._stamped_metadata(meta, sec, aliases)
                    ):
                        skipped += 1
                        document_ids.append(existing.id)
                        continue
                    if replaceable:
                        self._stamp_key(existing.id, sec, aliases)
                        restamped += 1
                        document_ids.append(existing.id)
                        continue
                if not replaceable:
                    self._refuse(user, existing, sec.key)
                    refused_keys.append(sec.key)
                    document_ids.append(existing.id)
                    continue

            # Route the write at the EXISTING document when we have one, by
            # passing its path. ``create_or_update_text_document`` derives a path
            # from the title and what the user can replace, so if a section's
            # heading changes while its key does not, or someone else imported it
            # last, the content lands at a NEW path and leaves the previous
            # document current. Both then carry the same
            # ``custom_meta.canonical_key``, and ``find_authority_target`` takes
            # the oldest within a corpus — so
            # the SUPERSEDED document wins and every citation to that key
            # silently resolves to stale text. Observed on a real pack rebuild:
            # 21 of 21 USML categories reported "created" rather than "updated"
            # and kept serving their previous bodies. Version up instead, then
            # rename the new version to the new heading.
            description = f"Authority text for {sec.key}" + (
                f" (source: {sec.source_url})" if sec.source_url else ""
            )
            if existing is not None:
                document, status, _ = corpus.import_content(
                    content=sec.text.encode("utf-8"),
                    user=user,
                    path=self._live_path(existing, corpus),
                    file_type="text/plain",
                    title=existing.title,
                    description=description,
                )
                out = {"document_id": document.id, "status": status}
            else:
                out = create_or_update_text_document(
                    corpus_id=corpus.id,
                    title=sec.heading,
                    content=sec.text,
                    author_id=creator_id,
                    description=description,
                )
            self._stamp_key(out["document_id"], sec, aliases)
            document_ids.append(out["document_id"])
            if out["status"] == "created":
                created += 1
            else:
                updated += 1

        # Converge once per canonical source after every record has been
        # materialized. Grouping prevents two records for the same key from
        # replacing each other's relationships, and calling through for an
        # empty tuple lets a provider retract every edge it previously owned.
        #
        # When ``relationships_are_baseline`` is True, ``_sync_relationships``
        # passes ``replace=False`` and performs no stale-edge cleanup on its
        # own — bootstrap() alone is not a complete convergence for baseline
        # relationships. The current sole caller (a full-pack install) follows
        # this with ``AuthorityRelationshipService.load_declarations()``, which
        # does the replace-with-cleanup pass; the two upsert the same edges
        # twice, which is harmless, but a future direct caller of
        # ``bootstrap()`` for baseline relationships without a subsequent
        # ``load_declarations()`` call would silently accumulate stale edges.
        for source_key, relationships in relationship_batches.items():
            if source_key in kept_keys:
                continue  # Whoever may replace the document decides about these too.
            self._sync_relationships(
                user=user,
                source_key=source_key,
                relationships=tuple(relationships),
                origin=managed_relationship_origin,
                baseline=relationships_are_baseline,
            )

        return {
            "corpus_id": corpus.id,
            "corpus_created": corpus_created,
            "documents_created": created,
            "documents_updated": updated,
            "documents_skipped": skipped,
            "documents_restamped": restamped,
            "documents_metadata_updated": metadata_updated,
            "document_ids": document_ids,
            "refused_keys": refused_keys,
        }

    @transaction.atomic
    def _import_source_record(
        self,
        *,
        user,
        corpus: Corpus,
        record: AuthoritySourceRecord,
        aliases: list[str] | None,
        pack_origin: str | None,
    ) -> tuple[str, int]:
        """Import a rich record through ``Corpus.import_content``.

        The current document-versioning primitive remains the sole content
        writer. Its opt-in hash-aware mode prevents duplicate versions and uses
        a same-version ``DocumentPath`` node for metadata-only source changes.
        """

        from django.core.files.base import ContentFile

        from opencontractserver.constants.document_processing import TEXT_MIMETYPES
        from opencontractserver.documents.models import (
            IngestionSource,
            IngestionSourceCategory,
        )
        from opencontractserver.shared.utils import sanitize_corpus_filename
        from opencontractserver.utils.permissioning import (
            set_permissions_for_obj_to_user,
        )

        existing, replaceable = self._find_by_key(user, corpus, record.canonical_key)
        existing_meta = dict(existing.custom_meta or {}) if existing else {}
        source_meta = record.as_document_metadata()
        merged_meta = self._merge_source_metadata(
            existing_meta=existing_meta,
            source_meta=source_meta,
            canonical_key=record.canonical_key,
            aliases=aliases,
        )
        if existing is not None and not replaceable:
            # The time of the fetch is no change.
            merged_meta["retrieved_at"] = existing_meta.get("retrieved_at")
            assert record.content_hash is not None  # The record works it out itself.
            if (
                existing.title == record.title
                and existing_meta == merged_meta
                and matches_stored_or_original_content(existing, record.content_hash)
            ):
                return "kept", existing.pk
            self._refuse(user, existing, record.canonical_key)
            return "refused", existing.pk
        current_path = self._live_path(existing, corpus) if existing else None

        extension = {
            "application/pdf": ".pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            "text/html": ".html",
            "application/xhtml+xml": ".html",
            "text/xml": ".xml",
            "application/xml": ".xml",
            "text/plain": ".txt",
            "text/markdown": ".md",
            "image/png": ".png",
            "application/msword": ".doc",
            "application/vnd.ms-excel": ".xls",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
        }.get(record.mime_type, "")
        stable_name = sanitize_corpus_filename(
            f"{record.canonical_key}--{record.source_identifier}{extension}"
        )
        # Next to a document that has the path already and is not the user's to replace.
        path = current_path or CorpusPathService.resolve_default_import_path(
            corpus, f"authorities/{stable_name}", user, record.title
        )

        source_name = f"authority:{pack_origin or record.authority_family or record.canonical_key.split(':', 1)[0]}"
        ingestion_source, _ = IngestionSource.objects.get_or_create(
            creator=user,
            name=source_name[:255],
            defaults={
                "source_type": IngestionSourceCategory.CRAWLER,
                "config": {
                    "pack_origin": pack_origin,
                    "publisher": record.publisher,
                },
            },
        )
        ingestion_metadata = {
            "canonical_key": record.canonical_key,
            "source_url": record.source_url,
            "source_identifier": record.source_identifier,
            "retrieved_at": record.retrieved_at.isoformat(),
            "content_hash": record.content_hash,
            "source_mime_type": record.mime_type,
            "rights_status": str(record.rights_status),
            "pack_origin": pack_origin,
        }
        document, status, _ = corpus.import_content(
            content=record.content,
            user=user,
            path=path,
            # A reused path may carry another suffix, and converters route by it.
            filename=stable_name,
            file_type=record.mime_type,
            title=record.title,
            description=f"Authority source {record.canonical_key} ({record.source_url})",
            custom_meta=merged_meta,
            is_public=corpus.is_public,
            ingestion_source=ingestion_source,
            external_id=record.source_identifier,
            ingestion_metadata=ingestion_metadata,
            skip_if_unchanged=True,
            record_metadata_event=True,
        )

        # Providers already performed deterministic extraction for gate
        # verification. Preserve that text on binary/HTML records so the normal
        # corpus search path can use it immediately while retaining original
        # source bytes as the versioned artifact.
        # Deferred records have no text yet; the ingestion pipeline produces it.
        extracted_text = None
        if record.mime_type not in TEXT_MIMETYPES and not record.defers_text_extraction:
            extracted_text = record.text
        if extracted_text:
            encoded_text = extracted_text.encode("utf-8")
            extracted_hash = hashlib.sha256(encoded_text).hexdigest()
            current_name = getattr(document.txt_extract_file, "name", "")
            if (
                not current_name
                or (document.custom_meta or {}).get("authority_extracted_text_hash")
                != extracted_hash
            ):
                document.txt_extract_file.save(
                    f"{record.content_hash}.txt",
                    ContentFile(encoded_text),
                    save=False,
                )
                document.custom_meta = {
                    **dict(document.custom_meta or {}),
                    "authority_extracted_text_hash": extracted_hash,
                }
                document.save(
                    update_fields=["txt_extract_file", "custom_meta", "modified"]
                )

        if record.current_version is True:
            self._retire_prior_source_versions(
                corpus=corpus,
                document=document,
                user=user,
            )
        self._sync_typed_metadata(
            corpus=corpus,
            document=document,
            user=user,
            metadata=record.as_document_metadata(),
        )
        if status == "created":
            set_permissions_for_obj_to_user(user, document, [PermissionTypes.CRUD])
        return status, document.id

    @staticmethod
    def _retire_prior_source_versions(*, corpus, document, user) -> None:
        """Move the provider-level ``current_version`` flag with new content.

        ``import_document`` already makes exactly one Document current in a
        version tree. Authority metadata must express the same invariant:
        otherwise an older retained version can continue to advertise
        ``current_version=true`` after a source update. Keep this authority-only
        concern on the existing import rail and update the existing typed
        metadata service alongside ``custom_meta``.
        """

        from opencontractserver.extracts.services.metadata import MetadataService

        prior_versions = Document.objects.filter(
            version_tree_id=document.version_tree_id,
        ).exclude(pk=document.pk)
        for prior in prior_versions:
            prior_meta = dict(prior.custom_meta or {})
            if prior_meta.get("current_version") is False:
                continue
            prior_meta["current_version"] = False
            prior.custom_meta = prior_meta
            prior.save(update_fields=["custom_meta", "modified"])
            MetadataService.upsert_document_metadata(
                corpus=corpus,
                document=prior,
                user=user,
                column_name="current_version",
                data_type="BOOLEAN",
                value=False,
            )

    @staticmethod
    def _metadata_field_names(value: object) -> set[str]:
        """Normalize a stored metadata-field list without string splitting."""

        if isinstance(value, str):
            return {value.strip()} if value.strip() else set()
        if isinstance(value, (list, tuple, set, frozenset)):
            return {
                field_name.strip()
                for field_name in value
                if isinstance(field_name, str) and field_name.strip()
            }
        return set()

    @classmethod
    def _merge_source_metadata(
        cls,
        *,
        existing_meta: Mapping[str, object],
        source_meta: Mapping[str, object],
        canonical_key: str,
        aliases: list[str] | None,
    ) -> dict[str, object]:
        """Converge provider-owned metadata while preserving curator locks."""

        merged_meta = dict(existing_meta)
        protected_fields = cls._metadata_field_names(
            existing_meta.get("authority_curator_fields", [])
        )
        raw_overrides = existing_meta.get("authority_curator_overrides", {})
        curator_overrides = (
            dict(raw_overrides) if isinstance(raw_overrides, Mapping) else {}
        )
        prior_provider_fields = cls._metadata_field_names(
            existing_meta.get("authority_provider_fields", [])
        )
        current_provider_fields = set(source_meta)

        # A provider owns the fields it previously declared. If one disappears
        # from the next record (for example a supersedes shortcut or status),
        # remove it unless the curator explicitly protected or overrode it.
        retained_prior_fields: set[str] = set()
        for field_name in prior_provider_fields - current_provider_fields:
            if field_name in protected_fields or field_name in curator_overrides:
                retained_prior_fields.add(field_name)
            else:
                merged_meta.pop(field_name, None)

        for key, value in source_meta.items():
            if key not in protected_fields and key not in curator_overrides:
                merged_meta[key] = value
        merged_meta.update(curator_overrides)

        # Canonical identity is not curator-overridable.
        merged_meta["canonical_key"] = canonical_key
        merged_meta["authority"] = canonical_key.split(":", 1)[0]
        if aliases:
            merged_meta["authority_aliases"] = aliases
        if "authority_curator_fields" in existing_meta:
            merged_meta["authority_curator_fields"] = sorted(protected_fields)
        merged_meta["authority_provider_fields"] = sorted(
            current_provider_fields | retained_prior_fields
        )
        return merged_meta

    @staticmethod
    def _sync_typed_metadata(
        *, corpus, document, user, metadata: Mapping, only_missing: bool = False
    ) -> None:
        """Write common fields through the existing typed metadata service.

        ``only_missing`` is for imports. The values that came with the archive stay,
        and one that a column of the corpus does not take is left out.
        """

        from opencontractserver.extracts.services.metadata import MetadataService

        typed_fields = {
            "authority_family": "STRING",
            "instrument_type": "STRING",
            "publisher": "STRING",
            "jurisdiction": "STRING",
            "authority_type": "STRING",
            "canonical_key": "STRING",
            "source_identifier": "STRING",
            "source_url": "URL",
            "parent_proceeding": "STRING",
            "filed_date": "DATE",
            "issued_date": "DATE",
            "published_date": "DATE",
            "effective_from": "DATE",
            "effective_until": "DATE",
            "effective_date_review_status": "STRING",
            "status": "STRING",
            "authority_weight": "STRING",
            "current_version": "BOOLEAN",
            "version_label": "STRING",
            "supersedes_key": "STRING",
            "superseded_by_key": "STRING",
            "adopts_key": "STRING",
            "rejects_key": "STRING",
            "amends_key": "STRING",
            "retrieved_at": "DATETIME",
            "content_hash": "STRING",
            "source_mime_type": "STRING",
            "rights_status": "STRING",
            "relationships": "JSON",
        }
        present: set[str] = set()
        if only_missing:
            cells = MetadataService.values(
                document=document, column__fieldset__corpus=corpus
            ).values_list("column__name", "data")
            present.update(
                name for name, data in cells if (data or {}).get("value") is not None
            )
        for name, data_type in typed_fields.items():
            value = metadata.get(name)
            if value is None or name in present:
                continue
            try:
                MetadataService.upsert_document_metadata(
                    corpus=corpus,
                    document=document,
                    user=user,
                    column_name=name,
                    data_type=data_type,
                    value=value,
                )
            except ValidationError:
                if not only_missing:
                    raise
                logger.warning(
                    "Column %r of corpus %s does not take the imported value for "
                    "document %s",
                    name,
                    corpus.pk,
                    document.pk,
                )

    @classmethod
    @transaction.atomic
    def reconcile_effective_date_review_states(
        cls,
        *,
        corpus: Corpus,
        user,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Backfill the shared effective-date review state for authority docs.

        Source records imported before the review-state contract was introduced
        retain their original content and canonical identity, but may lack the
        derived ``UNKNOWN_NEEDS_REVIEW`` marker.  Reconciliation deliberately
        touches only documents on a current path in *corpus* that identify an
        authority, are not explicitly historical, and have neither a stated
        effective date nor an existing/curator-owned review state.

        This is a metadata-only, idempotent migration path for any authority
        corpus.  It does not refetch, reparse, version, publish, or otherwise
        modify source content.
        """
        from opencontractserver.documents.models import DocumentPath

        summary = {
            "current_paths": 0,
            "authority_documents": 0,
            "skipped_non_authority": 0,
            "skipped_historical": 0,
            "skipped_effective_date": 0,
            "already_stated": 0,
            "curator_preserved": 0,
            "would_update": 0,
            "updated": 0,
        }
        seen_document_ids: set[int] = set()
        paths = DocumentPath.objects.live(corpus=corpus).select_related("document")

        for path in paths:
            summary["current_paths"] += 1
            document = path.document
            if document.pk in seen_document_ids:
                continue
            seen_document_ids.add(document.pk)

            metadata = document.custom_meta
            if not isinstance(metadata, dict):
                summary["skipped_non_authority"] += 1
                continue
            canonical_key = metadata.get("canonical_key")
            if not isinstance(canonical_key, str) or ":" not in canonical_key:
                summary["skipped_non_authority"] += 1
                continue
            summary["authority_documents"] += 1

            # ``False`` is the provider's explicit historical/superseded
            # marker.  ``None`` remains reviewable just as it is during normal
            # AuthoritySourceRecord ingestion.
            if metadata.get("current_version") is False:
                summary["skipped_historical"] += 1
                continue
            if metadata.get("effective_from"):
                summary["skipped_effective_date"] += 1
                continue
            if metadata.get("effective_date_review_status"):
                summary["already_stated"] += 1
                continue

            protected_fields = cls._metadata_field_names(
                metadata.get("authority_curator_fields", [])
            )
            raw_overrides = metadata.get("authority_curator_overrides", {})
            curator_overrides = (
                raw_overrides if isinstance(raw_overrides, Mapping) else {}
            )
            if (
                "effective_date_review_status" in protected_fields
                or "effective_date_review_status" in curator_overrides
            ):
                summary["curator_preserved"] += 1
                continue

            summary["would_update"] += 1
            if dry_run:
                continue

            updated_metadata = dict(metadata)
            updated_metadata["effective_date_review_status"] = "UNKNOWN_NEEDS_REVIEW"
            provider_fields = cls._metadata_field_names(
                updated_metadata.get("authority_provider_fields", [])
            )
            provider_fields.add("effective_date_review_status")
            updated_metadata["authority_provider_fields"] = sorted(provider_fields)
            document.custom_meta = updated_metadata
            document.save(update_fields=["custom_meta", "modified"])
            cls._sync_typed_metadata(
                corpus=corpus,
                document=document,
                user=user,
                metadata=updated_metadata,
            )
            summary["updated"] += 1

        return summary

    @staticmethod
    def _section_metadata(
        sec: AuthoritySection, aliases: list[str] | None = None
    ) -> dict[str, object]:
        meta: dict[str, object] = {
            **dict(sec.metadata),
            "canonical_key": sec.key,
            "authority": sec.key.split(":", 1)[0],
            "content_hash": hashlib.sha256(sec.text.encode("utf-8")).hexdigest(),
            "source_mime_type": "text/plain",
        }
        if sec.source_url:
            meta["source_url"] = sec.source_url
        if aliases:
            meta["authority_aliases"] = aliases
        if sec.relationships:
            meta["relationships"] = [
                relationship.as_dict() for relationship in sec.relationships
            ]
        return meta

    @staticmethod
    def _sync_relationships(
        *,
        user: Any,
        source_key: str,
        relationships: tuple[SourceRelationship, ...],
        origin: str,
        baseline: bool,
    ) -> None:
        """Whoever imports an authority may add links between authorities. Changing and
        removing them takes an authority administrator."""
        from opencontractserver.enrichment.services.authority_relationship_service import (
            AuthorityRelationshipService,
        )

        AuthorityRelationshipService.upsert_for_source(
            source_key=source_key,
            relationships=relationships,
            origin=origin,
            baseline=baseline,
            replace=not baseline,
            only_new=not is_authority_admin(user),
        )

    @classmethod
    def _find_by_key(cls, user, corpus, key: str) -> tuple[Document | None, bool]:
        """The document of ``corpus`` that citations of ``key`` lead to, and whether
        ``user`` may put a new version of it.

        Some corpuses have several documents with one key. A new version of another one
        would not reach the citations. These only lead to what ``user`` can open outside
        of the corpus too, so any other document counts only if there is none of those.
        A Markdown document that has a key is a source like any other.
        """
        with_key = (
            CorpusDocumentService.get_corpus_documents(user, corpus, include_caml=True)
            .filter(
                is_live("path_records__"),
                path_records__corpus=corpus,
                custom_meta__canonical_key=key,
            )
            .order_by(*_order_of_preference(user, key))
        )
        citable = BaseService.filter_visible(Document, user).values("pk")
        document = with_key.filter(pk__in=citable).first() or with_key.first()
        if document is None:
            return None, False
        return document, cls._is_replaceable(user, corpus, document)

    @classmethod
    def _find_by_title(cls, user, corpus, title: str) -> Document | None:
        """The oldest document with ``title`` that ``user`` may put a new version of."""
        titled = CorpusDocumentService.get_corpus_documents(user, corpus)
        for document in titled.filter(title=title).order_by("id"):
            if cls._is_replaceable(user, corpus, document):
                return document
        return None

    @staticmethod
    def _is_replaceable(user, corpus: Corpus, document: Document) -> bool:
        paths = active_paths(corpus.pk).filter(document=document)
        return any(
            DocumentVersionService.can_replace_document(user, path, attempt=False)
            for path in paths.select_related("document")
        )

    @staticmethod
    def _refuse(user, document: Document, key: str) -> None:
        BaseService.refused(user, document, PermissionTypes.UPDATE)
        logger.warning(
            "Authority section %s stays as it is: user %s may not replace document %s",
            key,
            user.pk,
            document.pk,
        )

    @staticmethod
    def _live_path(document: Document, corpus: Corpus) -> str | None:
        paths = active_paths(corpus.pk).filter(document=document).order_by("id")
        return paths.values_list("path", flat=True).first()

    @classmethod
    def _stamped_metadata(
        cls,
        meta: Mapping[str, object],
        sec: AuthoritySection,
        aliases: list[str] | None,
    ) -> dict[str, object]:
        """What ``meta`` of a document is once ``sec`` has been stamped on it."""
        stamped = {**sec.metadata_defaults, **meta}
        # A section without relationships has no such entry, so the old one has to go.
        stamped.pop("relationships", None)
        return {**stamped, **cls._section_metadata(sec, aliases)}

    @classmethod
    def _stamp_key(
        cls,
        document_id: int,
        sec: AuthoritySection,
        aliases: list[str] | None = None,
    ) -> None:
        doc = Document.objects.get(pk=document_id)
        doc.custom_meta = cls._stamped_metadata(doc.custom_meta or {}, sec, aliases)
        fields = ["custom_meta", "modified"]
        # A version-up is routed at the existing document's path (see the call
        # site), so a renamed section keeps that path and needs its title
        # updated here. The path stays on the original slug deliberately:
        # correcting the key-to-document mapping matters, and re-pathing a
        # document would break the very versioning continuity this preserves.
        if sec.heading != doc.title:
            doc.title = sec.heading
            fields.append("title")
        doc.save(update_fields=fields)
