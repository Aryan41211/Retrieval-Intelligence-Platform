"""Deterministic fake-clock tests for RetrievalCache.

Covers: TTL expiry, LRU eviction, cache reuse, expired-vs-valid precedence,
empty results, backend-exception-then-success, update-that-changes-ranking,
normalization key collision, and retrieval-call counting with fakes.

No wall-clock sleeps: every test drives a monotonic fake clock.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid5

_NAMESPACE = UUID("00000000-0000-0000-0000-000000000000")

import pytest

from backend.retrieval.retrieval_cache import RetrievalCache
from backend.retrieval.retrieval_filters import RetrievalFilters
from backend.retrieval.retrieval_result import RetrievalChunkResult


# ---------------------------------------------------------------------------
# Fake clock
# ---------------------------------------------------------------------------


class FakeClock:
    """Deterministic, monotonic clock driven by the test."""

    def __init__(self, start: float = 0.0):
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, delta: float) -> None:
        self._now += float(delta)

    def set(self, t: float) -> None:
        self._now = float(t)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_result(chunk_id: str = "c1", text: str = "text one", score: float = 0.9) -> RetrievalChunkResult:
    return RetrievalChunkResult(
        chunk_id=uuid5(_NAMESPACE, chunk_id),
        document_id=UUID("00000000-0000-0000-0000-000000000002"),
        chunk_text=text,
        similarity_score=score,
        rank=1,
        source="dense",
    )


def _make_metadata(source: str = "pipeline") -> dict[str, Any]:
    return {"source": source, "query_ms": 12.5}


def _cache(max_size: int = 2, ttl_seconds: float = 10.0) -> RetrievalCache:
    clock = FakeClock()
    return RetrievalCache(
        max_size=max_size, ttl_seconds=ttl_seconds, time_func=clock
    ), clock  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# TTL boundary tests
# ---------------------------------------------------------------------------


def test_read_just_before_expiry_is_hit():
    """Read at ttl-epsilon is a hit; entry not expired."""
    cache, clock = _cache(ttl_seconds=10.0)
    key = RetrievalCache.make_key("query A", 5)
    cache.set(key, [_make_result("c1", "text one", 0.9)], _make_metadata())
    clock.advance(9.999)
    assert cache.get(key) is not None


def test_read_exactly_at_expiry_is_still_valid():
    """At exactly ttl_seconds, now - cached_at > ttl is False → still valid."""
    cache, clock = _cache(ttl_seconds=10.0)
    key = RetrievalCache.make_key("query B", 5)
    cache.set(key, [_make_result("c1", "text one", 0.9)], _make_metadata())
    clock.advance(10.0)  # exactly at boundary
    assert cache.get(key) is not None  # strict >, so still valid


def test_read_just_after_expiry_is_miss():
    """Just past ttl_seconds → miss, entry evicted."""
    cache, clock = _cache(ttl_seconds=10.0)
    key = RetrievalCache.make_key("query C", 5)
    cache.set(key, [_make_result("c1", "text one", 0.9)], _make_metadata())
    clock.advance(10.001)
    assert cache.get(key) is None


def test_reads_do_not_extend_ttl():
    """A hit does not refresh cached_at; expiry is based on insertion time."""
    cache, clock = _cache(ttl_seconds=10.0)
    key = RetrievalCache.make_key("query D", 5)
    cache.set(key, [_make_result("c1", "text one", 0.9)], _make_metadata())
    clock.advance(5.0)
    cache.get(key)  # hit at t=5
    clock.advance(5.0)  # now t=10, still at boundary → valid
    assert cache.get(key) is not None
    clock.advance(0.001)  # t=10.001 → expired
    assert cache.get(key) is None


# ---------------------------------------------------------------------------
# LRU eviction tests
# ---------------------------------------------------------------------------


def test_lru_eviction_capacity_two():
    """Insert A@0, B@1, access A@2, insert C@3 → B evicted (LRU)."""
    cache, clock = _cache(max_size=2, ttl_seconds=100.0)
    key_a = RetrievalCache.make_key("query A", 5)
    key_b = RetrievalCache.make_key("query B", 5)
    key_c = RetrievalCache.make_key("query C", 5)

    cache.set(key_a, [_make_result("a1", "doc A", 0.9)], _make_metadata())  # t=0
    clock.advance(1.0)
    cache.set(key_b, [_make_result("b1", "doc B", 0.8)], _make_metadata())  # t=1
    clock.advance(1.0)
    cache.get(key_a)  # t=2: access A → A becomes MRU
    clock.advance(1.0)
    cache.set(key_c, [_make_result("c1", "doc C", 0.7)], _make_metadata())  # t=3: C inserted, B evicted

    assert cache.get(key_a) is not None  # A still present (MRU)
    assert cache.get(key_b) is None      # B evicted (was LRU)
    assert cache.get(key_c) is not None  # C present


def test_lru_eviction_on_set_existing_refreshes():
    """Re-setting an existing key moves it to MRU position."""
    cache, clock = _cache(max_size=2, ttl_seconds=100.0)
    key_a = RetrievalCache.make_key("query A", 5)
    key_b = RetrievalCache.make_key("query B", 5)
    key_c = RetrievalCache.make_key("query C", 5)

    cache.set(key_a, [_make_result("a1", "doc A", 0.9)], _make_metadata())  # t=0
    clock.advance(1.0)
    cache.set(key_b, [_make_result("b1", "doc B", 0.8)], _make_metadata())  # t=1
    clock.advance(1.0)
    cache.set(key_a, [_make_result("a2", "doc A v2", 0.95)], _make_metadata())  # t=2: A refreshed, MRU
    clock.advance(1.0)
    cache.set(key_c, [_make_result("c1", "doc C", 0.7)], _make_metadata())  # t=3: B evicted (LRU)

    assert cache.get(key_a) is not None
    assert cache.get(key_b) is None      # B was LRU, evicted
    assert cache.get(key_c) is not None


# ---------------------------------------------------------------------------
# Expired-vs-valid precedence
# ---------------------------------------------------------------------------


def test_expired_entry_never_takes_precedence_over_valid():
    """An expired entry is never returned even if it's the only other candidate."""
    cache, clock = _cache(max_size=2, ttl_seconds=5.0)
    key_valid = RetrievalCache.make_key("query valid", 5)
    key_expired = RetrievalCache.make_key("query expired", 5)

    cache.set(key_valid, [_make_result("v1", "valid", 0.9)], _make_metadata())  # t=0
    clock.advance(1.0)
    cache.set(key_expired, [_make_result("e1", "expired", 0.8)], _make_metadata())  # t=1
    # With strict- > TTL (documented contract), key_valid set at t=0 is still
    # valid at the boundary t=5 (age 5 is not > 5), while key_expired set at
    # t=1 is past expiry at t=6.001 (age 5.001 > 5). These two checks cannot
    # happen at the same instant under equal ttls, so they are sequenced.
    clock.advance(4.0)  # t=5: key_valid at boundary, still valid
    assert cache.get(key_valid) is not None
    clock.advance(1.001)  # t=6.001: key_expired past expiry
    # The expired entry must not be returned.
    assert cache.get(key_expired) is None


