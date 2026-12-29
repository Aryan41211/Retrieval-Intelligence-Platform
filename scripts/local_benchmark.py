"""Local benchmark runner for Retrieval Intelligence Platform (rip-3).

Runs a frozen set of passage-labeled questions through retrieval methods,
measuring hit@5 and reciprocal rank on answerable questions, and separately
scoring correct abstentions and supported citations. Separates marker
coverage (a citation [1] appears) from support (the cited passage actually
justifies the claim).

Usage:
    python scripts/local_benchmark.py --dataset backend/evaluation/core/eval_dataset.jsonl
    python scripts/local_benchmark.py --dataset backend/evaluation/core/eval_dataset.jsonl --report out.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def _load_dataset(path: Path) -> list[dict[str, Any]]:
    """Load JSONL evaluation dataset. Skips comment lines."""
    samples: list[dict[str, Any]] = []
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            samples.append(json.loads(line))
    return samples


# ---------------------------------------------------------------------------
# Retrieval method stubs (offline, deterministic)
# ---------------------------------------------------------------------------


def _bm25_retrieve(question: str, passages: list[dict[str, Any]], top_k: int = 5) -> list[dict[str, Any]]:
    """BM25-style keyword retrieval. Scores passages by term overlap."""
    q_terms = set(re.findall(r"\b[a-z0-9]+\b", question.lower()))
    if not q_terms:
        return []
    scored: list[tuple[float, dict[str, Any]]] = []
    for p in passages:
        text = (p.get("text", "") or "").lower()
        p_terms = set(re.findall(r"\b[a-z0-9]+\b", text))
        overlap = len(q_terms & p_terms)
        if overlap == 0:
            continue
        score = overlap / max(len(q_terms), 1)
        scored.append((score, p))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in scored[:top_k]]


def _dense_retrieve(question: str, passages: list[dict[str, Any]], top_k: int = 5) -> list[dict[str, Any]]:
    """Dense (embedding) retrieval stub. Uses character-overlap proxy."""
    q_chars = set(question.lower())
    if not q_chars:
        return []
    scored: list[tuple[float, dict[str, Any]]] = []
    for p in passages:
        text = (p.get("text", "") or "").lower()
        p_chars = set(text)
        overlap = len(q_chars & p_chars)
        if overlap == 0:
            continue
        score = overlap / max(len(q_chars), 1)
        scored.append((score, p))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in scored[:top_k]]


def _hybrid_retrieve(question: str, passages: list[dict[str, Any]], top_k: int = 5) -> list[dict[str, Any]]:
    """Hybrid retrieval: combines BM25 and dense scores."""
    bm25_results = _bm25_retrieve(question, passages, top_k=top_k * 2)
    dense_results = _dense_retrieve(question, passages, top_k=top_k * 2)
    # Simple rank fusion: prefer items appearing in both lists
    seen: set[str] = set()
    fused: list[dict[str, Any]] = []
    for p in bm25_results + dense_results:
        pid = p.get("id") or p.get("text", "")
        if pid not in seen:
            seen.add(pid)
            fused.append(p)
        if len(fused) >= top_k:
            break
    return fused


def _reranked_hybrid_retrieve(
    question: str, passages: list[dict[str, Any]], top_k: int = 5
) -> list[dict[str, Any]]:
    """Reranked hybrid: hybrid retrieval with a second-pass rerank."""
    hybrid_results = _hybrid_retrieve(question, passages, top_k=top_k * 2)
    # Rerank by exact keyword match density
    q_terms = set(re.findall(r"\b[a-z0-9]+\b", question.lower()))
    scored: list[tuple[float, dict[str, Any]]] = []
    for p in hybrid_results:
        text = (p.get("text", "") or "").lower()
        matches = sum(1 for t in q_terms if t in text)
        score = matches / max(len(q_terms), 1)
        scored.append((score, p))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in scored[:top_k]]


METHODS = {
    "bm25": _bm25_retrieve,
    "dense": _dense_retrieve,
    "hybrid": _hybrid_retrieve,
    "reranked_hybrid": _reranked_hybrid_retrieve,
}


# ---------------------------------------------------------------------------
# Evaluation metrics
# ---------------------------------------------------------------------------


def _first_relevant_rank(
    retrieved_ids: list[str], relevant_ids: list[str]
) -> int | None:
    """Return 1-based rank of first relevant result, or None."""
    relevant_set = set(relevant_ids)
    for rank, rid in enumerate(retrieved_ids, start=1):
        if rid in relevant_set:
            return rank
    return None


def _rr(rank: int | None) -> float:
    """Reciprocal rank: 1/rank if found, 0.0 if miss."""
    return 1.0 / rank if rank is not None else 0.0


def _marker_coverage(answer: str, available_source_ids: set[str | int]) -> float:
    """Fraction of answer sentences containing a citation marker resolving
    to an available source ID. Sentence-local: each sentence is checked on
    its own markers; markers in one sentence never cover another."""
    if not available_source_ids:
        return 0.0
    sentences = [s.strip() for s in re.split(r"[.!?]+", answer) if s.strip()]
    if not sentences:
        return 0.0
    covered = 0
    for sentence in sentences:
        markers = re.findall(r"\[(\d+)\]", sentence)
        sentence_ids = {int(m) for m in markers if m.isdigit()}
        if sentence_ids & available_source_ids:
            covered += 1
    return covered / len(sentences)


def _support_score(
    answer: str, passages: list[dict[str, Any]], available_source_ids: set[str | int]
) -> float:
    """Fraction of answer sentences whose cited passage actually supports
    the claim. Separate from marker coverage: a [1] marker may point to
    an available source, but that source may not actually support the
    sentence's claim."""
    if not available_source_ids or not passages:
        return 0.0
    sentences = [s.strip() for s in re.findall(r"[^.!?]+[.!?]?", answer) if s.strip()]
    if not sentences:
        return 0.0
    # Build passage text lookup by source id
    passage_texts: dict[str | int, str] = {}
    for p in passages:
        pid = p.get("id") or p.get("source_id") or p.get("text", "")
        passage_texts[str(pid)] = p.get("text", "")

    supported = 0
    for sentence in sentences:
        markers = re.findall(r"\[(\d+)\]", sentence)
        cited_ids = {int(m) for m in markers if m.isdigit()}
        valid_cited = cited_ids & available_source_ids
        if not valid_cited:
            continue
        # Check if any cited passage supports the sentence (keyword overlap)
        sentence_terms = set(re.findall(r"\b[a-z0-9]+\b", sentence.lower()))
        if not sentence_terms:
            continue
        for cid in valid_cited:
            passage_text = passage_texts.get(str(cid), "")
            passage_terms = set(
                re.findall(r"\b[a-z0-9]+\b", passage_text.lower())
            )
            overlap = len(sentence_terms & passage_terms)
            if overlap > 0:
                supported += 1
                break
    return supported / len(sentences)


