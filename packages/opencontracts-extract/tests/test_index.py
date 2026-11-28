from __future__ import annotations

from oc_extract.index import DocumentIndex
from oc_extract.models import Annotation, Document

DOC = Document(id="d1", title="Master Services Agreement")


def ann(id: str, text: str, parent: str | None = None, **extra) -> Annotation:
    return Annotation(id=id, raw_text=text, parent_id=parent, structural=True, **extra)


def test_hierarchy_traversal(nda_index):
    assert [a.id for a in nda_index.children(None)] == ["a-title"]
    assert [a.id for a in nda_index.children("a-title")] == [
        "a-preamble",
        "a-s1",
        "a-s2",
        "a-s3",
        "a-s4",
    ]
    assert nda_index.parent("a-s3-1").id == "a-s3"
    assert [a.id for a in nda_index.ancestors("a-gl-clause")] == [
        "a-title",
        "a-s3",
        "a-s3-1",
    ]
    assert nda_index.depth("a-gl-clause") == 3
    assert nda_index.parent("a-title") is None


def test_outline_is_depth_limited_and_structural(nda_index):
    outline = nda_index.outline(max_depth=1)
    assert [(depth, a.id) for depth, a in outline][:3] == [
        (0, "a-title"),
        (1, "a-preamble"),
        (1, "a-s1"),
    ]
    assert all(depth <= 1 for depth, _ in outline)
    everything = nda_index.outline(max_depth=5)
    assert "a-gl-clause" not in {a.id for _, a in everything}
    assert len(nda_index.outline(max_depth=5, max_nodes=2)) == 2


def test_children_follow_text_order_not_api_order():
    text = "Intro\nAlpha clause\nBeta clause"
    index = DocumentIndex(
        DOC,
        [
            ann("root", "Intro"),
            ann("b", "Beta clause", "root"),
            ann("a", "Alpha clause", "root"),
        ],
        text,
    )
    assert [a.id for a in index.children("root")] == ["a", "b"]
    assert index.span("a") == (6, 18)


def test_repeated_boilerplate_resolves_under_its_own_parent():
    text = (
        "1. Term\n(a) Notices must be in writing.\n"
        "2. Termination\n(a) Notices must be in writing."
    )
    index = DocumentIndex(
        DOC,
        [
            ann("s1", "1. Term"),
            ann("s2", "2. Termination"),
            ann("s1a", "(a) Notices must be in writing.", "s1"),
            ann("s2a", "(a) Notices must be in writing.", "s2"),
        ],
        text,
    )
    assert index.span("s1a")[0] < index.span("s2")[0] < index.span("s2a")[0]


def test_whitespace_differences_are_located_via_normalized_text():
    text = "is Governed  by\nthe laws of"
    index = DocumentIndex(DOC, [ann("p", "governed by the laws")], text)
    start, end = index.span("p")
    assert text[start:end] == "Governed  by\nthe laws"


def test_supplied_offsets_win():
    index = DocumentIndex(
        DOC, [ann("p", "laws", char_start=2, char_end=6)], "a laws laws"
    )
    assert index.span("p") == (2, 6)


def test_unknown_parents_cycles_and_duplicates_are_tolerated():
    index = DocumentIndex(
        DOC,
        [
            ann("orphan", "Orphan", "missing-parent"),
            ann("x", "X", "y"),
            ann("y", "Y", "x"),
            ann("self", "Self", "self"),
            ann("orphan", "Duplicate id ignored"),
        ],
        "Orphan X Y Self",
    )
    assert len(index) == 4
    assert index.get("orphan").raw_text == "Orphan"
    assert index.parent("orphan") is None and index.parent("self") is None
    # The x <-> y cycle is cut, so traversal terminates and visits both.
    assert {a.id for a in index.annotations} == {"orphan", "x", "y", "self"}


def test_text_is_rebuilt_from_structure_when_missing():
    index = DocumentIndex(
        DOC,
        [
            ann("t", "SUPPLY AGREEMENT", page=0),
            ann("p2", "Prices are fixed for two years.", "t", page=1),
            ann("p1", "Initech supplies widgets.", "t", page=0),
            Annotation(id="u", raw_text="widgets", label="Product", parent_id="p1"),
        ],
    )
    assert index.text_is_synthetic
    assert index.text == (
        "SUPPLY AGREEMENT\n\nInitech supplies widgets.\n\nPrices are fixed for two years."
    )
    start, end = index.span("u")
    assert index.text[start:end] == "widgets"
    # The title's span is its own text only, so it does not cover the match.
    assert [a.id for a in index.annotations_covering(start, end)] == ["u", "p1"]


def test_subtree_text_skips_text_already_carried_by_an_ancestor():
    index = DocumentIndex(
        DOC,
        [
            ann("sec", "2. Term The agreement lasts five years."),
            ann("para", "The agreement lasts five years.", "sec"),
            ann("sub", "Renewal is automatic.", "sec"),
        ],
        "2. Term The agreement lasts five years. Renewal is automatic.",
    )
    text, truncated = index.subtree_text("sec")
    assert text == "2. Term The agreement lasts five years.\nRenewal is automatic."
    assert not truncated
    assert index.subtree_text("sec", max_chars=7) == ("2. Term", True)


def test_search_ranks_rare_terms_and_phrases(nda_index):
    # "governing law" must reach "governed by the laws" (suffix stemming).
    hits = nda_index.search("governing law delaware")
    assert hits[0][0].id == "a-s3-1"
    assert {a.id for a, _ in hits[:3]} >= {"a-s3-1", "a-gl-clause", "a-s3"}
    parties = nda_index.search("parties")
    assert parties and "party" in parties[0][0].raw_text
    phrase = nda_index.search("State of Delaware")
    assert phrase[0][1] > 2  # verbatim phrase bonus applied
    # A stopword-only query falls back to its words rather than to nothing.
    assert nda_index.search("the of and")
    assert nda_index.search("") == []
    assert nda_index.search("zebra") == []


def test_search_filters(nda_index):
    labelled = nda_index.search("delaware", label="governing law")
    assert [a.id for a, _ in labelled] == ["a-gl-clause"]
    structural = nda_index.search("delaware", structural=True)
    assert all(a.structural for a, _ in structural)
    assert {a.id for a, _ in structural} >= {"a-preamble", "a-s3-1"}
    assert len(nda_index.search("party", limit=1)) == 1


def test_label_counts(nda_index):
    assert nda_index.label_counts["Paragraph"] == 6
    assert nda_index.label_counts["Governing Law Clause"] == 1
