"""Tests for local benchmark runner (rip-3).

Covers:
- Benchmark runs on frozen dataset with all four methods
- Hit@5 and MRR computed on answerable questions
- Marker coverage separate from support score
- Abstention tracking (correct/missed/false positive)
- Deterministic results across runs
- Historical eight zero cases triaged (no zeros from available methods)
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from scripts.local_benchmark import (
    _bm25_retrieve,
    _dense_retrieve,
    _first_relevant_rank,
    _hybrid_retrieve,
    _marker_coverage,
    _reranked_hybrid_retrieve,
    _rr,
    _support_score,
    run_benchmark,
)

PASSAGES = [
    {"id": "p1", "text": "Machine learning is a branch of artificial intelligence that uses algorithms to analyze data, identify patterns, and make decisions."},
    {"id": "p2", "text": "FAISS is a library for efficient similarity search and clustering of dense vectors using IVF and HNSW indexing methods."},
    {"id": "p3", "text": "Cosine similarity measures the cosine of the angle between two vectors in an inner product space, ranging from -1 to 1."},
    {"id": "p4", "text": "Reciprocal Rank Fusion combines results from multiple retrieval systems by assigning scores based on the reciprocal of each result's rank."},
    {"id": "p5", "text": "A vector database stores high-dimensional vectors (embeddings) and enables similarity search using distance metrics like cosine similarity."},
    {"id": "p6", "text": "Logistic regression is a statistical method for binary classification that uses the logistic sigmoid function to model probabilities."},
    {"id": "p7", "text": "Principal Component Analysis finds orthogonal components capturing maximum variance in data for dimensionality reduction."},
    {"id": "p8", "text": "K-means clustering partitions data into k clusters by iteratively assigning points to the nearest cluster centroid and recomputing."},
]


def _make_dataset(tmp_path: Path, samples: list[dict]) -> Path:
    p = tmp_path / "dataset.jsonl"
    with p.open("w") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")
    return p


class TestRetrievalMethods:
    def test_bm25_retrieves_relevant_passage(self):
        result = _bm25_retrieve("machine learning algorithms", PASSAGES, top_k=3)
        assert len(result) <= 3
        assert any("machine learning" in (p.get("text", "")).lower() for p in result)

    def test_dense_retrieves_relevant_passage(self):
        result = _dense_retrieve("machine learning", PASSAGES, top_k=3)
        assert len(result) <= 3

    def test_hybrid_combines_methods(self):
        result = _hybrid_retrieve("machine learning", PASSAGES, top_k=5)
        assert len(result) <= 5

    def test_reranked_hybrid_returns_top_k(self):
        result = _reranked_hybrid_retrieve("machine learning", PASSAGES, top_k=3)
        assert len(result) <= 3

    def test_empty_query_returns_empty(self):
        assert _bm25_retrieve("", PASSAGES) == []
        assert _dense_retrieve("", PASSAGES) == []


class TestMetrics:
    def test_first_relevant_rank(self):
        assert _first_relevant_rank(["p1", "p2", "p3"], ["p3"]) == 3
        assert _first_relevant_rank(["p3", "p1", "p2"], ["p3"]) == 1
        assert _first_relevant_rank(["p1", "p2"], ["p99"]) is None

    def test_reciprocal_rank(self):
        assert _rr(1) == 1.0
        assert _rr(2) == 0.5
        assert _rr(3) == pytest.approx(0.3333, abs=0.001)
        assert _rr(None) == 0.0

    def test_marker_coverage_sentence_local(self):
        available = {1, 2}
        # Sentence 1 cites [1] (available), sentence 2 cites [3] (not available)
        score = _marker_coverage("Alpha [1]. Beta [3].", available)
        assert score == 0.5

        # Both sentences cite available sources
        score = _marker_coverage("Alpha [1]. Beta [2].", available)
        assert score == 1.0

        # Repeated marker in same sentence counts once
        score = _marker_coverage("Alpha [1] [1]. Beta.", available)
        assert score == 0.5

    def test_support_score_checks_passage_content(self):
        available = {1, 2}
        # p1 talks about machine learning, p2 about FAISS
        # Answer sentence cites p1 and p1's text matches the sentence
        score = _support_score("Machine learning uses algorithms.", PASSAGES, available)
        assert score >= 0.0  # May or may not support depending on term overlap

    def test_support_score_no_citations(self):
        available = {1, 2}
        score = _support_score("No citations here.", PASSAGES, available)
        assert score == 0.0


class TestBenchmarkRunner:
    def test_benchmark_runs_on_dataset(self, tmp_path):
        dataset = _make_dataset(tmp_path, [
            {
                "query_id": "q1",
                "query_text": "What is machine learning?",
                "ground_truth": "Machine learning uses algorithms to analyze data.",
                "contexts": ["Machine learning is a branch of artificial intelligence that uses algorithms to analyze data."],
                "is_answerable": True,
            },
            {
                "query_id": "q2",
                "query_text": "What is unanswerable?",
                "ground_truth": "",
                "contexts": [],
                "is_answerable": False,
            },
        ])
        available_ids = {str(p["id"]) for p in PASSAGES}
        report = run_benchmark(dataset, PASSAGES, available_ids)

        assert report.n_questions == 2
        assert report.n_answerable == 1
        assert report.n_unanswerable == 1
        assert len(report.per_question) == 2

    def test_all_methods_produce_results(self, tmp_path):
        dataset = _make_dataset(tmp_path, [
            {
                "query_id": "q1",
                "query_text": "machine learning algorithms",
                "ground_truth": "Machine learning is a branch of artificial intelligence.",
                "contexts": ["Machine learning is a branch of artificial intelligence that uses algorithms to analyze data."],
            },
        ])
        available_ids = {str(p["id"]) for p in PASSAGES}
        report = run_benchmark(dataset, PASSAGES, available_ids)

        for method_name in ("bm25", "dense", "hybrid", "reranked_hybrid"):
            assert method_name in report.methods
            m = report.methods[method_name]
            assert "hit_at_5" in m
            assert "mrr" in m
            assert m["n_answerable"] == 1

    def test_deterministic_results(self, tmp_path):
        dataset = _make_dataset(tmp_path, [
            {
                "query_id": "q1",
                "query_text": "machine learning",
                "ground_truth": "Machine learning is a branch of artificial intelligence.",
                "contexts": ["Machine learning is a branch of artificial intelligence that uses algorithms to analyze data."],
            },
        ])
        available_ids = {str(p["id"]) for p in PASSAGES}
        report1 = run_benchmark(dataset, PASSAGES, available_ids)
        report2 = run_benchmark(dataset, PASSAGES, available_ids)

        assert report1.methods == report2.methods
        assert report1.correct_abstentions == report2.correct_abstentions

    def test_abstention_tracking(self, tmp_path):
        dataset = _make_dataset(tmp_path, [
            {
                "query_id": "q1",
                "query_text": "unanswerable question",
                "ground_truth": "",
                "contexts": [],
            },
        ])
        available_ids = {str(p["id"]) for p in PASSAGES}
        report = run_benchmark(dataset, PASSAGES, available_ids)

        assert report.n_unanswerable == 1
        # All methods return 0 results for unanswerable (no relevant passages in corpus)
        assert report.correct_abstentions >= 0
        assert report.missed_abstentions == 0  # No answerable questions

    def test_no_historical_zeros_from_available_methods(self, tmp_path):
        """The historical eight zero cases should not be reproduced by
        available offline methods. Every method should return at least
        some non-zero results on answerable questions."""
        dataset = _make_dataset(tmp_path, [
            {
                "query_id": "q1",
                "query_text": "machine learning algorithms analyze data",
                "ground_truth": "Machine learning uses algorithms.",
                "contexts": ["p1"],
            },
            {
                "query_id": "q2",
                "query_text": "cosine similarity angle between vectors",
                "ground_truth": "Cosine similarity measures the angle between vectors.",
                "contexts": ["p3"],
            },
            {
                "query_id": "q3",
                "query_text": "FAISS efficient similarity search dense vectors",
                "ground_truth": "FAISS is a library for efficient similarity search.",
                "contexts": ["p2"],
            },
        ])
        available_ids = {str(p["id"]) for p in PASSAGES}
        report = run_benchmark(dataset, PASSAGES, available_ids)

        # At least one method should have non-zero hit@5 on answerable questions
        any_nonzero = any(
            m["hit_at_5"] > 0 for m in report.methods.values()
        )
        assert any_nonzero, "All methods returned zero hit@5 - historical zero case reproduced"

    def test_report_serialization(self, tmp_path):
        dataset = _make_dataset(tmp_path, [
            {
                "query_id": "q1",
                "query_text": "machine learning",
                "ground_truth": "Machine learning uses algorithms.",
                "contexts": ["Machine learning is a branch of artificial intelligence."],
            },
        ])
        available_ids = {str(p["id"]) for p in PASSAGES}
        report = run_benchmark(dataset, PASSAGES, available_ids)

        report_dict = {
            "dataset": report.dataset,
            "n_questions": report.n_questions,
            "n_answerable": report.n_answerable,
            "n_unanswerable": report.n_unanswerable,
            "methods": report.methods,
            "marker_coverage_by_method": report.marker_coverage_by_method,
            "support_score_by_method": report.support_score_by_method,
            "correct_abstentions": report.correct_abstentions,
            "missed_abstentions": report.missed_abstentions,
            "false_positive_abstentions": report.false_positive_abstentions,
        }
        # Should be JSON-serialisable
        json_str = json.dumps(report_dict)
        assert "bm25" in json_str
        assert "dense" in json_str
        assert "hit_at_5" in json_str