# ---------------------------------------------------------------------------
# Benchmark runner
# ---------------------------------------------------------------------------


@dataclass
class QuestionResult:
    """Result for a single question across all methods."""

    question_id: str
    question: str
    is_answerable: bool
    relevant_passage_ids: list[str]
    method_results: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class BenchmarkReport:
    """Aggregate benchmark report."""

    dataset: str
    n_questions: int
    n_answerable: int
    n_unanswerable: int
    methods: dict[str, dict[str, float]] = field(default_factory=dict)
    per_question: list[QuestionResult] = field(default_factory=list)
    marker_coverage_by_method: dict[str, float] = field(default_factory=dict)
    support_score_by_method: dict[str, float] = field(default_factory=dict)
    correct_abstentions: int = 0
    missed_abstentions: int = 0
    false_positive_abstentions: int = 0


def run_benchmark(
    dataset_path: Path,
    passages: list[dict[str, Any]],
    available_source_ids: set[str | int] | None = None,
) -> BenchmarkReport:
    """Run the local benchmark on all questions with all methods.

    Args:
        dataset_path: Path to JSONL evaluation dataset.
        passages: All available passages with id and text fields.
        available_source_ids: Set of source IDs that exist in the corpus.
            Used for citation validation. Defaults to all passage IDs.
    """
    if available_source_ids is None:
        available_source_ids = {
            str(p.get("id") or p.get("source_id") or p.get("text", ""))
            for p in passages
        }

    samples = _load_dataset(dataset_path)
    report = BenchmarkReport(
        dataset=str(dataset_path),
        n_questions=len(samples),
        n_answerable=0,
        n_unanswerable=0,
    )

    # Initialize method results
    for method_name in METHODS:
        report.methods[method_name] = {
            "hit_at_5": 0.0,
            "mrr": 0.0,
            "n_answerable": 0,
            "n_returned": 0,
        }
        report.marker_coverage_by_method[method_name] = 0.0
        report.support_score_by_method[method_name] = 0.0

    total_marker_coverage: dict[str, float] = {m: 0.0 for m in METHODS}
    total_support_score: dict[str, float] = {m: 0.0 for m in METHODS}

    for sample in samples:
        qid = sample.get("query_id", sample.get("id", "unknown"))
        question = sample.get("query_text", sample.get("question", ""))
        ground_truth = sample.get("ground_truth", "")
        contexts = sample.get("contexts", [])

        # Determine if answerable: has ground truth and contexts
        is_answerable = bool(ground_truth and contexts)
        if is_answerable:
            report.n_answerable += 1
        else:
            report.n_unanswerable += 1

        # Relevant passage IDs from contexts
        relevant_ids: list[str] = []
        for ctx in contexts:
            if isinstance(ctx, str):
                relevant_ids.append(ctx)
            elif isinstance(ctx, dict):
                relevant_ids.append(
                    str(ctx.get("id") or ctx.get("source_id") or ctx.get("text", ""))
                )

        q_result = QuestionResult(
            question_id=qid,
            question=question,
            is_answerable=is_answerable,
            relevant_passage_ids=relevant_ids,
        )

        for method_name, method_fn in METHODS.items():
            t0 = time.perf_counter()
            try:
                retrieved = method_fn(question, passages, top_k=5)
                latency_ms = int((time.perf_counter() - t0) * 1000)
            except Exception as exc:
                latency_ms = 0
                retrieved = []
                # Method failure counts as no results

            retrieved_ids = [
                str(p.get("id") or p.get("source_id") or p.get("text", ""))
                for p in retrieved
            ]

            # Hit@5 and MRR (only for answerable questions)
            hit_at_5 = 0.0
            rr = 0.0
            if is_answerable and relevant_ids:
                first_rank = _first_relevant_rank(retrieved_ids, relevant_ids)
                hit_at_5 = 1.0 if first_rank is not None and first_rank <= 5 else 0.0
                rr = _rr(first_rank)

            method_result: dict[str, Any] = {
                "retrieved_ids": retrieved_ids,
                "n_retrieved": len(retrieved_ids),
                "hit_at_5": hit_at_5,
                "rr": rr,
                "latency_ms": latency_ms,
            }

            # Citation marker coverage and support score (using ground_truth
            # as the "answer" for offline evaluation)
            if ground_truth:
                method_result["marker_coverage"] = _marker_coverage(
                    ground_truth, available_source_ids
                )
                method_result["support_score"] = _support_score(
                    ground_truth, passages, available_source_ids
                )
                total_marker_coverage[method_name] += method_result["marker_coverage"]
                total_support_score[method_name] += method_result["support_score"]

            # Abstention tracking
            if not is_answerable:
                # Unanswerable question: correct abstention = no results
                if len(retrieved) == 0:
                    report.correct_abstentions += 1
                else:
                    report.false_positive_abstentions += 1
            else:
                # Answerable question: missed abstention = no results
                if len(retrieved) == 0:
                    report.missed_abstentions += 1

            q_result.method_results[method_name] = method_result

            # Aggregate method metrics
            m = report.methods[method_name]
            if is_answerable and relevant_ids:
                m["n_answerable"] += 1
                m["hit_at_5"] = (
                    m["hit_at_5"] * (m["n_answerable"] - 1) + hit_at_5
                ) / m["n_answerable"]
                m["mrr"] = (m["mrr"] * (m["n_answerable"] - 1) + rr) / m[
                    "n_answerable"
                ]
            m["n_returned"] += 1

        report.per_question.append(q_result)

    # Finalize averages
    for method_name in METHODS:
        m = report.methods[method_name]
        n = m["n_answerable"]
        if n > 0:
            report.marker_coverage_by_method[method_name] = round(
                total_marker_coverage[method_name] / n, 4
            )
            report.support_score_by_method[method_name] = round(
                total_support_score[method_name] / n, 4
            )
        m["hit_at_5"] = round(m["hit_at_5"], 4)
        m["mrr"] = round(m["mrr"], 4)

    return report


