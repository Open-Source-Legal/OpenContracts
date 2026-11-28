"""In-memory index over one document's annotations and text.

Built once per document from what the API returned, then shared by every
column extracted from that document. It provides:

* hierarchy traversal over ``parent_id`` links (parent, children, ancestors,
  outline, subtree text) — structural sets nest headings → sections →
  paragraphs, and the agent walks that tree;
* keyword search with IDF weighting over annotation text;
* character spans for annotations, so grounded values map back to the
  annotations that contain them. Spans the source did not supply are
  located in the text, searching each child from its parent's position so
  repeated boilerplate resolves to the right occurrence.

When the source has no plain-text extract, the text is rebuilt from the
structural annotations in document order.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from functools import cached_property

from oc_extract.constants import (
    DEFAULT_OUTLINE_DEPTH,
    DEFAULT_SEARCH_LIMIT,
    MAX_GROUNDING_ANNOTATIONS,
    MAX_OUTLINE_NODES,
    MAX_SUBTREE_TEXT_CHARS,
    SEARCH_MIN_STEM_CHARS,
    SEARCH_PHRASE_BONUS,
    SEARCH_STEM_SUFFIXES,
    SEARCH_STOPWORDS,
    SEARCH_STRUCTURAL_BONUS,
    SYNTHETIC_TEXT_SEPARATOR,
)
from oc_extract.grounding import NormalizedText, normalize_text
from oc_extract.models import Annotation, Document

_TOKEN_RE = re.compile(r"\w+")
_UNPLACED = math.inf


def _stem(token: str) -> str:
    """Strip one common English suffix so "governed", "governing" and
    "governs" (or "law" / "laws") match. Applied to queries and annotations
    alike, so it only has to be consistent, not linguistically exact."""
    for suffix, replacement in SEARCH_STEM_SUFFIXES:
        if (
            token.endswith(suffix)
            and not token.endswith("ss")
            and len(token) - len(suffix) >= SEARCH_MIN_STEM_CHARS
        ):
            return token[: -len(suffix)] + replacement
    return token


def _words(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _tokens(text: str) -> set[str]:
    return {_stem(word) for word in _words(text)}


class DocumentIndex:
    """Annotations of one document, organised for traversal and search."""

    def __init__(
        self,
        document: Document,
        annotations: Iterable[Annotation],
        text: str = "",
    ) -> None:
        self.document = document
        self._by_id: dict[str, Annotation] = {}
        api_order: dict[str, int] = {}
        for annotation in annotations:
            if annotation.id not in self._by_id:
                api_order[annotation.id] = len(api_order)
                self._by_id[annotation.id] = annotation
        self._api_order = api_order
        self._parent = self._resolve_parents()
        self._children = self._group_children(self._api_key)

        self.text_is_synthetic = not text
        self._spans: dict[str, tuple[int, int]] = {}
        if self.text_is_synthetic:
            text = self._synthesize_text()
        self.text = text
        self.normalized_text = NormalizedText(text)
        self._locate_spans()

        # Final document order: page first (reliable for PDFs), then text
        # position, then the order the API returned.
        self._children = self._group_children(self._position_key)
        self._doc_order = {
            annotation_id: position
            for position, (_, annotation_id) in enumerate(self._walk(None))
        }

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------

    def _resolve_parents(self) -> dict[str, str | None]:
        parent: dict[str, str | None] = {}
        for annotation_id, annotation in self._by_id.items():
            parent_id = annotation.parent_id
            known = parent_id in self._by_id and parent_id != annotation_id
            parent[annotation_id] = parent_id if known else None
        # Break any cycle so traversal always terminates. Each node is walked
        # once: a walk stops at the first node already known to reach a root.
        settled: set[str] = set()
        for start in self._by_id:
            on_path: set[str] = set()
            node: str | None = start
            while node is not None and node not in settled and node not in on_path:
                on_path.add(node)
                node = parent[node]
            if node is not None and node in on_path:
                parent[node] = None
            settled |= on_path
        return parent

    def _api_key(self, annotation_id: str) -> tuple[float, ...]:
        return (
            float(self._by_id[annotation_id].page),
            float(self._api_order[annotation_id]),
        )

    def _position_key(self, annotation_id: str) -> tuple[float, ...]:
        annotation = self._by_id[annotation_id]
        span = self._spans.get(annotation_id)
        return (
            float(annotation.page),
            float(span[0]) if span else _UNPLACED,
            float(self._api_order[annotation_id]),
        )

    def _group_children(
        self, key: Callable[[str], tuple[float, ...]]
    ) -> dict[str | None, list[str]]:
        children: dict[str | None, list[str]] = {}
        for annotation_id in self._by_id:
            children.setdefault(self._parent[annotation_id], []).append(annotation_id)
        for siblings in children.values():
            siblings.sort(key=key)
        return children

    def _walk(
        self, root: str | None, max_depth: int | None = None
    ) -> Iterator[tuple[int, str]]:
        """Depth-first ``(depth, id)`` pairs below ``root`` (``None`` = all)."""
        stack = [(0, child) for child in reversed(self._children.get(root, []))]
        while stack:
            depth, node = stack.pop()
            yield depth, node
            if max_depth is None or depth < max_depth:
                stack.extend(
                    (depth + 1, child)
                    for child in reversed(self._children.get(node, []))
                )

    def _synthesize_text(self) -> str:
        structural = {i for i, a in self._by_id.items() if a.structural}
        include = structural or set(self._by_id)
        pieces: list[str] = []
        cursor = 0
        for annotation_id in self._non_redundant(self._walk(None), include):
            raw = self._by_id[annotation_id].raw_text.strip()
            if pieces:
                cursor += len(SYNTHETIC_TEXT_SEPARATOR)
            self._spans[annotation_id] = (cursor, cursor + len(raw))
            pieces.append(raw)
            cursor += len(raw)
        return SYNTHETIC_TEXT_SEPARATOR.join(pieces)

    def _non_redundant(
        self, walk: Iterable[tuple[int, str]], include: set[str]
    ) -> Iterator[str]:
        """Ids whose text is not already contained in an emitted ancestor's.

        Parsers differ: some put a section's whole text on the section
        annotation, others only its heading. Skipping contained text avoids
        repeating a paragraph under a parent that already carried it.
        """
        emitted_stack: list[tuple[int, str]] = []
        for depth, annotation_id in walk:
            while emitted_stack and emitted_stack[-1][0] >= depth:
                emitted_stack.pop()
            if annotation_id not in include:
                continue
            normalized = normalize_text(self._by_id[annotation_id].raw_text)
            if not normalized:
                continue
            if any(normalized in ancestor for _, ancestor in emitted_stack):
                continue
            emitted_stack.append((depth, normalized))
            yield annotation_id

    def _locate_spans(self) -> None:
        for annotation_id, annotation in self._by_id.items():
            if annotation.char_start is not None and annotation.char_end is not None:
                self._spans.setdefault(
                    annotation_id, (annotation.char_start, annotation.char_end)
                )
        if not self.text:
            return
        cursors: dict[str | None, int] = {}
        for _, annotation_id in self._walk(None):
            if annotation_id in self._spans:
                continue
            raw = self._by_id[annotation_id].raw_text.strip()
            if not raw:
                continue
            parent_id = self._parent[annotation_id]
            parent_span = self._spans.get(parent_id) if parent_id else None
            floor = parent_span[0] if parent_span else 0
            hint = max(floor, cursors.get(parent_id, 0))
            span = self._find(raw, hint) or self._find(raw, floor) or self._find(raw, 0)
            if span is not None:
                self._spans[annotation_id] = span
                cursors[parent_id] = span[0] + 1

    def _find(self, raw: str, start: int) -> tuple[int, int] | None:
        position = self.text.find(raw, start)
        if position != -1:
            return position, position + len(raw)
        return self.normalized_text.find(raw, start)

    # ------------------------------------------------------------------
    # Lookup and traversal
    # ------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._by_id)

    def __contains__(self, annotation_id: object) -> bool:
        return annotation_id in self._by_id

    def get(self, annotation_id: str) -> Annotation | None:
        return self._by_id.get(annotation_id)

    @property
    def annotations(self) -> list[Annotation]:
        """All annotations in document order."""
        return [self._by_id[i] for _, i in self._walk(None)]

    def span(self, annotation_id: str) -> tuple[int, int] | None:
        return self._spans.get(annotation_id)

    def parent(self, annotation_id: str) -> Annotation | None:
        parent_id = self._parent.get(annotation_id)
        return self._by_id[parent_id] if parent_id else None

    def children(self, annotation_id: str | None) -> list[Annotation]:
        """Direct children in document order (``None`` = root annotations)."""
        return [self._by_id[i] for i in self._children.get(annotation_id, [])]

    def ancestors(self, annotation_id: str) -> list[Annotation]:
        """Ancestors from the root down to (excluding) the annotation."""
        chain: list[Annotation] = []
        node = self._parent.get(annotation_id)
        while node is not None:
            chain.append(self._by_id[node])
            node = self._parent[node]
        chain.reverse()
        return chain

    def depth(self, annotation_id: str) -> int:
        return len(self.ancestors(annotation_id))

    def outline(
        self,
        max_depth: int = DEFAULT_OUTLINE_DEPTH,
        *,
        structural_only: bool = True,
        max_nodes: int = MAX_OUTLINE_NODES,
    ) -> list[tuple[int, Annotation]]:
        """The top of the tree, depth-first, as ``(depth, annotation)``."""
        nodes: list[tuple[int, Annotation]] = []
        for depth, annotation_id in self._walk(None, max_depth=max_depth):
            annotation = self._by_id[annotation_id]
            if structural_only and not annotation.structural:
                continue
            nodes.append((depth, annotation))
            if len(nodes) >= max_nodes:
                break
        return nodes

    def subtree_text(
        self, annotation_id: str, max_chars: int = MAX_SUBTREE_TEXT_CHARS
    ) -> tuple[str, bool]:
        """Text of an annotation and its descendants; ``(text, truncated)``."""
        if annotation_id not in self._by_id:
            raise KeyError(annotation_id)
        walk = [(0, annotation_id)] + [
            (depth + 1, child) for depth, child in self._walk(annotation_id)
        ]
        pieces = [
            self._by_id[i].raw_text.strip()
            for i in self._non_redundant(walk, set(self._by_id))
        ]
        text = "\n".join(pieces)
        if len(text) > max_chars:
            return text[:max_chars], True
        return text, False

    @cached_property
    def label_counts(self) -> Counter[str]:
        return Counter(a.label for a in self._by_id.values() if a.label)

    # ------------------------------------------------------------------
    # Search and grounding
    # ------------------------------------------------------------------

    @cached_property
    def _token_sets(self) -> dict[str, set[str]]:
        return {i: _tokens(a.raw_text) for i, a in self._by_id.items()}

    @cached_property
    def _idf(self) -> dict[str, float]:
        document_frequency: Counter[str] = Counter()
        for tokens in self._token_sets.values():
            document_frequency.update(tokens)
        total = len(self._token_sets)
        return {
            token: math.log((total + 1) / (count + 1)) + 1
            for token, count in document_frequency.items()
        }

    def search(
        self,
        query: str,
        *,
        structural: bool | None = None,
        label: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
    ) -> list[tuple[Annotation, float]]:
        """Keyword search; returns ``(annotation, score)`` best first.

        The score is the IDF-weighted share of query terms the annotation
        contains, plus a bonus when the whole query appears verbatim.
        ``label`` matches case-insensitively as a substring.
        """
        words = _words(query)
        kept = [word for word in words if word not in SEARCH_STOPWORDS] or words
        terms = {_stem(word) for word in kept}
        if not terms:
            return []
        weights = {term: self._idf.get(term, 0.0) for term in terms}
        total_weight = sum(weights.values())
        if not total_weight:
            return []
        phrase = normalize_text(query)
        label_filter = label.lower() if label else None

        scored: list[tuple[Annotation, float]] = []
        for annotation_id, tokens in self._token_sets.items():
            annotation = self._by_id[annotation_id]
            if structural is not None and annotation.structural != structural:
                continue
            if label_filter and label_filter not in (annotation.label or "").lower():
                continue
            matched = sum(weight for term, weight in weights.items() if term in tokens)
            if not matched:
                continue
            score = matched / total_weight
            if len(terms) > 1 and phrase in normalize_text(annotation.raw_text):
                score += SEARCH_PHRASE_BONUS
            if annotation.structural:
                score += SEARCH_STRUCTURAL_BONUS
            scored.append((annotation, score))
        scored.sort(key=lambda hit: (-hit[1], self._doc_order[hit[0].id]))
        return scored[:limit]

    def annotations_covering(self, start: int, end: int) -> list[Annotation]:
        """Most specific annotations whose span contains ``[start, end)``."""
        covering = [
            (span[1] - span[0], self._doc_order[annotation_id], annotation_id)
            for annotation_id, span in self._spans.items()
            if span[0] <= start and span[1] >= end
        ]
        covering.sort()
        return [self._by_id[i] for *_, i in covering[:MAX_GROUNDING_ANNOTATIONS]]