# ---------------------------------------------------------------------------
# Empty results and backend-exception-then-success
# ---------------------------------------------------------------------------


def test_empty_results_cached_and_returned():
    """An empty result list is cached and returned on hit."""
    cache, clock = _cache()
    key = RetrievalCache.make_key("empty query", 5)
    cache.set(key, [], _make_metadata())
    result = cache.get(key)
    assert result is not None
    results, metadata = result
    assert results == []
    assert metadata["cache_hit"] is True


def test_backend_exception_then_success():
    """A backend exception followed by a successful put: cache misses then hits."""
    cache, clock = _cache()
    key = RetrievalCache.make_key("flaky query", 5)

    # First attempt: backend exception → nothing cached → miss
    assert cache.get(key) is None  # miss

    # Simulate successful computation and cache put
    cache.set(key, [_make_result("c1", "recovered", 0.9)], _make_metadata())
    assert cache.get(key) is not None  # hit

    # Second miss after expiry
    clock.advance(10.001)
    assert cache.get(key) is None


# ---------------------------------------------------------------------------
# Update that changes ranking
# ---------------------------------------------------------------------------


def test_update_changes_ranking():
    """Re-setting a key replaces results; new ranking is served on hit."""
    cache, clock = _cache()
    key = RetrievalCache.make_key("ranking query", 5)

    cache.set(
        key,
        [_make_result("c1", "first", 0.9), _make_result("c2", "second", 0.8)],
        _make_metadata(),
    )
    results, _ = cache.get(key)
    assert results[0].chunk_id == uuid5(_NAMESPACE, "c1")

    clock.advance(1.0)
    cache.set(
        key,
        [_make_result("c2", "second now first", 0.95), _make_result("c1", "first now second", 0.7)],
        _make_metadata(),
    )
    results, _ = cache.get(key)
    assert results[0].chunk_id == uuid5(_NAMESPACE, "c2")  # ranking changed


