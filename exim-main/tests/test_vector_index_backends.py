"""Tests for VectorIndex backends: numpy (baseline), faiss_flat, faiss_hnsw, faiss_ivf."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.storage import VectorIndex


def _normalized_random_vectors(rng: np.random.Generator, count: int, dim: int) -> np.ndarray:
    raw = rng.normal(size=(count, dim)).astype(np.float32)
    norms = np.linalg.norm(raw, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return raw / norms


class _DummySettings:
    def __init__(self, vector_store_path: Path, backend: str = "numpy", dim: int = 32) -> None:
        self.vector_store_path = vector_store_path
        self.embedding_dimensions = dim
        self.vector_index_backend = backend
        self.faiss_hnsw_m = 16
        self.faiss_hnsw_ef_construction = 64
        self.faiss_hnsw_ef_search = 64
        self.faiss_ivf_nlist = 8
        self.faiss_ivf_nprobe = 4


class _DummyGuard:
    def assert_writable(self, path: Path) -> Path:
        return path


class TestVectorIndexBackends(unittest.TestCase):
    """Verify correctness, add/remove sync, filtering, and persistence across backends."""

    def _create_index(self, tmpdir: str, backend: str, count: int = 80, dim: int = 32):
        rng = np.random.default_rng(42)
        vectors = _normalized_random_vectors(rng, count, dim)
        chunk_ids = list(range(100, 100 + count))
        archive_path = Path(tmpdir) / "vectors.npz"
        guard = _DummyGuard()
        settings = _DummySettings(archive_path, backend=backend, dim=dim)
        index = VectorIndex(settings, guard)  # type: ignore[arg-type]
        index.add(chunk_ids, vectors)
        return index, vectors, chunk_ids, rng

    def test_all_backends_find_exact_top_match(self) -> None:
        for backend in ("numpy", "faiss_flat", "faiss_hnsw", "faiss_ivf"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmpdir:
                index, vectors, chunk_ids, _rng = self._create_index(tmpdir, backend)
                self.assertEqual(index.backend, backend)
                query = vectors[17]
                hits = index.search(query, limit=5)
                self.assertEqual(len(hits), 5)
                self.assertEqual(hits[0][0], chunk_ids[17])
                self.assertGreater(hits[0][1], 0.99)

    def test_faiss_matches_numpy_baseline_top_k_on_clustered_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            numpy_idx, vectors, _chunk_ids, _rng = self._create_index(tmpdir, "numpy", count=120)
            query = vectors[5]
            baseline_ids = [cid for cid, _ in numpy_idx.search(query, limit=10)]

            for backend in ("faiss_flat", "faiss_hnsw", "faiss_ivf"):
                numpy_idx.rebuild_index(backend=backend)
                ann_ids = [cid for cid, _ in numpy_idx.search(query, limit=10)]
                overlap = len(set(baseline_ids) & set(ann_ids))
                self.assertGreaterEqual(overlap, 8, f"Low recall on {backend}: {overlap}/10")

    def test_remove_and_clear_keep_faiss_in_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index, vectors, chunk_ids, _rng = self._create_index(tmpdir, "faiss_hnsw", count=40)
            target_id = chunk_ids[10]
            target_vec = vectors[10]

            index.remove([target_id])
            hits = index.search(target_vec, limit=5)
            self.assertNotIn(target_id, [cid for cid, _ in hits])

            index.clear()
            self.assertEqual(index.size, 0)
            self.assertEqual(index.search(target_vec, limit=5), [])

    def test_filtered_search_respects_allowed_chunk_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index, vectors, chunk_ids, _rng = self._create_index(tmpdir, "faiss_hnsw", count=50)
            allowed = {chunk_ids[3], chunk_ids[9], chunk_ids[21]}
            hits = index.search(vectors[0], limit=5, allowed_chunk_ids=allowed)
            self.assertTrue(all(cid in allowed for cid, _ in hits))
            self.assertEqual(len(hits), 3)

    def test_save_and_reload_builds_configured_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index, vectors, chunk_ids, _rng = self._create_index(tmpdir, "faiss_hnsw", count=30)
            index.save()

            guard = _DummyGuard()
            settings = _DummySettings(Path(tmpdir) / "vectors.npz", backend="faiss_hnsw", dim=32)
            reloaded = VectorIndex(settings, guard)  # type: ignore[arg-type]
            self.assertEqual(reloaded.size, 30)
            self.assertEqual(reloaded.backend, "faiss_hnsw")
            hits = reloaded.search(vectors[4], limit=1)
            self.assertEqual(hits[0][0], chunk_ids[4])
