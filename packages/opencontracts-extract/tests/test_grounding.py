from __future__ import annotations

from oc_extract import grounding
from oc_extract.constants import MAX_GROUNDABLE_STRINGS
from oc_extract.grounding import (
    MatchType,
    NormalizedText,
    align_text_to_document,
    extract_groundable_strings,
    ground_value,
)

CLAUSE = (
    "3.1 This Agreement shall be governed by the laws of the State of "
    "Delaware, without regard to its conflict of laws principles."
)


def test_exact_match_reports_offsets():
    [hit] = align_text_to_document(["the State of Delaware"], CLAUSE)
    assert hit.match_type is MatchType.EXACT
    assert CLAUSE[hit.char_start : hit.char_end] == "the State of Delaware"
    assert hit.match_quality == 1.0


def test_normalized_match_survives_case_and_line_breaks():
    document = "governed by the laws of the\n   State   of\nDelaware, without"
    [hit] = align_text_to_document(["The State of Delaware"], document)
    assert hit.match_type is MatchType.NORMALIZED
    assert hit.matched_text == "the\n   State   of\nDelaware"
    assert document[hit.char_start : hit.char_end] == hit.matched_text


def test_fuzzy_match_tolerates_small_paraphrase():
    [hit] = align_text_to_document(
        ["governed by the laws of the State of Delawere without regard"], CLAUSE
    )
    assert hit.match_type is MatchType.FUZZY
    assert hit.match_quality >= 0.75
    assert "Delaware" in hit.matched_text


def test_fuzzy_is_skipped_without_an_anchor_ngram():
    assert align_text_to_document(["completely unrelated words in a row"], CLAUSE) == []


def test_fuzzy_respects_document_length_cap(monkeypatch):
    monkeypatch.setattr(grounding, "MAX_DOC_LENGTH_FOR_FUZZY", 10)
    assert align_text_to_document(["laws of the State of Delawere"], CLAUSE) == []


def test_short_queries_and_empty_documents_are_ignored():
    assert align_text_to_document(["law"], CLAUSE) == []
    [hit] = align_text_to_document(["law"], CLAUSE, min_query_length=3)
    assert hit.matched_text == "law"
    assert align_text_to_document(["the State of Delaware"], "") == []


def test_anchor_ngram_is_case_insensitive_on_the_raw_document():
    doc = "The cat sat on the mat very quietly today."
    assert grounding._has_anchor_ngram("the cat sat on a different surface", doc)
    assert not grounding._has_anchor_ngram("completely unrelated words in here", doc)
    assert grounding._has_anchor_ngram("two words", doc)  # shorter than the n-gram
    assert grounding._has_anchor_ngram("anything", doc, n=0)
    assert grounding._has_anchor_ngram(
        "the cat sat on", "IGNORED", doc_lower=doc.lower()
    )


def test_normalized_text_find_honours_the_start_offset():
    text = "Term. Term of years.\n\nTerm  OF years again"
    normalized = NormalizedText(text)
    first = normalized.find("term of years")
    second = normalized.find("term of years", start=first[1])
    assert text[first[0] : first[1]] == "Term of years"
    assert text[second[0] : second[1]] == "Term  OF years"
    assert normalized.find("absent phrase") is None
    assert normalized.find("   ") is None


def test_groundable_strings_skip_numbers_booleans_and_short_values():
    data = {
        "parties": ["Acme Corporation", "Acme Corporation", "Globex Industries LLC"],
        "count": "2",
        "amount": "1,500.00",
        "flag": "Yes",
        "short": "NY",
        "nested": [{"law": "the State of Delaware"}],
    }
    assert extract_groundable_strings(data) == [
        "Acme Corporation",
        "Globex Industries LLC",
        "the State of Delaware",
    ]


def test_groundable_strings_are_capped():
    values = [f"distinct value number {i}" for i in range(MAX_GROUNDABLE_STRINGS + 10)]
    assert len(extract_groundable_strings(values)) == MAX_GROUNDABLE_STRINGS


def test_ground_value_maps_spans_to_the_most_specific_annotation(nda_index):
    spans = ground_value(["Globex Industries LLC", "the State of Delaware"], nda_index)
    by_text = {span.query_text: span for span in spans}
    assert by_text["Globex Industries LLC"].annotation_ids[0] == "a-preamble"
    # The corpus label is nested inside the paragraph, so it is more specific.
    assert by_text["the State of Delaware"].annotation_ids[:2] == [
        "a-gl-clause",
        "a-s3-1",
    ]
    assert ground_value(True, nda_index) == []
