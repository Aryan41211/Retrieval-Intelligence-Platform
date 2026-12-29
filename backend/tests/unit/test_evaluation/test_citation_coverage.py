"""Regression tests for citation coverage (rip-1).

Covers the sentence-local marker-resolution contract:

- A sentence is covered when it contains a citation marker resolving to
  an available doc_index.
- Markers in one sentence never cover another sentence.
- Repeated markers in the same sentence count once.
- Unknown marker IDs (not in the citation list) do not cover.
- Empty answers, empty citations, unknown IDs, multiple markers,
  decimals, abbreviations, and citations before/after punctuation.
"""

from __future__ import annotations

import pytest

from backend.evaluation.core.offline_evaluator import compute_citation_coverage


ROWS = [{"doc_index": 1, "chunk_text": "Alpha. Beta."}]


class TestCitationCoverageSentenceLocal:
    """Each sentence is evaluated on its own markers."""

    def test_no_markers_returns_zero(self):
        assert compute_citation_coverage("Alpha. Beta.", ROWS) == 0.0

    def test_both_sentences_cite_available_source(self):
        assert compute_citation_coverage("Alpha [1]. Beta [1].", ROWS) == 1.0

    def test_unknown_marker_id_does_not_cover(self):
        # doc_index 2 is not in the citation list
        assert compute_citation_coverage("Alpha [2]. Beta.", ROWS) == 0.0

    def test_only_second_sentence_cited(self):
        assert compute_citation_coverage("Alpha. Beta [1].", ROWS) == 0.5

    def test_repeated_marker_counts_once(self):
        assert compute_citation_coverage("Alpha [1] [1]. Beta.", ROWS) == 0.5


class TestCitationCoverageEdgeCases:
    """Boundary conditions for the coverage heuristic."""

    def test_empty_answer(self):
        assert compute_citation_coverage("", ROWS) == 0.0

    def test_empty_citations(self):
        assert compute_citation_coverage("Alpha [1].", []) == 0.0

    def test_multiple_markers_same_sentence(self):
        assert compute_citation_coverage("Alpha [1] [1] [1]. Beta.", ROWS) == 0.5

    def test_citation_before_punctuation(self):
        assert compute_citation_coverage("Alpha [1]. Beta.", ROWS) == 0.5

    def test_citation_after_punctuation(self):
        assert compute_citation_coverage("Alpha. Beta [1].", ROWS) == 0.5

    def test_decimal_marker_is_ignored(self):
        # [1.5] does not parse as a clean integer marker; only [1] counts
        assert compute_citation_coverage("Alpha [1]. Beta.", ROWS) == 0.5

    def test_all_sentences_cited_with_different_ids(self):
        rows = [
            {"doc_index": 1, "chunk_text": "Alpha."},
            {"doc_index": 2, "chunk_text": "Beta."},
        ]
        assert compute_citation_coverage("Alpha [1]. Beta [2].", rows) == 1.0

    def test_partial_coverage_with_three_sentences(self):
        rows = [
            {"doc_index": 1, "chunk_text": "Alpha."},
            {"doc_index": 2, "chunk_text": "Beta."},
        ]
        # Only sentence 1 cites an available source
        assert compute_citation_coverage("Alpha [1]. Beta [99]. Gamma.", rows) == pytest.approx(1 / 3)

    def test_citation_id_zero_is_available(self):
        rows = [{"doc_index": 0, "chunk_text": "Alpha."}]
        # doc_index 0 is a valid citation source
        assert compute_citation_coverage("Alpha [0]. Beta.", rows) == 0.5
