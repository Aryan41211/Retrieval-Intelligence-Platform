"""Local LLM generation evaluation for Retrieval Intelligence Platform.

Uses Ollama (gemma3:12b) running locally to generate answers for eval queries,
then runs offline RAG evaluation metrics (faithfulness, answer_relevancy,
context_precision, context_recall, citation_precision, citation_coverage,
unsupported_claim_rate) on the generated answers.

No external API calls - everything runs locally via Ollama.

Usage:
    python scripts/run_local_generation_eval.py [--max-queries N]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from backend.evaluation.core.offline_evaluator import (
    OfflineEvalSample,
    evaluate_sample,
)

RESULTS_DIR = BACKEND / "experiment_results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

EVAL_DATASET = BACKEND / "evaluation" / "core" / "eval_dataset.jsonl"
OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "gemma3:12b"
MAX_PREDICT = 256
TEMPERATURE = 0.2


def load_eval_queries(max_queries: int | None = None) -> list[dict]:
    """Load human-validated eval queries from JSONL."""
    queries: list[dict] = []
    with open(EVAL_DATASET, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            queries.append(json.loads(line))
            if max_queries and len(queries) >= max_queries:
                break
    return queries


def ollama_generate(question: str, contexts: list[str]) -> str:
    """Generate an answer using Ollama gemma3:12b with retrieved contexts as grounding."""
    context_text = "\n\n".join(
        f"[Context {i + 1}] {c}" for i, c in enumerate(contexts)
    )
    prompt = (
        "You are a careful research assistant. Answer the question using ONLY "
        "the provided context. If the context does not contain enough "
        "information, say so. Do not make up facts.\n\n"
        f"Context:\n{context_text}\n\n"
        f"Question: {question}\n"
        f"Answer:"
    )

    payload = {
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "stream": False,
        "options": {
            "temperature": TEMPERATURE,
            "num_predict": MAX_PREDICT,
        },
    }

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        result = json.loads(resp.read().decode())

    return result.get("response", "").strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Local LLM generation evaluation")
    parser.add_argument(
        "--max-queries",
        type=int,
        default=20,
        help="Maximum number of queries to evaluate (default 20)",
    )
    args = parser.parse_args()

    queries = load_eval_queries(max_queries=args.max_queries)
    print(f"Loaded {len(queries)} queries for generation evaluation")
    print(f"Model: {OLLAMA_MODEL} (via Ollama at {OLLAMA_URL})")

    per_sample = []
    total_latency = 0.0

    for i, q in enumerate(queries):
        qid = q["query_id"]
        question = q["query_text"]
        ground_truth = q["ground_truth"]
        contexts = q.get("contexts", [])

        print(f"[{i + 1}/{len(queries)}] Generating answer for {qid}...", flush=True)

        t0 = time.perf_counter()
        try:
            answer = ollama_generate(question, contexts)
            gen_latency = int((time.perf_counter() - t0) * 1000)
        except Exception as e:
            print(f"  ERROR: {e}", flush=True)
            per_sample.append({
                "query_id": qid,
                "question": question,
                "error": str(e),
                "metrics": None,
            })
            continue

        # Run offline evaluation metrics on the generated answer
        sample = OfflineEvalSample(
            query_id=qid,
            question=question,
            ground_truth=ground_truth,
            answer=answer,
            contexts=contexts,
            citations=[],  # No citations available from local generation
            label_source="human-validated",
            metadata=q.get("metadata", {}),
        )
        metrics = evaluate_sample(sample)

        per_sample.append({
            "query_id": qid,
            "question": question,
            "ground_truth": ground_truth,
            "answer": answer,
            "contexts": contexts,
            "metrics": metrics,
            "generation_latency_ms": gen_latency,
        })
        total_latency += gen_latency

        m = metrics
        print(
            f"  faithfulness={m.get('faithfulness', 0):.2f} "
            f"answer_relevancy={m.get('answer_relevancy', 0):.2f} "
            f"context_precision={m.get('context_precision', 0):.2f} "
            f"context_recall={m.get('context_recall', 0):.2f} "
            f"unsupported={m.get('unsupported_claim_rate', 0):.2f} "
            f"({gen_latency}ms)",
            flush=True,
        )

    # Aggregate metrics
    metric_keys = [
        "faithfulness", "answer_relevancy", "context_precision",
        "context_recall", "citation_precision", "citation_coverage",
        "unsupported_claim_rate",
    ]
    agg = {}
    for key in metric_keys:
        vals = [p["metrics"][key] for p in per_sample if p.get("metrics") and key in p["metrics"]]
        if vals:
            agg[key] = round(sum(vals) / len(vals), 4)

    output = {
        "experiment_id": f"rip_local_gen_eval_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}",
        "timestamp": datetime.now(UTC).isoformat(),
        "model": OLLAMA_MODEL,
        "provider": "ollama (local)",
        "n_queries": len(per_sample),
        "aggregate_metrics": agg,
        "avg_generation_latency_ms": round(total_latency / len(per_sample), 0) if per_sample else 0,
        "per_sample": per_sample,
    }

    out_path = RESULTS_DIR / "rip_local_generation_eval.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)

    print(f"\n=== Results (n={len(per_sample)}) ===")
    for k, v in sorted(agg.items()):
        print(f"  {k}: {v}")
    print(f"Avg generation latency: {output['avg_generation_latency_ms']}ms")
    print(f"Results written to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
