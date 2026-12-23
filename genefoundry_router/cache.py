"""Gateway response caching tier for deterministic slow tools (issue #213).

Provides in-memory response caching with configurable per-tool/per-backend TTLs,
canonicalized argument hashing, cache invalidation, and Prometheus observability metrics.
"""

from __future__ import annotations

import asyncio
import json  # noqa: F401 - kept for test monkeypatching via cache_mod.json
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from genefoundry_router.cache_codec import (
    SqliteWalStore,
    canonicalize_arguments,
    decode_cached_value,
    encode_cached_value,
    is_error_response,
    make_cache_key,
)
from genefoundry_router.cache_codec import clone_exception as _clone_exception
from genefoundry_router.cache_codec import clone_result as _clone_result
from genefoundry_router.cache_codec import estimate_size as _estimate_size
from genefoundry_router.cache_codec import stamp_cached_hit as _stamp_cached_hit
from genefoundry_router.observability import TOOL_CACHE_HITS, TOOL_CACHE_MISSES
from genefoundry_router.pinned_mode import PinnedMode, request_mode
from genefoundry_router.registry import BackendDef
from genefoundry_router.tool_error_taxonomy import (
    UNCLASSIFIED_ERROR_CODE,
    error_code,
    result_error_code,
)

log = structlog.get_logger(__name__)

# Default TTLs (in seconds) for deterministic slow backends identified in telemetry:
# - vep (38.2s avg): static variant annotation & recoding
# - spliceai (28.7s avg): deep learning splicing predictions
# - autopvs1 (16.7s avg): static ACMG PVS1 variant classification
# - clinvar (10.5s avg): NCBI clinical significance records
DEFAULT_SLOW_BACKEND_TTLS: dict[str, int] = {
    "vep": 86400,
    "spliceai": 86400,
    "autopvs1": 86400,
    "clinvar": 86400,
}

# Live health probes: a cached answer hides an outage or a recovery (autopvs1-link#202).
_NEVER_CACHED_TOOLS = frozenset({"autopvs1_get_server_health", "vep_check_upstream_health"})
_SYNTHETIC_TOOLS = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})
# 128 MiB logical cap -> ~11 MiB zstd L3 compressed RAM (vs ~75 MiB Python heap for 16 MiB before).
DEFAULT_MAX_BYTES = 128 * 1024 * 1024
DEFAULT_STALE_TTL = 0
# The backend answered: a withdrawn record must not live on as a stale hit.
_DEFINITIVE_CODES = frozenset({"not_found", "invalid_input", "ambiguous_query"})
__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_SLOW_BACKEND_TTLS",
    "DEFAULT_STALE_TTL",
    "CacheEntry",
    "ToolResponseCache",
    "ToolResponseCacheMiddleware",
    "canonicalize_arguments",
    "is_error_response",
    "make_cache_key",
]


@dataclass
class CacheEntry:
    """A cached tool execution outcome stored as zstd-compressed bytes when serializable."""

    payload: bytes | None
    fallback: Any
    expires_at: float
    created_at: float
    tool_name: str
    namespace: str
    size_bytes: int = 0
    stored_bytes: int = 0

    @property
    def result(self) -> Any:
        """Materialize an un-stamped copy of the stored result (backwards-compat inspector)."""
        if self.payload is not None:
            return decode_cached_value(self.payload, stale=False)
        return self.fallback

    def materialize(self, *, stale: bool = False) -> Any:
        if self.payload is not None:
            return decode_cached_value(self.payload, stale=stale)
        out = _stamp_cached_hit(_clone_result(self.fallback))
        if stale:
            meta = getattr(out, "meta", None)
            if isinstance(meta, dict):
                meta["cache_stale"] = True
            sc = getattr(out, "structured_content", None)
            if isinstance(sc, dict) and isinstance(sc.get("_meta"), dict):
                sc["_meta"]["cache_stale"] = True
            elif isinstance(out, dict) and isinstance(out.get("_meta"), dict):
                out["_meta"]["cache_stale"] = True
        return out