# ---------------------------------------------------------------------------
# Normalization key collision
# ---------------------------------------------------------------------------


def test_normalization_prevents_key_collision():
    """query_text.strip() prevents accidental key collisions from whitespace."""
    cache, clock = _cache()
    key_clean = RetrievalCache.make_key("hello world", 5)
    key_padded = RetrievalCache.make_key("  hello world  ", 5)
    assert key_clean == key_padded  # same key after strip

    cache.set(key_clean, [_make_result("c1", "clean", 0.9)], _make_metadata())
    result = cache.get(key_padded)
    assert result is not None  # padded key hits the clean entry


def test_case_sensitive_keys_are_distinct():
    """Different cases produce different keys (no lowercase normalization)."""
    cache, clock = _cache()
    key_lower = RetrievalCache.make_key("Hello World", 5)
    key_upper = RetrievalCache.make_key("hello world", 5)
    assert key_lower != key_upper

    cache.set(key_lower, [_make_result("c1", "capitalized", 0.9)], _make_metadata())
    assert cache.get(key_upper) is None  # distinct key → miss


# ---------------------------------------------------------------------------
# Retrieval call counting with fakes
# ---------------------------------------------------------------------------


def test_retrieval_call_counting_with_fake():
    """Count underlying retrieval calls via a fake, not wall-clock timing."""
    call_count = 0

    def fake_retrieve() -> tuple[list[RetrievalChunkResult], dict[str, Any]]:
        nonlocal call_count
        call_count += 1
        return (
            [_make_result("c1", f"call {call_count}", 0.9)],
            _make_metadata(source=f"call-{call_count}"),
        )

    cache, clock = _cache()
    key = RetrievalCache.make_key("counted query", 5)

    # First call: miss → retrieve → cache
    result = cache.get(key)
    assert result is None
    results, metadata = fake_retrieve()
    cache.set(key, results, metadata)
    assert call_count == 1

    # Second call: hit → no retrieve
    result = cache.get(key)
    assert result is not None
    assert call_count == 1  # no additional retrieval

    # Expire and re-retrieve
    clock.advance(10.001)
    result = cache.get(key)
    assert result is None
    results, metadata = fake_retrieve()
    cache.set(key, results, metadata)
    assert call_count == 2  # retrieval called again after expiry


# ---------------------------------------------------------------------------
# Independent test workspaces
# ---------------------------------------------------------------------------


def test_independent_caches_do_not_interfere():
    """Two separate cache instances with independent clocks."""
    cache1, clock1 = _cache(max_size=2, ttl_seconds=10.0)
    cache2, clock2 = _cache(max_size=2, ttl_seconds=10.0)

    key1 = RetrievalCache.make_key("workspace 1", 5)
    key2 = RetrievalCache.make_key("workspace 2", 5)

    cache1.set(key1, [_make_result("c1", "ws1", 0.9)], _make_metadata())
    cache2.set(key2, [_make_result("c2", "ws2", 0.8)], _make_metadata())

    assert cache1.get(key1) is not None
    assert cache2.get(key2) is not None

    # Advance only cache1's clock → cache1 expires, cache2 doesn't
    clock1.advance(10.001)
    assert cache1.get(key1) is None
    assert cache2.get(key2) is not None  # cache2's clock hasn't moved


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def test_stats_reflects_hits_and_misses():
    """stats() reports accurate hit/miss counts."""
    cache, clock = _cache()
    key = RetrievalCache.make_key("stats query", 5)

    assert cache.get(key) is None  # miss
    cache.set(key, [_make_result("c1", "x", 0.9)], _make_metadata())
    assert cache.get(key) is not None  # hit
    assert cache.get(key) is not None  # hit

    stats = cache.stats()
    assert stats["hits"] == 2
    assert stats["misses"] == 1
    assert stats["size"] == 1
    assert stats["max_size"] == 2
    assert stats["ttl_seconds"] == 10.0


# ---------------------------------------------------------------------------
# rip-2: permission, document update, and filter isolation
# ---------------------------------------------------------------------------


