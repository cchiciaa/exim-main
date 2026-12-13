"""Benchmark VectorIndex backends on the 178,301-vector corpus.

Compares:
  1. numpy      (Baseline: exact NumPy matrix-vector dot product + argpartition)
  2. faiss_flat (FAISS IndexFlatIP exact SIMD)
  3. faiss_hnsw (FAISS IndexHNSWFlat ANN graph)
  4. faiss_ivf  (FAISS IndexIVFFlat inverted file index)

Run from the project root:
    .venv\\Scripts\\python.exe -m evaluation.benchmark_vector_index
"""

from __future__ import annotations

import ctypes
import json
import os
import statistics
import sys
import time
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import SETTINGS  # noqa: E402
from app.safety import SOURCE_GUARD  # noqa: E402
from app.storage import VectorIndex  # noqa: E402


def _process_rss_mb() -> float:
    """Return current process resident set size (RSS) in MiB on Windows."""
    if os.name == "nt":
        try:
            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi = ctypes.windll.psapi
            psapi.GetProcessMemoryInfo.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                ctypes.c_ulong,
            ]
            handle = kernel32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return counters.WorkingSetSize / (1024 * 1024)
        except Exception:
            return 0.0
    return 0.0


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    index = int(round((pct / 100.0) * (len(sorted_values) - 1)))
    return sorted_values[max(0, min(index, len(sorted_values) - 1))]


def _make_query_vectors(index: VectorIndex, count: int = 100) -> np.ndarray:
    """Create ``count`` realistic unit-length query vectors from perturbed corpus vectors."""
    rng = np.random.default_rng(2026)
    sample_positions = rng.choice(index.size, size=count, replace=False)
    base = index._vectors[sample_positions].astype(np.float32)
    noise = rng.normal(scale=0.15, size=base.shape).astype(np.float32)
    queries = base + noise
    norms = np.linalg.norm(queries, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (queries / norms).astype(np.float32)


def _benchmark_backend(
    index: VectorIndex,
    backend: str,
    queries: np.ndarray,
    limit: int,
    baseline_hits: list[set[int]] | None,
) -> tuple[dict, list[set[int]]]:
    build_seconds = index.rebuild_index(backend=backend)
    rss_mb = _process_rss_mb()

    # Warmup 3 queries
    for q in queries[:3]:
        index.search(q, limit=limit)

    latencies_ms: list[float] = []
    hit_sets: list[set[int]] = []
    for q in queries:
        start = time.perf_counter()
        results = index.search(q, limit=limit)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        latencies_ms.append(elapsed_ms)
        hit_sets.append({cid for cid, _score in results})

    ordered = sorted(latencies_ms)
    total_ms = sum(latencies_ms)
    mean_ms = statistics.mean(latencies_ms)

    recall: float | None = None
    if baseline_hits is not None:
        recalls = [
            len(base & cand) / len(base) if base else 1.0
            for base, cand in zip(baseline_hits, hit_sets)
        ]
        recall = round(statistics.mean(recalls) * 100.0, 2)

    summary = {
        "backend": backend,
        "build_time_s": round(build_seconds, 3),
        "rss_mb": round(rss_mb, 2),
        "queries": len(queries),
        "top_k": limit,
        "mean_ms": round(mean_ms, 3),
        "p50_ms": round(_percentile(ordered, 50), 3),
        "p95_ms": round(_percentile(ordered, 95), 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
        "throughput_qps": round(len(queries) / (total_ms / 1000.0), 2) if total_ms > 0 else 0.0,
        "recall_at_k_pct": 100.0 if recall is None else recall,
    }
    return summary, hit_sets


def main() -> None:
    index = VectorIndex(SETTINGS, SOURCE_GUARD, backend="numpy")
    print(f"Loaded VectorIndex: {index.size} vectors x {index.dimensions} dims")
    if index.size == 0:
        raise RuntimeError("VectorIndex is empty; ensure data/vectors.npz is present.")

    queries = _make_query_vectors(index, count=100)
    limit = SETTINGS.dense_candidate_count  # 40

    baseline_summary, baseline_hits = _benchmark_backend(
        index, "numpy", queries, limit, baseline_hits=None
    )
    baseline_summary["speedup_vs_numpy"] = 1.0
    baseline_rss = baseline_summary["rss_mb"]
    baseline_summary["rss_delta_mb"] = 0.0

    results = [baseline_summary]
    for backend in ("faiss_flat", "faiss_hnsw", "faiss_ivf"):
        summary, _ = _benchmark_backend(
            index, backend, queries, limit, baseline_hits=baseline_hits
        )
        summary["speedup_vs_numpy"] = (
            round(baseline_summary["mean_ms"] / summary["mean_ms"], 2)
            if summary["mean_ms"] > 0
            else 0.0
        )
        summary["rss_delta_mb"] = round(summary["rss_mb"] - baseline_rss, 2)
        results.append(summary)

    report = {
        "corpus_vectors": index.size,
        "embedding_dimensions": index.dimensions,
        "queries": len(queries),
        "top_k": limit,
        "config": {
            "faiss_hnsw_m": SETTINGS.faiss_hnsw_m,
            "faiss_hnsw_ef_construction": SETTINGS.faiss_hnsw_ef_construction,
            "faiss_hnsw_ef_search": SETTINGS.faiss_hnsw_ef_search,
            "faiss_ivf_nlist": SETTINGS.faiss_ivf_nlist,
            "faiss_ivf_nprobe": SETTINGS.faiss_ivf_nprobe,
        },
        "results": results,
    }

    output_path = Path(__file__).resolve().parent / "benchmark_vector_index_results.json"
    output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("\n=== HASIL BENCHMARK VECTOR INDEX (178.301 VEKTOR, TOP-40, 100 QUERIES) ===")
    for row in results:
        print(
            f"{row['backend']:<11} | mean={row['mean_ms']:>7.3f} ms | "
            f"p50={row['p50_ms']:>7.3f} ms | p95={row['p95_ms']:>7.3f} ms | "
            f"{row['throughput_qps']:>7.1f} qps | speedup={row['speedup_vs_numpy']:>5.2f}x | "
            f"recall@{limit}={row['recall_at_k_pct']:>6.2f}% | "
            f"build={row['build_time_s']:>5.3f}s | RSS={row['rss_mb']:.1f} MB ({row['rss_delta_mb']:+.1f} MB)"
        )
    print(f"Saved JSON report: {output_path}")


if __name__ == "__main__":
    main()
