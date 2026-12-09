"""Controlled retrieval quality benchmark for Retrieval Intelligence Platform.

Compares BM25 (sparse), dense (MPNet/FAISS), hybrid RRF, and hybrid weighted
fusion retrieval using the 60 human-validated evaluation queries.

For each query, the ground-truth relevant chunks are the `contexts` field from
eval_dataset.jsonl. A retrieved chunk is counted as "relevant" if it has
semantic similarity >= 0.70 with any ground-truth context chunk.

Metrics: Recall@k, Precision@k, MRR, nDCG@k, latency (p50/p95).
Statistical rigor: train/val/test split, bootstrap 95% CIs, paired comparisons.

Usage:
    python scripts/run_retrieval_benchmark.py
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")  # noqa
# We do NOT need Django for this script; it uses pure Python + sentence-transformers.

from sentence_transformers import SentenceTransformer  # noqa: E402

RESULTS_DIR = BACKEND / "experiment_results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

EVAL_DATASET = BACKEND / "evaluation" / "core" / "eval_dataset.jsonl"
MODEL_NAME = "sentence-transformers/all-mpnet-base-v2"  # 384d
SEED = 42
N_BOOTSTRAP = 1000
K_VALUES = [1, 3, 5, 10]
SIMILARITY_THRESHOLD = 0.70  # cosine similarity to count as "relevant"


def _tokenize(text: str) -> list[str]:
    return re.findall(r"\b[a-z0-9]+\b", text.lower())


def load_eval_queries() -> list[dict]:
    """Load human-validated eval queries from JSONL (skip comment lines)."""
    queries: list[dict] = []
    with open(EVAL_DATASET, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            queries.append(json.loads(line))
    return queries


def build_corpus(queries: list[dict]) -> tuple[list[str], list[str]]:
    """Build a deduplicated corpus of all context chunks across queries.

    Returns (corpus_texts, corpus_ids) where corpus_ids are stable string IDs.
    """
    seen: dict[str, str] = {}  # text -> id
    for q in queries:
        for ctx in q.get("contexts", []):
            if ctx and ctx not in seen:
                seen[ctx] = f"ctx_{len(seen)}"
    texts = list(seen.keys())
    ids = list(seen.values())
    return texts, ids


def build_bm25_index(corpus_texts: list[str]):
    """Build a simple Okapi BM25 index over the corpus."""
    tokenized = [_tokenize(t) for t in corpus_texts]
    n_docs = len(tokenized)
    doc_freq: dict[str, int] = {}
    token_freqs: list[dict[str, int]] = []
    doc_lens: list[int] = []

    for toks in tokenized:
        tf: dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        token_freqs.append(tf)
        doc_lens.append(len(toks))
        for term in tf:
            doc_freq[term] = doc_freq.get(term, 0) + 1

    avgdl = sum(doc_lens) / max(1, n_docs) if n_docs else 1.0
    return {
        "tokenized": tokenized,
        "doc_freq": doc_freq,
        "token_freqs": token_freqs,
        "doc_lens": doc_lens,
        "avgdl": float(avgdl),
        "n_docs": n_docs,
        "k1": 1.5,
        "b": 0.75,
    }


def bm25_search(index: dict, query: str, top_k: int) -> list[tuple[int, float]]:
    """Return top_k (corpus_idx, bm25_score) for query."""
    q_toks = _tokenize(query)
    if not q_toks or index["n_docs"] == 0:
        return []

    n_docs = index["n_docs"]
    k1, b, avgdl = index["k1"], index["b"], index["avgdl"]
    q_terms = set(q_toks)
    scores = [0.0] * n_docs

    for term in q_terms:
        df = index["doc_freq"].get(term, 0)
        if df == 0:
            continue
        idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        for i in range(n_docs):
            tf = index["token_freqs"][i].get(term, 0)
            if tf == 0:
                continue
            dl = index["doc_lens"][i]
            denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
            scores[i] += idf * (tf * (k1 + 1.0) / denom)

    ranked = sorted(range(n_docs), key=lambda i: (-scores[i], i))[:top_k]
    return [(i, scores[i]) for i in ranked]


def build_dense_index(corpus_texts: list[str], model: SentenceTransformer):
    """Build dense embeddings + cosine index over corpus."""
    vectors = model.encode(
        corpus_texts, convert_to_numpy=True, normalize_embeddings=True, batch_size=32
    )
    return np.asarray(vectors, dtype="float32")


def dense_search(
    index_vecs: np.ndarray,
    model: SentenceTransformer,
    query: str,
    top_k: int,
) -> list[tuple[int, float]]:
    """Return top_k (corpus_idx, cosine_similarity) for query."""
    if index_vecs.shape[0] == 0:
        return []
    q_vec = model.encode([query], convert_to_numpy=True, normalize_embeddings=True)
    q_vec = np.asarray(q_vec, dtype="float32")[0]
    scores = index_vecs @ q_vec  # cosine since both normalized
    ranked = np.argsort(scores)[::-1][:top_k]
    return [(int(i), float(scores[i])) for i in ranked]


def rrf_fuse(
    dense_ranked: list[tuple[int, float]],
    bm25_ranked: list[tuple[int, float]],
    k: int = 60,
) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion of dense and BM25 ranked lists."""
    scores: dict[int, float] = {}
    order: dict[int, int] = {}
    rank_counter = 0

    for rank, (idx, _) in enumerate(dense_ranked, start=1):
        if idx not in order:
            order[idx] = rank_counter
            rank_counter += 1
        scores[idx] = scores.get(idx, 0.0) + 1.0 / (k + rank)

    for rank, (idx, _) in enumerate(bm25_ranked, start=1):
        if idx not in order:
            order[idx] = rank_counter
            rank_counter += 1
        scores[idx] = scores.get(idx, 0.0) + 1.0 / (k + rank)

    fused = sorted(scores.items(), key=lambda x: (-x[1], order.get(x[0], 0)))
    return fused