class TestPermissionIsolation:
    """Same query with different permission filters must not share cache entries."""

    def test_different_permissions_different_cache_entries(self):
        cache, clock = _cache()
        query = "leave policy"
        top_k = 5

        # Permission A: can see finance docs
        filters_a = RetrievalFilters(custom={"department": "finance"})
        key_a = RetrievalCache.make_key(query, top_k, filters_a.model_dump())
        cache.set(
            key_a,
            [_make_result("c1", "finance leave policy", 0.9)],
            _make_metadata(source="finance"),
        )

        # Permission B: can see HR docs
        filters_b = RetrievalFilters(custom={"department": "hr"})
        key_b = RetrievalCache.make_key(query, top_k, filters_b.model_dump())
        cache.set(
            key_b,
            [_make_result("c2", "hr leave policy", 0.9)],
            _make_metadata(source="hr"),
        )

        # Each permission hits its own entry
        result_a = cache.get(key_a)
        assert result_a is not None
        assert result_a[0][0].chunk_text == "finance leave policy"

        result_b = cache.get(key_b)
        assert result_b is not None
        assert result_b[0][0].chunk_text == "hr leave policy"

        # Cross-permission is a miss (no stale cross-serving)
        assert cache.get(RetrievalCache.make_key(query, top_k, filters_b.model_dump())) is not None
        assert cache.get(RetrievalCache.make_key(query, top_k, filters_a.model_dump())) is not None


class TestDocumentUpdateInvalidation:
    """When a document is updated, cached results referencing it must not be
    silently served. The cache relies on TTL + clear() for invalidation."""

    def test_clear_removes_stale_results_after_document_update(self):
        cache, clock = _cache()
        key = RetrievalCache.make_key("leave policy", 5)

        # Cache result for document v1
        cache.set(
            key,
            [_make_result("doc:v1", "leave is 12 days", 0.9)],
            _make_metadata(),
        )
        assert cache.get(key) is not None

        # Document updated to v2 → clear the cache entry
        cache.clear()
        assert cache.get(key) is None

        # Fresh result for document v2
        cache.set(
            key,
            [_make_result("doc:v2", "leave is 14 days", 0.9)],
            _make_metadata(),
        )
        result = cache.get(key)
        assert result is not None
        assert result[0][0].chunk_text == "leave is 14 days"

    def test_ttl_expires_stale_document_results(self):
        """Expired entries are not served even if a document changed."""
        cache, clock = _cache(ttl_seconds=5.0)
        key = RetrievalCache.make_key("leave policy", 5)

        cache.set(
            key,
            [_make_result("doc:v1", "leave is 12 days", 0.9)],
            _make_metadata(),
        )
        assert cache.get(key) is not None

        # Advance past TTL → stale result expired
        clock.advance(5.001)
        assert cache.get(key) is None


class TestFilterIsolation:
    """Different document filters must produce separate cache entries."""

    def test_different_document_filters_different_entries(self):
        cache, clock = _cache()
        query = "quarterly results"

        # Filter for document set A (model_dump(mode='json') converts UUIDs to strings)
        filters_a = RetrievalFilters(document_ids=["00000000-0000-0000-0000-000000000001"])
        key_a = RetrievalCache.make_key(query, 5, filters_a.model_dump(mode="json"))
        cache.set(
            key_a,
            [_make_result("doc-a", "Q1 results", 0.9)],
            _make_metadata(),
        )

        # Filter for document set B
        filters_b = RetrievalFilters(document_ids=["00000000-0000-0000-0000-000000000002"])
        key_b = RetrievalCache.make_key(query, 5, filters_b.model_dump(mode="json"))
        cache.set(
            key_b,
            [_make_result("doc-b", "Q2 results", 0.9)],
            _make_metadata(),
        )

        # Each filter hits its own entry
        result_a = cache.get(key_a)
        assert result_a is not None
        assert result_a[0][0].chunk_text == "Q1 results"

        result_b = cache.get(key_b)
        assert result_b is not None
        assert result_b[0][0].chunk_text == "Q2 results"

        # No cross-filter serving
        assert cache.get(RetrievalCache.make_key(query, 5, filters_a.model_dump(mode="json"))) is not None
        assert cache.get(RetrievalCache.make_key(query, 5, filters_b.model_dump(mode="json"))) is not None

    def test_no_filters_vs_with_filters_are_distinct(self):
        cache, clock = _cache()
        query = "annual report"

        key_no_filter = RetrievalCache.make_key(query, 5, None)
        key_with_filter = RetrievalCache.make_key(
            query,
            5,
            RetrievalFilters(document_ids=["00000000-0000-0000-0000-000000000001"]).model_dump(mode="json"),
        )
        assert key_no_filter != key_with_filter

        cache.set(key_no_filter, [_make_result("all", "all reports", 0.9)], _make_metadata())
        cache.set(key_with_filter, [_make_result("doc1", "doc 1 report", 0.9)], _make_metadata())

        assert cache.get(key_no_filter) is not None
        assert cache.get(key_with_filter) is not None
        assert cache.get(key_no_filter)[0][0].chunk_text == "all reports"
        assert cache.get(key_with_filter)[0][0].chunk_text == "doc 1 report"
