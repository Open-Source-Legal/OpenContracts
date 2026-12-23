from types import SimpleNamespace
from unittest.mock import Mock, patch

from opencontractserver.benchmarks.metrics import contains_verbatim_span
from opencontractserver.benchmarks.retrieval import RetrievalResult
from opencontractserver.benchmarks.runner import _evaluate


def score(quotes):
    cell = SimpleNamespace(
        id=1,
        document_id=42,
        column=SimpleNamespace(query="rent"),
        data={},
        completed=None,
        failed=None,
        llm_call_log=[],
        sources=Mock(),
    )
    cell.sources.all.return_value = [
        SimpleNamespace(raw_text=text, json={}, document_id=42) for text in quotes
    ]
    gold = {
        "gold_answer": "tenant must pay rent within thirty days of receiving formal written notice",
        "gold_spans": [(10, 20)],
    }
    loaded = Mock(
        datacells=[cell], corpus=SimpleNamespace(id=1), gold_by_datacell_id={1: gold}
    )
    hits = RetrievalResult([], [], [], [])
    with patch("opencontractserver.benchmarks.runner.Datacell") as model, patch(
        "opencontractserver.benchmarks.runner.probe_retrieval", return_value=hits
    ):
        queryset = (
            model.objects.select_related.return_value.prefetch_related.return_value
        )
        queryset.filter.return_value = [cell]
        return _evaluate(loaded=loaded, top_k=3, user_id=1, corpus_wide=True)[0]


def test_two_disjoint_sources_do_not_make_a_verbatim_quote():
    parts = [
        "tenant must pay rent within thirty",
        "days of receiving formal written notice",
    ]
    assert score(quotes=parts).citation_text_contains_gold_span == 0
    assert (
        score(quotes=["irrelevant", " ".join(parts)]).citation_text_contains_gold_span
        == 1
    )


def test_partial_words_cannot_complete_a_quote():
    gold = "tenant owes rent"
    for text in ("subtenant owes rent", "tenant owes rental"):
        assert contains_verbatim_span(text, gold, min_consecutive_tokens=3) == 0
    assert (
        contains_verbatim_span("The tenant owes RENT.", gold, min_consecutive_tokens=3)
        == 1
    )


def test_short_gold_is_never_a_default_window():
    assert contains_verbatim_span("term of lease", "term of lease") == 0