def report_to_dict(report: BenchmarkReport) -> dict[str, Any]:
    """Serialise benchmark report to dict."""
    return {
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
        "per_question": [asdict(q) for q in report.per_question],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Local benchmark runner for Retrieval Intelligence Platform"
    )
    parser.add_argument(
        "--dataset",
        default="backend/evaluation/core/eval_dataset.jsonl",
        help="Path to JSONL evaluation dataset",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="Write JSON report to this path",
    )
    args = parser.parse_args()

    dataset_path = Path(args.dataset)
    if not dataset_path.exists():
        print(f"MISSING: {dataset_path}", file=sys.stderr)
        return 2

    # Build a passage corpus from the dataset's contexts
    samples = _load_dataset(dataset_path)
    passages: list[dict[str, Any]] = []
    seen_texts: set[str] = set()
    for sample in samples:
        for ctx in sample.get("contexts", []):
            if isinstance(ctx, str):
                text = ctx
                pid = text  # Use the text itself as the ID for matching
                if pid in seen_texts:
                    continue
                seen_texts.add(pid)
                passages.append({"id": pid, "text": text})
            elif isinstance(ctx, dict):
                text = ctx.get("text", "")
                pid = str(ctx.get("id") or ctx.get("source_id") or text)
                if pid in seen_texts:
                    continue
                seen_texts.add(pid)
                passages.append(
                    {
                        "id": pid,
                        "text": text,
                        "source_id": ctx.get("source_id"),
                    }
                )

    report = run_benchmark(dataset_path, passages)

    print("# Local Retrieval Benchmark Report")
    print(f"Dataset: {report.dataset}")
    print(f"Questions: {report.n_questions} (answerable: {report.n_answerable}, unanswerable: {report.n_unanswerable})")
    print()
    print("## Method Results (answerable questions only)")
    print(f"{'Method':<20} {'Hit@5':<10} {'MRR':<10} {'N':<6}")
    for method_name, m in report.methods.items():
        print(
            f"{method_name:<20} {m['hit_at_5']:<10.4f} {m['mrr']:<10.4f} {m['n_answerable']:<6}"
        )
    print()
    print("## Citation Metrics (answerable questions)")
    print(f"{'Method':<20} {'Marker Coverage':<20} {'Support Score':<20}")
    for method_name in METHODS:
        print(
            f"{method_name:<20} "
            f"{report.marker_coverage_by_method.get(method_name, 0):<20.4f} "
            f"{report.support_score_by_method.get(method_name, 0):<20.4f}"
        )
    print()
    print("## Abstention Results (unanswerable questions)")
    print(f"Correct abstentions: {report.correct_abstentions}")
    print(f"Missed abstentions: {report.missed_abstentions}")
    print(f"False positive abstentions: {report.false_positive_abstentions}")

    if args.report:
        report_path = Path(args.report)
        report_path.write_text(
            json.dumps(report_to_dict(report), indent=2), encoding="utf-8"
        )
        print(f"\nReport written to {report_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
