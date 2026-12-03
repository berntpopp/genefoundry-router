"""Gateway response caching tier for deterministic slow tools (issue #213).

Provides in-memory response caching with configurable per-tool/per-backend TTLs,
canonicalized argument hashing, cache invalidation, and Prometheus observability metrics.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import structlog
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult

from genefoundry_router.observability import TOOL_CACHE_HITS, TOOL_CACHE_MISSES
from genefoundry_router.pinned_mode import PinnedMode, request_mode
from genefoundry_router.registry import BackendDef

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

_SYNTHETIC_TOOLS = frozenset({"search_tools", "call_tool"})
# 16 MiB serialized cap -> ~75 MiB Python object RAM (~4.7x measured via tracemalloc on nested
# VEP ToolResults; ~64-128 MiB across mixed payloads, safely bounded inside a 1 GiB container).
DEFAULT_MAX_BYTES = 16 * 1024 * 1024


def _estimate_size(value: Any) -> int:
    """Cheap approximate serialized size of a cached tool result (no UTF-8 copy)."""
    content = getattr(value, "content", None)
    if isinstance(content, Sequence) and not isinstance(
        content, (str, bytes, bytearray, memoryview)
    ):
        total = 0
        for block in content:
            is_dict = isinstance(block, dict)
            for attr in ("text", "data"):
                v = block.get(attr) if is_dict else getattr(block, attr, None)
                if isinstance(v, (str, bytes, bytearray)):
                    total += len(v)
            res = block.get("resource") if is_dict else getattr(block, "resource", None)
            if res is not None:
                res_is_dict = isinstance(res, dict)
                for attr in ("text", "blob"):
                    v = res.get(attr) if res_is_dict else getattr(res, attr, None)
                    if isinstance(v, (str, bytes, bytearray)):
                        total += len(v)
        if total > 0:
            return total
    sc = getattr(value, "structured_content", None)
    try:
        return max(
            len(json.dumps(value if sc is None else sc, separators=(",", ":"), default=str)), 1
        )
    except Exception:
        return 256


def _clone_result(result: Any) -> Any:
    """Return an isolated deep copy of a tool result (used on cache write and singleflight handoff)."""
    return result.model_copy(deep=True) if hasattr(result, "model_copy") else copy.deepcopy(result)


def _stamp_cached_hit(result: Any) -> Any:
    """Shallow-copy only the top-level wrappers needed to stamp ``cached=True`` on a hit."""
    if isinstance(result, ToolResult) or hasattr(result, "model_copy"):
        updates: dict[str, Any] = {}
        meta = getattr(result, "meta", None)
        if isinstance(meta, dict):
            updates["meta"] = {**meta, "cached": True}
        elif hasattr(result, "meta"):
            updates["meta"] = {"cached": True}
        sc = getattr(result, "structured_content", None)
        if isinstance(sc, dict):
            sc_copy = dict(sc)
            inner_meta = sc_copy.get("_meta")
            if isinstance(inner_meta, dict):
                sc_copy["_meta"] = {**inner_meta, "cached": True}
            updates["structured_content"] = sc_copy
        content = getattr(result, "content", None)
        if isinstance(content, list):
            updates["content"] = list(content)
        return result.model_copy(update=updates)

    if isinstance(result, dict):
        copied_dict = dict(result)
        inner_meta = copied_dict.get("_meta")
        if isinstance(inner_meta, dict):
            copied_dict["_meta"] = {**inner_meta, "cached": True}
        return copied_dict

    return copy.copy(result)


def _clone_exception(exc: Exception) -> Exception:
    """Return an isolated shallow copy of ``exc`` so concurrent waiters don't share tracebacks."""
    try:
        cloned = copy.copy(exc)
    except Exception:
        # Exceptions with non-default __init__ (e.g. httpx2.HTTPStatusError) fail __reduce__.
        try:
            cloned = type(exc).__new__(type(exc))
            cloned.args = exc.args
            if hasattr(exc, "__dict__"):
                cloned.__dict__.update(exc.__dict__)
            for cls in type(exc).__mro__:
                slots = cls.__dict__.get("__slots__", ())
                for slot in (slots,) if isinstance(slots, str) else slots:
                    if slot not in ("__dict__", "__weakref__") and hasattr(exc, slot):
                        setattr(cloned, slot, getattr(exc, slot))
        except Exception:
            return exc
    if hasattr(cloned, "__notes__") and isinstance(cloned.__notes__, list):
        cloned.__notes__ = list(cloned.__notes__)
    cloned.__traceback__ = None
    cloned.__cause__ = exc.__cause__
    cloned.__context__ = exc.__context__
    cloned.__suppress_context__ = exc.__suppress_context__
    return cloned


def _normalize_obj(obj: Any) -> Any:
    """Recursively sort dictionary keys and iterables for deterministic canonical hashing."""
    if isinstance(obj, dict):
        return {k: _normalize_obj(v) for k, v in sorted(obj.items())}
    if isinstance(obj, (list, tuple)):
        return [_normalize_obj(x) for x in obj]
    if isinstance(obj, (set, frozenset)):
        return [_normalize_obj(x) for x in sorted(obj, key=lambda x: str(x))]
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return _normalize_obj(obj.model_dump())
    if isinstance(obj, float) and obj == 0.0:
        return 0.0
    return obj


def canonicalize_arguments(arguments: dict[str, Any] | None) -> str:
    """Return a deterministic SHA-256 hash of tool arguments."""
    if not arguments:
        return ""
    normalized = _normalize_obj(arguments)
    serialized = json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def make_cache_key(tool_name: str, arguments: dict[str, Any] | None) -> str:
    """Construct an exact, deterministic cache key from tool name and arguments."""
    arg_hash = canonicalize_arguments(arguments)
    return f"{tool_name}:{arg_hash}" if arg_hash else f"{tool_name}:_empty"