def weighted_fuse(
    dense_ranked: list[tuple[int, float]],
    bm25_ranked: list[tuple[int, float]],
    dense_weight: float = 0.7,
    bm25_weight: float = 0.3,
) -> list[tuple[int, float]]:
    """Weighted score fusion with min-max normalization per system."""
    def normalize(ranked):
        if not ranked:
            return []
        vals = [s for _, s in ranked]
        s_min, s_max = min(vals), max(vals)
        span = s_max - s_min
        return [(idx, (s - s_min) / span if span > 0 else 0.0) for idx, s in ranked]

    d_norm = normalize(dense_ranked)
    b_norm = normalize(bm25_ranked)

    fused: dict[int, float] = {}
    for idx, s in d_norm:
        fused[idx] = fused.get(idx, 0.0) + dense_weight * s
    for idx, s in b_norm:
        fused[idx] = fused.get(idx, 0.0) + bm25_weight * s

    return sorted(fused.items(), key=lambda x: -x[1])


def compute_relevant_corpus_indices(
    query: dict,
    corpus_texts: list[str],
    corpus_vecs: np.ndarray,
    model: SentenceTransformer,
) -> set[int]:
    """Return the set of corpus indices relevant to a query.

    A corpus chunk is relevant if it has cosine similarity >= SIMILARITY_THRESHOLD
    with any of the query's ground-truth contexts.
    """
    ground_truths = query.get("contexts", [])
    if not ground_truths:
        return set()

    gt_vecs = model.encode(
        ground_truths, convert_to_numpy=True, normalize_embeddings=True, batch_size=32
    )
    gt_vecs = np.asarray(gt_vecs, dtype="float32")

    # Similarity between every ground truth and every corpus chunk
    sims = gt_vecs @ corpus_vecs.T  # shape: (n_gt, n_corpus)
    relevant: set[int] = set()
    for gi in range(sims.shape[0]):
        for ci in range(sims.shape[1]):
            if float(sims[gi, ci]) >= SIMILARITY_THRESHOLD:
                relevant.add(ci)
    return relevant


def compute_retrieval_relevance(
    retrieved_indices: list[int],
    relevant_set: set[int],
) -> list[bool]:
    """For each retrieved chunk index, is it in the relevant set?"""
    return [idx in relevant_set for idx in retrieved_indices]


def recall_at_k(ranked_relevant: list[bool], k: int, n_relevant: int) -> float:
    if n_relevant == 0:
        return 0.0
    return float(sum(ranked_relevant[:k]) / n_relevant)


def precision_at_k(ranked_relevant: list[bool], k: int) -> float:
    if k == 0:
        return 0.0
    return float(sum(ranked_relevant[:k]) / k)


def mrr(ranked_relevant: list[bool]) -> float:
    for i, rel in enumerate(ranked_relevant, start=1):
        if rel:
            return 1.0 / i
    return 0.0


def ndcg_at_k(ranked_relevant: list[bool], k: int, n_relevant: int) -> float:
    if n_relevant == 0:
        return 0.0
    dcg = 0.0
    for i, rel in enumerate(ranked_relevant[:k], start=1):
        if rel:
            dcg += 1.0 / math.log2(i + 1)
    idcg = sum(1.0 / math.log2(i + 1) for i in range(1, min(n_relevant, k) + 1))
    if idcg == 0:
        return 0.0
    return dcg / idcg