class ToolResponseCache:
    """Zstd-compressed TTL LRU cache (with optional WAL persistence & SWR) for MCP tool responses."""

    def __init__(
        self,
        registry: Sequence[BackendDef] | None = None,
        *,
        max_size: int = 10_000,
        max_bytes: int = DEFAULT_MAX_BYTES,
        default_ttls: dict[str, int] | None = None,
        stale_ttl: int = DEFAULT_STALE_TTL,
        sqlite_path: str | Path | None = None,
    ) -> None:
        self.max_size = max_size
        self.max_bytes = max_bytes
        self.stale_ttl = max(0, stale_ttl)
        self._backend_ttls: dict[str, int] = dict(
            default_ttls if default_ttls is not None else DEFAULT_SLOW_BACKEND_TTLS
        )
        self._tool_ttls: dict[str, int] = {}
        self._backend_versions: dict[str, str] = {}
        self._entries: OrderedDict[str, CacheEntry] = OrderedDict()
        self._total_bytes: int = 0
        self._stored_bytes: int = 0
        self._lock = threading.Lock()
        self._hits: int = 0
        self._misses: int = 0
        self._wal: SqliteWalStore | None = (
            SqliteWalStore(sqlite_path, stale_ttl=self.stale_ttl) if sqlite_path else None
        )

        if registry:
            for backend in registry:
                if backend.tool_cache_ttl is not None:
                    self._backend_ttls[backend.namespace] = backend.tool_cache_ttl
                for leaf, ttl in backend.tool_cache_ttls.items():
                    qualified = (
                        leaf
                        if leaf.startswith(f"{backend.namespace}_")
                        else f"{backend.namespace}_{leaf}"
                    )
                    self._tool_ttls[qualified] = ttl

    def set_backend_version(self, namespace: str, data_version: str | None) -> None:
        """Bind a backend namespace to its current ``data_version`` for automatic invalidation."""
        cleaned = data_version.strip() if isinstance(data_version, str) else None
        with self._lock:
            prev = self._backend_versions.get(namespace)
            if cleaned:
                if prev == cleaned:
                    return
                self._backend_versions[namespace] = cleaned
            else:
                if prev is None:
                    return
                self._backend_versions.pop(namespace, None)
        log.info(
            "backend_data_version_updated",
            namespace=namespace,
            previous=prev,
            data_version=cleaned,
        )

    def get_backend_version(self, namespace: str) -> str | None:
        with self._lock:
            return self._backend_versions.get(namespace)

    def _scoped_key(self, tool_name: str, arguments: dict[str, Any] | None) -> str:
        ns = tool_name.split("_", 1)[0]
        return make_cache_key(tool_name, arguments, data_version=self.get_backend_version(ns))

    def get_ttl(self, tool_name: str) -> int | None:
        """Resolve the TTL for a tool by checking per-tool, per-backend, or defaults."""
        if tool_name in _NEVER_CACHED_TOOLS:
            return None
        if tool_name in self._tool_ttls:
            return self._tool_ttls[tool_name]
        ns = tool_name.split("_", 1)[0]
        if ns in self._backend_ttls:
            return self._backend_ttls[ns]
        return None

    def is_cacheable(self, tool_name: str) -> bool:
        """True if the tool has an active, positive TTL configured."""
        ttl = self.get_ttl(tool_name)
        return ttl is not None and ttl > 0

    def get(self, tool_name: str, arguments: dict[str, Any] | None) -> Any | None:
        """Fetch a cached response if valid and unexpired; returns None on miss."""
        if not self.is_cacheable(tool_name):
            return None
        return self._get_by_key(self._scoped_key(tool_name, arguments), tool_name)

    def _evict_entry_locked(self, key: str) -> CacheEntry | None:
        removed = self._entries.pop(key, None)
        if removed is not None:
            self._total_bytes = max(0, self._total_bytes - removed.size_bytes)
            self._stored_bytes = max(0, self._stored_bytes - removed.stored_bytes)
        return removed

    def _insert_entry_locked(self, key: str, entry: CacheEntry, now_mono: float) -> None:
        self._evict_entry_locked(key)
        if len(self._entries) >= self.max_size or (
            self.max_bytes > 0 and self._total_bytes + entry.size_bytes > self.max_bytes
        ):
            expired = [
                k for k, v in self._entries.items() if now_mono >= v.expires_at + self.stale_ttl
            ]
            for k in expired:
                self._evict_entry_locked(k)
            while self._entries and (
                len(self._entries) >= self.max_size
                or (self.max_bytes > 0 and self._total_bytes + entry.size_bytes > self.max_bytes)
            ):
                oldest_key = next(iter(self._entries))
                self._evict_entry_locked(oldest_key)
        self._entries[key] = entry
        self._total_bytes += entry.size_bytes
        self._stored_bytes += entry.stored_bytes
        self._entries.move_to_end(key)

    def _get_by_key(self, key: str, tool_name: str, *, allow_stale: bool = False) -> Any | None:
        now_mono = time.monotonic()
        stale = False
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if now_mono >= entry.expires_at:
                    if (
                        allow_stale
                        and self.stale_ttl > 0
                        and now_mono < entry.expires_at + self.stale_ttl
                    ):
                        stale = True
                    elif self.stale_ttl <= 0 or now_mono >= entry.expires_at + self.stale_ttl:
                        self._evict_entry_locked(key)
                        entry = None
                    else:
                        entry = None
                if entry is not None:
                    self._entries.move_to_end(key)
                    self._hits += 1

        if entry is None and self._wal is not None:
            now_wall = time.time()
            wal_row = self._wal.get(
                key,
                allow_stale_until=(now_wall - self.stale_ttl)
                if (allow_stale and self.stale_ttl > 0)
                else None,
            )
            if wal_row is not None:
                payload, exp_wall, tname, ns, sz = wal_row
                remaining = exp_wall - now_wall
                if remaining > 0 or (allow_stale and remaining + self.stale_ttl > 0):
                    stale = remaining <= 0
                    entry = CacheEntry(
                        payload=payload,
                        fallback=None,
                        expires_at=now_mono + remaining,
                        created_at=now_wall,
                        tool_name=tname,
                        namespace=ns,
                        size_bytes=sz,
                        stored_bytes=len(payload),
                    )
                    with self._lock:
                        if self.max_size > 0:
                            self._insert_entry_locked(key, entry, now_mono)
                        self._hits += 1

        if entry is None:
            return None

        TOOL_CACHE_HITS.labels(namespace=entry.namespace).inc()
        log.debug("tool_cache_hit", tool=tool_name, namespace=entry.namespace, stale=stale)
        return entry.materialize(stale=stale)

    def record_miss(self, namespace: str) -> None:
        """Record an observed cache miss."""
        with self._lock:
            self._misses += 1
        TOOL_CACHE_MISSES.labels(namespace=namespace).inc()

    def set(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        result: Any,
        ttl: int | None = None,
    ) -> None:
        """Store a successful tool result in cache."""
        if ttl is None:
            ttl = self.get_ttl(tool_name)
        if ttl is None or ttl <= 0:
            return
        self._set_by_key(self._scoped_key(tool_name, arguments), tool_name, result, ttl)

    def _set_by_key(
        self, key: str, tool_name: str, result: Any, ttl: int, *, check_error: bool = True
    ) -> bool:
        if self.max_size <= 0 or (check_error and is_error_response(result)):
            return False

        size_bytes = _estimate_size(result)
        if self.max_bytes > 0:
            max_entry_bytes = max(1, self.max_bytes // 8)
            if size_bytes > max_entry_bytes:
                return False

        now_mono = time.monotonic()
        now_wall = time.time()
        ns = tool_name.split("_", 1)[0]
        payload = encode_cached_value(result)
        fallback = None if payload is not None else _clone_result(result)
        stored_bytes = len(payload) if payload is not None else size_bytes

        entry = CacheEntry(
            payload=payload,
            fallback=fallback,
            expires_at=now_mono + ttl,
            created_at=now_wall,
            tool_name=tool_name,
            namespace=ns,
            size_bytes=size_bytes,
            stored_bytes=stored_bytes,
        )
        with self._lock:
            self._insert_entry_locked(key, entry, now_mono)

        if self._wal is not None and payload is not None:
            self._wal.put(key, tool_name, ns, payload, size_bytes, now_wall, now_wall + ttl)

        log.debug("tool_cache_set", tool=tool_name, ttl=ttl, stored_bytes=stored_bytes)
        return True

    def invalidate(
        self,
        *,
        key: str | None = None,
        tool_name: str | None = None,
        namespace: str | None = None,
    ) -> int:
        """Invalidate cache entries matching key, tool name, or namespace."""
        with self._lock:
            to_delete: list[str] = []
            for k, entry in self._entries.items():
                if (
                    (key is not None and k == key)
                    or (
                        tool_name is not None
                        and (
                            entry.tool_name == tool_name
                            or entry.tool_name.split("_", 1)[-1] == tool_name
                        )
                    )
                    or (namespace is not None and entry.namespace == namespace)
                ):
                    to_delete.append(k)
            for k in to_delete:
                self._evict_entry_locked(k)
            count = len(to_delete)
        if self._wal is not None:
            self._wal.delete_matching(key=key, tool_name=tool_name, namespace=namespace)
        return count

    def invalidate_tool(self, tool_name: str) -> int:
        """Invalidate all cached results for a specific tool."""
        return self.invalidate(tool_name=tool_name)

    def invalidate_namespace(self, namespace: str) -> int:
        """Invalidate all cached results for a specific namespace."""
        return self.invalidate(namespace=namespace)

    def clear(self) -> int:
        """Purge all cached entries."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._total_bytes = 0
            self._stored_bytes = 0
        if self._wal is not None:
            self._wal.clear()
        return count

    def close(self) -> None:
        if self._wal is not None:
            self._wal.close()

    @property
    def stats(self) -> dict[str, int]:
        """Cache hit, miss, size, logical byte, and compressed byte statistics."""
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "size": len(self._entries),
                "bytes": self._total_bytes,
                "stored_bytes": self._stored_bytes,
            }


_UNSET = object()
_MAX_SINGLEFLIGHT_RETRIES = 3


@dataclass
class _Inflight:
    """Coordination slot for singleflight coalescing of concurrent cache misses."""

    event: asyncio.Event
    waiters: int = 0
    shared_result: Any = _UNSET
    error_result: Any = _UNSET
    error: Exception | None = None


def _extract_result_data_version(result: Any) -> str | None:
    sc = getattr(result, "structured_content", None)
    obj = sc if isinstance(sc, dict) else (result if isinstance(result, dict) else None)
    if obj is None:
        return None
    meta = obj.get("_meta")
    if isinstance(meta, dict):
        ver = meta.get("data_version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    return None


def _is_definitive(result: Any) -> bool:
    """True when an error result is the backend's own answer, not an outage (code in the
    structured payload, or in the text block when there is none)."""
    code = result_error_code(result)
    if code == UNCLASSIFIED_ERROR_CODE:
        content = getattr(result, "content", None)
        text = getattr(content[0], "text", None) if isinstance(content, list) and content else None
        code = error_code(ValueError(text)) if isinstance(text, str) else code
    return code in _DEFINITIVE_CODES


class ToolResponseCacheMiddleware(Middleware):
    """FastMCP Middleware hooking tool invocations for response caching + singleflight."""

    def __init__(self, cache: ToolResponseCache, pinned_default: PinnedMode = "default") -> None:
        self.cache = cache
        self.pinned_default = pinned_default
        self._inflight: dict[str, _Inflight] = {}

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        name = getattr(context.message, "name", "") or ""
        if name in _SYNTHETIC_TOOLS:
            return await call_next(context)
        ttl = self.cache.get_ttl(name)
        if ttl is None or ttl <= 0:
            return await call_next(context)

        arguments = getattr(context.message, "arguments", None)
        mode = request_mode(self.pinned_default)
        if mode != self.pinned_default:  # hint rewrites follow the request's mode (#320)
            arguments = {**(arguments or {}), "\x00pinned_mode": mode}
        key = self.cache._scoped_key(name, arguments)
        ns = name.split("_", 1)[0]

        for _ in range(_MAX_SINGLEFLIGHT_RETRIES):
            cached = self.cache._get_by_key(key, name)
            if cached is not None:
                return cached

            inflight = self._inflight.get(key)
            if inflight is not None:
                inflight.waiters += 1
                try:
                    await inflight.event.wait()
                finally:
                    inflight.waiters -= 1
                cached = self.cache._get_by_key(self.cache._scoped_key(name, arguments), name)
                if cached is not None:
                    return cached
                if inflight.shared_result is not _UNSET:
                    return _clone_result(inflight.shared_result)
                if inflight.error is not None:
                    raise _clone_exception(inflight.error)
                if inflight.error_result is not _UNSET:
                    return _clone_result(inflight.error_result)
                # Leader was cancelled (or entry evicted before wake); take over or re-coalesce.
                continue

            flight = _Inflight(event=asyncio.Event())
            self._inflight[key] = flight
            try:
                self.cache.record_miss(ns)
                result = await call_next(context)
                # Keep synchronous (no await) through finally so no late waiter slips in uncloned.
                if is_error_response(result):
                    stale = (
                        None
                        if _is_definitive(result)
                        else self.cache._get_by_key(key, name, allow_stale=True)
                    )
                    if stale is not None:
                        if flight.waiters > 0:
                            flight.shared_result = _clone_result(stale)
                        return stale
                    if flight.waiters > 0:
                        flight.error_result = _clone_result(result)
                else:
                    res_ver = _extract_result_data_version(result)
                    if res_ver and self.cache.get_backend_version(ns) != res_ver:
                        self.cache.set_backend_version(ns, res_ver)
                    # Always recompute store_key: X-GF-Data-Version HTTP hook or _meta.data_version
                    # may have updated the namespace version while call_next was in flight.
                    store_key = self.cache._scoped_key(name, arguments)
                    stored = self.cache._set_by_key(store_key, name, result, ttl, check_error=False)
                    if flight.waiters > 0 and (not stored or store_key != key):
                        flight.shared_result = _clone_result(result)
                return result
            except Exception as exc:
                stale = (
                    None
                    if error_code(exc) in _DEFINITIVE_CODES
                    else self.cache._get_by_key(key, name, allow_stale=True)
                )
                if stale is not None:
                    log.warning("tool_cache_swr_fallback", tool=name, error_type=type(exc).__name__)
                    if flight.waiters > 0:
                        flight.shared_result = _clone_result(stale)
                    return stale
                # BaseException (incl. CancelledError) intentionally bypasses flight.error.
                flight.error = exc
                raise
            finally:
                if self._inflight.get(key) is flight:
                    self._inflight.pop(key, None)
                flight.event.set()
        # Retry budget exhausted after repeated leader cancellations/evictions.
        cached = self.cache._get_by_key(key, name)
        if cached is not None:
            return cached
        self.cache.record_miss(ns)
        return await call_next(context)
