"""Retrieval result cache for the Retrieval Intelligence Platform.

Caches the output of :class:`IntelligentRetrievalPipeline.run` keyed by the
query text, ``top_k`` and relevant filters. Repeated identical queries are
served from the cache, avoiding redundant embedding, fusion and reranking work.

The cache is bounded (max entries) and time-to-live (TTL) bounded so it cannot
grow unboundedly or serve stale results forever. It is a plain in-memory,
thread-safe cache — no external services or paid infrastructure required.

Cache entries store the final ``(results, metadata)`` tuple produced by the
pipeline. On a hit, the cached metadata is annotated with ``cache_hit=True``
so callers can distinguish served-from-cache results from freshly computed ones.

Usage:
    cache = RetrievalCache(max_size=1000, ttl_seconds=300)
    entry = cache.get(key)
    if entry is None:
        results, metadata = pipeline.run(request)
        cache.set(key, (results, metadata))
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable, Optional, Tuple

from backend.retrieval.retrieval_result import RetrievalChunkResult


class RetrievalCacheEntry:
    """A single cached retrieval result."""

    def __init__(
        self,
        results: list[RetrievalChunkResult],
        metadata: dict[str, Any],
    ):
        self.results = results
        self.metadata = dict(metadata)
        self.metadata["cache_hit"] = False
        self.cached_at = time.time()

    def mark_hit(self) -> None:
        self.metadata["cache_hit"] = True


class RetrievalCache:
    """Bounded, TTL-bounded, thread-safe in-memory retrieval cache.

    Cache contract:
    - Keys are stable SHA256 digests of (query_text.strip(), top_k, filters).
    - Time source is injectable via ``time_func`` (defaults to ``time.time``).
      Production uses wall clock; tests supply a deterministic fake.
    - TTL is checked on every ``get`` and ``set``. An entry expires when
      ``now - cached_at > ttl_seconds`` — exactly at the boundary it is
      still valid (strict greater-than).
    - Reads do NOT extend TTL: ``cached_at`` is not refreshed on a hit.
    - LRU eviction removes the least-recently-used entry when at capacity.
      ``get`` moves a key to MRU position; ``set`` on an existing key also
      refreshes it to MRU with a fresh timestamp.
    - No explicit invalidation: entries leave only via expiry or LRU eviction.
    - ``get`` returns shallow copies of results/metadata so callers cannot
      mutate cached state.
    """

    def __init__(
        self,
        *,
        max_size: int = 1000,
        ttl_seconds: float = 300.0,
        time_func: Callable[[], float] | None = None,
    ):
        self._max_size = int(max_size)
        self._ttl_seconds = float(ttl_seconds)
        self._time = time_func or time.time
        self._store: dict[str, Tuple[float, RetrievalCacheEntry]] = {}
        self._order: list[str] = []  # insertion order for LRU eviction
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0

    @staticmethod
    def make_key(
        query_text: str,
        top_k: int,
        filters: dict[str, Any] | None = None,
    ) -> str:
        """Build a stable cache key from the request parameters."""
        payload = {
            "query_text": query_text.strip(),
            "top_k": int(top_k),
            "filters": filters or {},
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def _evict_expired(self) -> None:
        now = self._time()
        expired = [k for k, (ts, _) in self._store.items() if now - ts > self._ttl_seconds]
        for k in expired:
            self._remove(k)

    def _remove(self, key: str) -> None:
        self._store.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def get(
        self, key: str
    ) -> Optional[Tuple[list[RetrievalChunkResult], dict[str, Any]]]:
        """Return cached ``(results, metadata)`` if present and not expired."""
        with self._lock:
            self._evict_expired()
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None
            ts, cached = entry
            if self._time() - ts > self._ttl_seconds:
                self._remove(key)
                self._misses += 1
                return None
            # Mark as hit and refresh position (most recently used).
            cached.mark_hit()
            self._order.remove(key)
            self._order.append(key)
            self._hits += 1
            # Return shallow copies so callers cannot mutate cached metadata.
            results = list(cached.results)
            metadata = dict(cached.metadata)
            return results, metadata

    def set(
        self,
        key: str,
        results: list[RetrievalChunkResult],
        metadata: dict[str, Any],
    ) -> None:
        """Store ``(results, metadata)`` under ``key``."""
        with self._lock:
            self._evict_expired()
            if key in self._store:
                # Refresh existing entry.
                self._store[key] = (self._time(), RetrievalCacheEntry(results, metadata))
                self._order.remove(key)
                self._order.append(key)
                return
            if len(self._store) >= self._max_size:
                # LRU eviction: remove the oldest entry.
                oldest = self._order.pop(0)
                self._remove(oldest)
            entry = RetrievalCacheEntry(results, metadata)
            self._store[key] = (self._time(), entry)
            self._order.append(key)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self._hits + self._misses
            hit_rate = (self._hits / total) if total else 0.0
            return {
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(hit_rate, 4),
                "size": len(self._store),
                "max_size": self._max_size,
                "ttl_seconds": self._ttl_seconds,
            }

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._order.clear()
            self._hits = 0
            self._misses = 0