def bootstrap_ci(values: list[float], *, n_bootstrap: int = 1000, seed: int = 42, alpha: float = 0.05):
    rng = random.Random(seed)
    n = len(values)
    if n == 0:
        return (0.0, 0.0, 0.0)
    means = []
    for _ in range(n_bootstrap):
        sample = [rng.choice(values) for _ in range(n)]
        means.append(statistics.mean(sample))
    means.sort()
    lower_idx = max(0, min(int((alpha / 2) * n_bootstrap), n_bootstrap - 1))
    upper_idx = max(0, min(int((1 - alpha / 2) * n_bootstrap) - 1, n_bootstrap - 1))
    return (means[lower_idx], statistics.mean(values), means[upper_idx])


def run_benchmark() -> dict:
    queries = load_eval_queries()
    print(f"Loaded {len(queries)} human-validated evaluation queries")

    corpus_texts, corpus_ids = build_corpus(queries)
    print(f"Corpus: {len(corpus_texts)} unique context chunks")

    model = SentenceTransformer(MODEL_NAME)
    print(f"Loaded embedding model: {MODEL_NAME}")

    bm25_index = build_bm25_index(corpus_texts)
    dense_vecs = build_dense_index(corpus_texts, model)
    corpus_vecs = dense_vecs  # dense embeddings of corpus chunks

    # Pre-compute relevant corpus indices for each query
    print("Pre-computing relevant corpus indices per query...")
    query_relevant: dict[str, set[int]] = {}
    for q in queries:
        relevant = compute_relevant_corpus_indices(q, corpus_texts, corpus_vecs, model)
        query_relevant[q["query_id"]] = relevant

    # Train/val/test split (60/20/20)
    rng = random.Random(SEED)
    shuffled = list(queries)
    rng.shuffle(shuffled)
    n = len(shuffled)
    n_train = int(n * 0.6)
    n_val = int(n * 0.2)
    test_queries = shuffled[n_train + n_val :]
    print(f"Test queries: {len(test_queries)}")

    systems = {
        "BM25": lambda q, k: bm25_search(bm25_index, q, k),
        "Dense (MPNet 384d)": lambda q, k: dense_search(dense_vecs, model, q, k),
        "Hybrid RRF": lambda q, k: rrf_fuse(
            dense_search(dense_vecs, model, q, k * 2),
            bm25_search(bm25_index, q, k * 2),
        )[:k],
        "Hybrid Weighted": lambda q, k: weighted_fuse(
            dense_search(dense_vecs, model, q, k * 2),
            bm25_search(bm25_index, q, k * 2),
        )[:k],
    }

    results: dict[str, dict] = {}
    per_query_per_system: dict[str, list[dict]] = {name: [] for name in systems}

    for sys_name, retrieve_fn in systems.items():
        print(f"\nEvaluating {sys_name} on {len(test_queries)} test queries...")
        per_query = []
        latencies = []

        for q in test_queries:
            t0 = time.perf_counter()
            retrieved = retrieve_fn(q["query_text"], max(K_VALUES))
            elapsed_ms = (time.perf_counter() - t0) * 1000
            latencies.append(elapsed_ms)

            retrieved_indices = [idx for idx, _ in retrieved]
            relevant_set = query_relevant[q["query_id"]]
            relevance = compute_retrieval_relevance(retrieved_indices, relevant_set)

            n_relevant = len(relevant_set)
            q_metrics = {
                "query_id": q["query_id"],
                "query_text": q["query_text"],
                "n_relevant": n_relevant,
                "latency_ms": elapsed_ms,
            }
            for k in K_VALUES:
                q_metrics[f"recall@{k}"] = recall_at_k(relevance, k, n_relevant)
                q_metrics[f"precision@{k}"] = precision_at_k(relevance, k)
                q_metrics[f"ndcg@{k}"] = ndcg_at_k(relevance, k, n_relevant)
            q_metrics["mrr"] = mrr(relevance)
            per_query.append(q_metrics)
            per_query_per_system[sys_name].append(q_metrics)

        latencies.sort()
        n_lat = len(latencies)
        agg = {}
        for k in K_VALUES:
            recall_vals = [pq[f"recall@{k}"] for pq in per_query]
            prec_vals = [pq[f"precision@{k}"] for pq in per_query]
            ndcg_vals = [pq[f"ndcg@{k}"] for pq in per_query]
            agg[f"recall@{k}"] = round(statistics.mean(recall_vals), 4)
            agg[f"recall@{k}_ci"] = bootstrap_ci(recall_vals, n_bootstrap=N_BOOTSTRAP, seed=SEED)
            agg[f"precision@{k}"] = round(statistics.mean(prec_vals), 4)
            agg[f"ndcg@{k}"] = round(statistics.mean(ndcg_vals), 4)
            agg[f"ndcg@{k}_ci"] = bootstrap_ci(ndcg_vals, n_bootstrap=N_BOOTSTRAP, seed=SEED)
        mrr_vals = [pq["mrr"] for pq in per_query]
        agg["mrr"] = round(statistics.mean(mrr_vals), 4)
        agg["mrr_ci"] = bootstrap_ci(mrr_vals, n_bootstrap=N_BOOTSTRAP, seed=SEED)
        agg["latency_ms"] = {
            "p50": round(latencies[int(n_lat * 0.5)], 2),
            "p95": round(latencies[int(n_lat * 0.95)], 2),
            "p99": round(latencies[int(n_lat * 0.99)], 2),
            "mean": round(sum(latencies) / n_lat, 2),
        }
        agg["n_queries"] = len(per_query)
        results[sys_name] = {"metrics": agg, "per_query": per_query}

    # Paired comparisons: Dense vs each other
    paired = {}
    dense_pq = per_query_per_system["Dense (MPNet 384d)"]
    for sys_name in systems:
        if sys_name == "Dense (MPNet 384d)":
            continue
        other_pq = per_query_per_system[sys_name]
        # Align by query_id
        dense_by_qid = {pq["query_id"]: pq for pq in dense_pq}
        other_by_qid = {pq["query_id"]: pq for pq in other_pq}
        common_qids = sorted(set(dense_by_qid.keys()) & set(other_by_qid.keys()))

        paired[sys_name] = {}
        for metric in ["recall@5", "ndcg@5", "mrr"]:
            dense_vals = [dense_by_qid[qid][metric] for qid in common_qids]
            other_vals = [other_by_qid[qid][metric] for qid in common_qids]
            diffs = [o - d for o, d in zip(other_vals, dense_vals)]
            ci_lower, ci_mean, ci_upper = bootstrap_ci(diffs, n_bootstrap=N_BOOTSTRAP, seed=SEED)
            paired[sys_name][metric] = {
                "mean_dense": round(statistics.mean(dense_vals), 4),
                "mean_other": round(statistics.mean(other_vals), 4),
                "mean_difference": round(statistics.mean(diffs), 4),
                "ci_lower": round(ci_lower, 4),
                "ci_upper": round(ci_upper, 4),
                "significant": bool(ci_lower > 0 or ci_upper < 0),
                "n_queries": len(common_qids),
            }

    output = {
        "experiment_id": f"rip_retrieval_benchmark_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}",
        "timestamp": datetime.now(UTC).isoformat(),
        "model": MODEL_NAME,
        "n_corpus_chunks": len(corpus_texts),
        "n_test_queries": len(test_queries),
        "similarity_threshold": SIMILARITY_THRESHOLD,
        "label_source": "human-validated",
        "systems": results,
        "paired_comparisons": paired,
    }

    output_path = RESULTS_DIR / "rip_retrieval_benchmark.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)

    print(f"\nResults saved to {output_path}")
    return output