def is_error_response(result: Any) -> bool:
    """True if result represents any protocol-level or envelope-level execution error."""
    if getattr(result, "is_error", False):
        return True

    sc = getattr(result, "structured_content", None)
    if isinstance(sc, dict):
        if (
            sc.get("isError") is True
            or sc.get("success") is False
            or sc.get("error_code") is not None
        ):
            return True
        inner = sc.get("result")
        if isinstance(inner, dict) and (
            inner.get("isError") is True
            or inner.get("success") is False
            or inner.get("error_code") is not None
        ):
            return True

    if sc is None:
        content = getattr(result, "content", None)
        if content is not None and not isinstance(content, (str, bytes)):
            for block in content:
                text = getattr(block, "text", None)
                if not isinstance(text, str) and isinstance(block, dict):
                    text = block.get("text")
                if not isinstance(text, str):
                    continue
                try:
                    payload = json.loads(text)
                except ValueError, TypeError:
                    continue
                if isinstance(payload, dict) and (
                    payload.get("error")
                    or payload.get("status") in ("error", "failed")
                    or is_error_response(payload)
                ):
                    return True

    if isinstance(result, dict):
        if (
            result.get("isError") is True
            or result.get("success") is False
            or result.get("error_code") is not None
        ):
            return True
        inner = result.get("result")
        if isinstance(inner, dict) and (
            inner.get("isError") is True
            or inner.get("success") is False
            or inner.get("error_code") is not None
        ):
            return True

    return False


@dataclass
class CacheEntry:
    """A cached tool execution outcome."""

    result: Any
    expires_at: float
    created_at: float
    tool_name: str
    namespace: str
    size_bytes: int = 0


class ToolResponseCache:
    """In-memory TTL LRU cache for deterministic MCP tool responses."""

    def __init__(
        self,
        registry: Sequence[BackendDef] | None = None,
        *,
        max_size: int = 10_000,
        max_bytes: int = DEFAULT_MAX_BYTES,
        default_ttls: dict[str, int] | None = None,
    ) -> None:
        self.max_size = max_size
        self.max_bytes = max_bytes
        self._backend_ttls: dict[str, int] = dict(
            default_ttls if default_ttls is not None else DEFAULT_SLOW_BACKEND_TTLS
        )
        self._tool_ttls: dict[str, int] = {}
        self._entries: OrderedDict[str, CacheEntry] = OrderedDict()
        self._total_bytes: int = 0
        self._lock = threading.Lock()
        self._hits: int = 0
        self._misses: int = 0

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

    def get_ttl(self, tool_name: str) -> int | None:
        """Resolve the TTL for a tool by checking per-tool, per-backend, or defaults."""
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
        return self._get_by_key(make_cache_key(tool_name, arguments), tool_name)

    def _get_by_key(self, key: str, tool_name: str) -> Any | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if time.monotonic() >= entry.expires_at:
                removed = self._entries.pop(key)
                self._total_bytes = max(0, self._total_bytes - removed.size_bytes)
                return None
            self._entries.move_to_end(key)
            self._hits += 1

        TOOL_CACHE_HITS.labels(namespace=entry.namespace).inc()
        log.debug("tool_cache_hit", tool=tool_name, namespace=entry.namespace)
        return _stamp_cached_hit(entry.result)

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
        self._set_by_key(make_cache_key(tool_name, arguments), tool_name, result, ttl)

    def _set_by_key(
        self, key: str, tool_name: str, result: Any, ttl: int, *, check_error: bool = True
    ) -> bool:
        # Do not cache error responses or into a disabled cache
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
        stored = _clone_result(result)

        with self._lock:
            existing = self._entries.pop(key, None)
            if existing is not None:
                self._total_bytes = max(0, self._total_bytes - existing.size_bytes)

            if len(self._entries) >= self.max_size or (
                self.max_bytes > 0 and self._total_bytes + size_bytes > self.max_bytes
            ):
                expired = [k for k, v in self._entries.items() if now_mono >= v.expires_at]
                for k in expired:
                    removed = self._entries.pop(k)
                    self._total_bytes = max(0, self._total_bytes - removed.size_bytes)
                while self._entries and (
                    len(self._entries) >= self.max_size
                    or (self.max_bytes > 0 and self._total_bytes + size_bytes > self.max_bytes)
                ):
                    _, evicted = self._entries.popitem(last=False)
                    self._total_bytes = max(0, self._total_bytes - evicted.size_bytes)

            self._entries[key] = CacheEntry(
                result=stored,
                expires_at=now_mono + ttl,
                created_at=now_wall,
                tool_name=tool_name,
                namespace=ns,
                size_bytes=size_bytes,
            )
            self._total_bytes += size_bytes
            self._entries.move_to_end(key)
        log.debug("tool_cache_set", tool=tool_name, ttl=ttl)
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
                removed = self._entries.pop(k)
                self._total_bytes = max(0, self._total_bytes - removed.size_bytes)
            return len(to_delete)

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
            return count

    @property
    def stats(self) -> dict[str, int]:
        """Cache hit, miss, size, and approximate byte statistics."""
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "size": len(self._entries),
                "bytes": self._total_bytes,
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
        key = make_cache_key(name, arguments)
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
                cached = self.cache._get_by_key(key, name)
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
                    if flight.waiters > 0:
                        flight.error_result = _clone_result(result)
                elif (
                    not self.cache._set_by_key(key, name, result, ttl, check_error=False)
                    and flight.waiters > 0
                ):
                    # Valid but uncached (e.g. > max_entry_bytes or max_size=0): share with waiters.
                    flight.shared_result = _clone_result(result)
                return result
            except Exception as exc:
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
