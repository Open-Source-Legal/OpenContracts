"""Read surface for ``CorpusReference`` rows.

Visibility derives from the readable parent corpus plus the readable source
and target objects carried by each row. ``CorpusReference`` carries no
per-object object-permission rows in v1.
"""

from __future__ import annotations

from django.db.models import Exists, F, OuterRef, Q

from opencontractserver.annotations.models import Annotation, CorpusReference
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.enrichment import constants as C
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services.authorization.links import (
    citations,
    citations_by_source,
    citations_of_hidden_targets,
)
from opencontractserver.shared.services.base import BaseService


class CorpusReferenceService(BaseService):
    """Read surface for CorpusReference rows."""

    @staticmethod
    def target_is_superseded(reference) -> bool:
        return bool(
            reference.target_document and not reference.target_document.is_current
        )

    @staticmethod
    def current_sources(queryset):
        """Restrict each reference to an active source path in its own corpus.

        Structural sources belong to a shared set rather than a document FK.
        EXISTS avoids duplicates when a document has more than one path. There are
        two, because one with an OR reads every path of the corpus for each citation.
        """
        paths = DocumentPath.objects.filter(
            corpus_id=OuterRef("corpus_id"), is_current=True, is_deleted=False
        )
        own = paths.filter(document_id=OuterRef("source_annotation__document_id"))
        shared = paths.filter(
            document__structural_annotation_set_id=OuterRef(
                "source_annotation__structural_set_id"
            )
        )
        return queryset.filter(Exists(own) | Exists(shared))

    @classmethod
    def current_target(cls, reference, user, *, request=None):
        """Resolve visible current targets in one batch per source corpus/request."""
        if reference.target_document_id is None:
            return None
        cache = request_memo(request, "current targets of citations")
        key = (user.pk, reference.corpus_id)
        if key not in cache:
            trees = CorpusReference.objects.filter(
                corpus_id=reference.corpus_id,
                target_document__isnull=False,
            ).values("target_document__version_tree_id")
            documents = (
                BaseService.filter_visible(Document, user, lightweight=True)
                .filter(
                    version_tree_id__in=trees,
                    is_current=True,
                    path_records__is_current=True,
                    path_records__is_deleted=False,
                    path_records__corpus__in=BaseService.filter_visible(Corpus, user),
                )
                .annotate(
                    _reference_corpus_id=F("path_records__corpus_id"),
                    _reference_version_number=F("path_records__version_number"),
                )
                .select_related("creator")
            )
            cache[key] = {
                (doc.version_tree_id, doc._reference_corpus_id): doc
                for doc in documents
            }
        return cache[key].get(
            (
                reference.target_document.version_tree_id,
                reference.target_corpus_id or reference.corpus_id,
            )
        )

    @staticmethod
    def target_version_number(reference, *, request):
        cache = request_memo(request, "version numbers of cited documents")
        if reference.corpus_id not in cache:
            targets = CorpusReference.objects.filter(
                corpus_id=reference.corpus_id
            ).values("target_document_id")
            cache[reference.corpus_id] = {
                (doc_id, corpus_id): number
                for doc_id, corpus_id, number in DocumentPath.objects.filter(
                    document_id__in=targets,
                ).values_list("document_id", "corpus_id", "version_number")
            }
        return cache[reference.corpus_id].get(
            (
                reference.target_document_id,
                reference.target_corpus_id or reference.corpus_id,
            )
        )

    @classmethod
    def open_links(cls, annotations, user, *, request=None) -> dict[int, str]:
        """By annotation ID, the ``link_url`` of those whose link ``user`` may see.

        The enrichment stores the address of what a mention cites once for all its
        readers (``EnrichmentService._restamp_mention_links``), and not all of them can
        open it. Loaded by document, because a viewer asks for one annotation at a time.
        """
        links = {}
        internal = []
        for row in annotations:
            if (row.link_url or "").startswith("/"):
                internal.append(row)
            elif row.link_url:
                links[row.pk] = row.link_url

        # Read the URL and check its targets in the same statement. Enrichment
        # may have replaced both since the caller loaded the annotation.
        cache = request_memo(request, "open annotation links")
        allowed = cache.setdefault(getattr(user, "pk", None), {})
        # Each annotation belongs to exactly one document or structural set.
        unknown = {
            (a.document_id, a.structural_set_id) for a in internal
        } - allowed.keys()
        if unknown:
            scope = Q(document_id__in={doc for doc, _ in unknown}) | Q(
                structural_set_id__in={structure for _, structure in unknown}
            )
            hidden = citations_of_hidden_targets(
                CorpusReference.objects.filter(
                    source_annotation_id=OuterRef("pk"),
                    reference_type__in=C.LINKED_REFERENCE_TYPES,
                ),
                user,
            )
            rows = Annotation.objects.filter(
                scope, ~Exists(hidden), link_url__startswith="/"
            )
            allowed.update((parent, {}) for parent in unknown)
            for doc, structure, pk, url in rows.values_list(
                "document_id", "structural_set_id", "pk", "link_url"
            ):
                allowed[doc, structure][pk] = url
        for row in internal:
            if (
                allowed[row.document_id, row.structural_set_id].get(row.pk)
                == row.link_url
            ):
                links[row.pk] = row.link_url
        return links

    @classmethod
    def visible_to_user_by_source(cls, user, *, include_historical=False):
        """References whose parent corpus AND source annotation are visible.

        Enforces corpus READ and source-annotation visibility, but does NOT
        filter on the resolved *target* (document / corpus / annotation). A
        citation made by a hidden source is suppressed (no source leak), but a
        citation TO a hidden target is RETAINED so the caller can degrade that
        target to a ghost rather than dropping the reference outright.

        Use this for aggregate surfaces that perform their own per-target
        ghosting (the governance graph re-checks both endpoints and degrades
        an invisible target to an external key node). For surfaces that expose
        the target foreign keys directly (e.g. the ``corpusReferences``
        GraphQL query), use :meth:`for_user`, which additionally hides
        references whose target is invisible.
        """
        qs = citations_by_source(CorpusReference.objects.all(), user)
        return qs if include_historical else cls.current_sources(qs)

    @staticmethod
    def readable(rows, user):
        """Those of ``rows`` that :meth:`for_user` would return, history included."""
        return citations(rows, user).select_related(
            "source_annotation",
            "target_document",
            "target_corpus",
            "target_annotation",
            "corpus",
        )

    @classmethod
    def for_user(cls, user, *, include_historical=False):
        """Return only references whose exposed graph is visible to ``user``.

        Corpus references are reachable from a readable corpus, but each row
        also carries document- and corpus-scoped foreign keys.  Apply the same
        MIN(document_permission, corpus_permission) rule used by user-facing
        corpus document surfaces so a readable corpus cannot disclose private
        source annotations or private resolved targets.

        Composes the source filter (corpus + source) of
        :meth:`visible_to_user_by_source` with the target-visibility filter, so
        a reference is hidden when its resolved target document / corpus /
        annotation is not visible. Callers that ghost invisible targets
        themselves should use :meth:`visible_to_user_by_source` instead so those
        references are not dropped before they can be degraded.
        """
        qs = cls.readable(CorpusReference.objects.all(), user)
        return qs if include_historical else cls.current_sources(qs)

    @classmethod
    def for_corpus(cls, user, corpus_id: int, *, include_historical=False):
        return cls.for_user(user, include_historical=include_historical).filter(
            corpus_id=corpus_id
        )

    @classmethod
    def for_document(cls, user, document, corpus_id, *, include_historical=False):
        """Outbound citations in this corpus plus inbound citations to this tree."""
        rows = CorpusReference.objects.order_by().values("pk")
        outbound = rows.filter(
            corpus_id=corpus_id, source_annotation__document=document
        )
        inbound = rows.filter(
            Q(target_corpus_id=corpus_id) | Q(corpus_id=corpus_id),
            target_document__version_tree_id=document.version_tree_id,
        )
        # Two queries that each use an index, so that access is checked for these
        # citations only.
        return cls.for_user(user, include_historical=include_historical).filter(
            pk__in=outbound.union(inbound)
        )

    @classmethod
    def for_corpus_by_source(cls, user, corpus_id: int, *, include_historical=False):
        """Corpus-scoped variant of :meth:`visible_to_user_by_source`.

        For callers that ghost invisible targets themselves (the governance
        graph) or read only the canonical key without exposing target FKs (the
        authority crawl frontier seed), so target-hidden references must not be
        pre-filtered out.
        """
        return cls.visible_to_user_by_source(
            user, include_historical=include_historical
        ).filter(corpus_id=corpus_id)

    @classmethod
    def wanted_authorities(
        cls,
        user,
        corpus_id: int | None = None,
        top_keys_n: int = C.WANTED_AUTHORITIES_TOP_KEYS,
        finalized_only: bool = False,
    ) -> list[dict]:
        """The missing-authority backlog: what to bootstrap next, ranked.

        Aggregates EXTERNAL law references (visible to ``user``) by authority
        prefix, rolling subsection keys up to their section root — the unit
        the bootstrapper materialises (one document per section, mirroring
        the governance graph's ghost nodes). Returns entries sorted by
        mention volume::

            {"authority": "dgcl", "mention_count": 412, "key_count": 37,
             "corpus_count": 3,
             "top_keys": [{"canonical_key": "dgcl:145",
                           "mention_count": 80, "corpus_count": 3}, ...]}

        Aggregation is Python-side over (key, corpus) value rows: roots come
        from ``candidate_keys`` (regex on the key), which SQL can't express;
        row count equals the EXTERNAL-mention count, which stays modest.

        ``finalized_only`` excludes in-flight (``is_provisional``) references.
        The crawl seed passes ``True`` — irreversible ingestion must act only on
        finalized detections, never on the partial output of a still-running
        enrichment pass. The display/inventory callers leave it ``False`` so the
        References panel and ``list_wanted_authorities`` surface in-flight rows
        as they are found.
        """
        from opencontractserver.enrichment.authorities import candidate_keys

        # This aggregate never exposes a target FK (only canonical_key /
        # corpus_id), so it belongs on the source-only variant per the
        # documented split above — not the strict ``for_user``, which
        # also gates on the (here-irrelevant) resolved target.
        qs = (
            cls.visible_to_user_by_source(user)
            .filter(
                reference_type=C.REF_LAW,
                resolution_status=C.STATUS_EXTERNAL,
            )
            .exclude(canonical_key=None)
        )
        if finalized_only:
            qs = qs.filter(is_provisional=False)
        if corpus_id is not None:
            qs = qs.filter(corpus_id=corpus_id)

        per_key: dict[str, dict] = {}  # root key -> {mentions, corpora}
        for key, ref_corpus_id in qs.values_list("canonical_key", "corpus_id"):
            root = candidate_keys(key)[-1]
            entry = per_key.setdefault(root, {"mentions": 0, "corpora": set()})
            entry["mentions"] += 1
            entry["corpora"].add(ref_corpus_id)

        per_authority: dict[str, dict] = {}
        for root, entry in per_key.items():
            authority = root.split(":", 1)[0]
            agg = per_authority.setdefault(
                authority, {"mentions": 0, "corpora": set(), "keys": {}}
            )
            agg["mentions"] += entry["mentions"]
            agg["corpora"] |= entry["corpora"]
            agg["keys"][root] = entry

        wanted = []
        for authority, agg in per_authority.items():
            top = sorted(
                agg["keys"].items(), key=lambda kv: (-kv[1]["mentions"], kv[0])
            )[:top_keys_n]
            wanted.append(
                {
                    "authority": authority,
                    "mention_count": agg["mentions"],
                    "key_count": len(agg["keys"]),
                    "corpus_count": len(agg["corpora"]),
                    "top_keys": [
                        {
                            "canonical_key": root,
                            "mention_count": entry["mentions"],
                            "corpus_count": len(entry["corpora"]),
                        }
                        for root, entry in top
                    ],
                }
            )
        wanted.sort(key=lambda w: (-w["mention_count"], w["authority"]))
        return wanted
