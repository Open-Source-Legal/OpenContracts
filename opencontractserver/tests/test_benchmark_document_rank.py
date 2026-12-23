from types import SimpleNamespace
from unittest.mock import Mock, patch

from opencontractserver.benchmarks.metrics import document_probe_scores
from opencontractserver.benchmarks.retrieval import RetrievalResult
from opencontractserver.benchmarks.runner import _evaluate


def score(documents, k=3):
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
    cell.sources.all.return_value = []
    gold = {"gold_spans": [(10, 20)]}
    loaded = Mock(
        datacells=[cell], corpus=SimpleNamespace(id=1), gold_by_datacell_id={1: gold}
    )
    hits = RetrievalResult(
        annotation_ids=list(range(len(documents))),
        spans=[(10, 20)] * len(documents),
        similarity_scores=[1.0] * len(documents),
        document_ids=list(documents),
    )
    with patch("opencontractserver.benchmarks.runner.Datacell") as model, patch(
        "opencontractserver.benchmarks.runner.probe_retrieval", return_value=hits
    ):
        queryset = (
            model.objects.select_related.return_value.prefetch_related.return_value
        )
        queryset.filter.return_value = [cell]
        return _evaluate(loaded=loaded, top_k=k, user_id=1, corpus_wide=True)[0]


def test_wrong_document_keeps_its_rank_but_cannot_hit():
    row = score([7, 42], k=1)
    assert row.probe_recall_at_k == 0
    assert row.probe_precision_at_k == 0
    assert row.retrieved_spans == [(10, 20), (10, 20)]


def test_union_is_per_document_and_precision_counts_every_hit():
    row = score([7, 7, 42])
    assert row.probe_char_iou == 0.5
    assert row.probe_precision_at_k == 1 / 3
    assert row.probe_recall_at_k == 1


def test_unknown_provenance_cannot_score():
    row = score([None])
    assert row.probe_char_iou == row.probe_recall_at_k == row.probe_precision_at_k == 0


def test_duplicate_target_hits_preserve_single_document_semantics():
    row = score([42, 42])
    assert row.probe_char_iou == row.probe_recall_at_k == row.probe_precision_at_k == 1


def test_partial_overlap_and_off_target_union():
    recall, precision, iou = document_probe_scores(
        [(0, 10), (5, 15), (5, 15)], [7, 7, 42], 42, [(10, 20)], 3
    )
    assert (recall, precision) == (1, 1 / 3)
    assert iou == 5 / 30


def test_empty_probe_and_zero_cutoff():
    assert document_probe_scores([], [], 42, [(1, 2)], 5) == (0, 0, 0)
    assert document_probe_scores([(1, 2)], [42], 42, [(1, 2)], 0) == (0, 0, 1)