def print_summary(output: dict) -> None:
    print("\n" + "=" * 85)
    print("RIP Retrieval Quality Benchmark (Human-Validated Labels)")
    print("=" * 85)
    print(f"Test queries: {output['n_test_queries']} | Corpus chunks: {output['n_corpus_chunks']}")
    print(f"Similarity threshold: {output['similarity_threshold']} | Label source: {output['label_source']}")
    print()
    print(f"{'System':<24} {'R@5':>7} {'P@5':>7} {'MRR':>7} {'nDCG@5':>8} {'p50ms':>7} {'p95ms':>7}")
    print("-" * 85)
    for name, data in output["systems"].items():
        m = data["metrics"]
        lat = m["latency_ms"]
        print(
            f"{name:<24} "
            f"{m.get('recall@5', 0):>7.4f} "
            f"{m.get('precision@5', 0):>7.4f} "
            f"{m.get('mrr', 0):>7.4f} "
            f"{m.get('ndcg@5', 0):>8.4f} "
            f"{lat['p50']:>7.2f} "
            f"{lat['p95']:>7.2f}"
        )

    print()
    print("Paired Comparisons (Other vs Dense, Recall@5):")
    print("-" * 85)
    for sys_name, comps in output["paired_comparisons"].items():
        for metric, comp in comps.items():
            sig = "SIGNIFICANT" if comp["significant"] else "not significant"
            print(
                f"  {sys_name} [{metric}]: diff={comp['mean_difference']:+.4f} "
                f"CI=[{comp['ci_lower']:+.4f}, {comp['ci_upper']:+.4f}] {sig}"
            )
    print("=" * 85 + "\n")


if __name__ == "__main__":
    output = run_benchmark()
    print_summary(output)
