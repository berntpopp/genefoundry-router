"""Zstd-compressed byte codec and optional SQLite WAL store for gateway response caching.

Zero new third-party dependencies: uses Python 3.14 stdlib ``compression.zstd``,
``sqlite3`` (WAL mode), and ``pydantic_core`` (already bundled via pydantic).
"""

from __future__ import annotations

import compression.zstd as zstd
import contextlib
import copy
import hashlib
import json
import sqlite3
import struct
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pydantic_core
import structlog
from fastmcp.tools.base import ToolResult
from mcp.types import ContentBlock, TextContent
from pydantic import TypeAdapter

log = structlog.get_logger(__name__)

_CONTENT_ADAPTER: TypeAdapter[list[ContentBlock]] = TypeAdapter(list[ContentBlock])
_HEADER_STRUCT = struct.Struct(">I")
_ZSTD_LEVEL = 3
_WAL_MAX_BYTES = 512 * 1024 * 1024
_WAL_PURGE_EVERY = 256  # puts between purges of expired rows


def estimate_size(value: Any) -> int:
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


def clone_result(result: Any) -> Any:
    """Return an isolated deep copy of a tool result (used on fallback write and singleflight)."""
    return result.model_copy(deep=True) if hasattr(result, "model_copy") else copy.deepcopy(result)


def stamp_cached_hit(result: Any) -> Any:
    """Stamp ``cached=True`` on a cloned fallback result."""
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


def clone_exception(exc: Exception) -> Exception:
    """Return an isolated shallow copy of ``exc`` so concurrent waiters don't share tracebacks."""
    try:
        cloned = copy.copy(exc)
    except Exception:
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


def make_cache_key(
    tool_name: str,
    arguments: dict[str, Any] | None,
    *,
    data_version: str | None = None,
) -> str:
    """Construct an exact, deterministic cache key from tool name, arguments, and optional version."""
    arg_hash = canonicalize_arguments(arguments)
    prefix = f"{tool_name}@{data_version}" if data_version else tool_name
    return f"{prefix}:{arg_hash}" if arg_hash else f"{prefix}:_empty"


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


def _encode_uncompressed(result: Any) -> bytes | None:
    """Serialize a ``ToolResult`` or ``dict`` to compact framed UTF-8 JSON bytes.

    Returns ``None`` for arbitrary non-JSON-serializable objects (e.g. test doubles),
    so the caller can fall back to storing an isolated object clone.
    """
    if isinstance(result, ToolResult):
        sc = result.structured_content
        if (
            len(result.content) == 1
            and isinstance(result.content[0], TextContent)
            and result.content[0].annotations is None
            and result.content[0].meta is None
            and sc is not None
        ):
            with contextlib.suppress(Exception):
                text_bytes = result.content[0].text.encode("utf-8")
                sc_bytes = pydantic_core.to_json(sc)
                if text_bytes == sc_bytes:
                    hdr = pydantic_core.to_json({"m": result.meta, "e": result.is_error})
                    return b"M" + _HEADER_STRUCT.pack(len(hdr)) + hdr + text_bytes

        blocks: list[Any] = []
        for block in result.content:
            if isinstance(block, TextContent):
                ann = (
                    block.annotations.model_dump(mode="json")
                    if block.annotations is not None and hasattr(block.annotations, "model_dump")
                    else block.annotations
                )
                blocks.append(
                    {
                        "type": "text",
                        "text": block.text,
                        "annotations": ann,
                        "meta": block.meta,
                    }
                )
            elif hasattr(block, "model_dump"):
                blocks.append(block.model_dump(mode="json"))
            else:
                blocks.append(block)
        try:
            return b"F" + pydantic_core.to_json(
                {"c": blocks, "sc": sc, "m": result.meta, "e": result.is_error}
            )
        except Exception:
            return None

    if isinstance(result, dict):
        try:
            return b"D" + pydantic_core.to_json(result)
        except Exception:
            return None

    return None


def encode_cached_value(result: Any, *, level: int = _ZSTD_LEVEL) -> bytes | None:
    """Serialize and zstd-compress ``result`` into immutable bytes (or ``None`` on fallback)."""
    raw = _encode_uncompressed(result)
    if raw is None:
        return None
    return zstd.compress(raw, level=level)


def _stamp_fresh_tool_result(
    blocks: list[ContentBlock],
    sc: dict[str, Any] | None,
    meta: dict[str, Any] | None,
    is_error: bool,
    *,
    stale: bool = False,
) -> ToolResult:
    out_meta = dict(meta) if isinstance(meta, dict) else {}
    out_meta["cached"] = True
    if stale:
        out_meta["cache_stale"] = True
    if isinstance(sc, dict):
        inner = sc.get("_meta")
        if isinstance(inner, dict):
            inner["cached"] = True
            if stale:
                inner["cache_stale"] = True
    return ToolResult.model_construct(
        content=blocks,
        structured_content=sc,
        meta=out_meta,
        is_error=is_error,
    )


def decode_cached_value(blob: bytes, *, stale: bool = False) -> Any:
    """Decompress and reconstruct a fresh, mutation-isolated result with ``cached=True``."""
    raw = zstd.decompress(blob)
    tag = raw[:1]
    if tag == b"M":
        hlen = _HEADER_STRUCT.unpack(raw[1:5])[0]
        hdr = pydantic_core.from_json(raw[5 : 5 + hlen])
        tb = raw[5 + hlen :]
        blocks: list[ContentBlock] = [
            TextContent.model_construct(
                type="text",
                text=tb.decode("utf-8"),
                annotations=None,
                meta=None,
            )
        ]
        sc = pydantic_core.from_json(tb)
        return _stamp_fresh_tool_result(blocks, sc, hdr["m"], bool(hdr["e"]), stale=stale)

    if tag == b"F":
        data = pydantic_core.from_json(raw[1:])
        raw_blocks = data["c"]
        if all(
            isinstance(b, dict) and b.get("type") == "text" and b.get("annotations") is None
            for b in raw_blocks
        ):
            blocks = [
                TextContent.model_construct(
                    type="text", text=b["text"], annotations=None, meta=b.get("meta")
                )
                for b in raw_blocks
            ]
        else:
            blocks = _CONTENT_ADAPTER.validate_python(raw_blocks)
        return _stamp_fresh_tool_result(blocks, data["sc"], data["m"], bool(data["e"]), stale=stale)

    if tag == b"D":
        obj = pydantic_core.from_json(raw[1:])
        if isinstance(obj, dict):
            inner = obj.get("_meta")
            if isinstance(inner, dict):
                inner["cached"] = True
                if stale:
                    inner["cache_stale"] = True
        return obj

    raise ValueError(f"Unsupported cache frame tag: {tag!r}")


class SqliteWalStore:
    """Optional L2 persistent SQLite WAL backing store for zstd cache blobs."""

    def __init__(
        self, path: str | Path, *, stale_ttl: int = 0, max_bytes: int = _WAL_MAX_BYTES
    ) -> None:
        self._max_bytes = max_bytes
        self._puts = 0
        self.path = Path(path)
        self._stale_ttl = max(0, int(stale_ttl))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tool_cache ("
            "  cache_key TEXT PRIMARY KEY,"
            "  tool_name TEXT NOT NULL,"
            "  namespace TEXT NOT NULL,"
            "  payload BLOB NOT NULL,"
            "  size_bytes INTEGER NOT NULL,"
            "  created_at REAL NOT NULL,"
            "  expires_at REAL NOT NULL"
            ")"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_cache_ns ON tool_cache(namespace)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tool_cache_exp ON tool_cache(expires_at)"
        )
        self._purge()
        self._conn.commit()

    def _purge(self) -> None:
        """Drop rows past their stale window, then the oldest rows until under the byte cap."""
        self._conn.execute(
            "DELETE FROM tool_cache WHERE expires_at <= ?", (time.time() - self._stale_ttl,)
        )
        while self._used_bytes() > self._max_bytes:
            deleted = self._conn.execute(
                "DELETE FROM tool_cache WHERE cache_key IN "
                "(SELECT cache_key FROM tool_cache ORDER BY expires_at LIMIT ?)",
                (_WAL_PURGE_EVERY,),
            ).rowcount
            if deleted <= 0:
                break

    def _used_bytes(self) -> int:
        """Bytes in live pages; freed pages are reused, so capping these caps the file."""
        pages, free, size = (
            int(self._conn.execute(f"PRAGMA {name}").fetchone()[0])
            for name in ("page_count", "freelist_count", "page_size")
        )
        return (pages - free) * size

    def _failed(self, op: str, exc: sqlite3.Error) -> None:
        """A cache fault (disk full, locked, corrupt) is a miss, never a failed tool call."""
        log.warning("tool_cache_wal_failed", op=op, error_type=type(exc).__name__)
        with contextlib.suppress(sqlite3.Error):
            self._conn.rollback()

    def get(
        self, key: str, *, allow_stale_until: float | None = None
    ) -> tuple[bytes, float, str, str, int] | None:
        """Return ``(payload, expires_at_wall, tool_name, namespace, size_bytes)`` if present.

        Rows past ``expires_at`` but still within ``stale_ttl`` are preserved on normal
        (``allow_stale_until=None``) lookups so SWR fallback can still serve them if upstream
        subsequently fails. Rows past ``expires_at + stale_ttl`` are evicted.
        """
        with self._lock:
            try:
                return self._get(key, allow_stale_until)
            except sqlite3.Error as exc:
                self._failed("get", exc)
                return None

    def _get(
        self, key: str, allow_stale_until: float | None
    ) -> tuple[bytes, float, str, str, int] | None:
        now = time.time()
        row = self._conn.execute(
            "SELECT payload, expires_at, tool_name, namespace, size_bytes "
            "FROM tool_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        payload, exp_wall, tool_name, ns, size_bytes = row
        exp_f = float(exp_wall)
        if now >= exp_f + self._stale_ttl:
            self._conn.execute("DELETE FROM tool_cache WHERE cache_key = ?", (key,))
            self._conn.commit()
            return None
        cutoff = allow_stale_until if allow_stale_until is not None else now
        if cutoff >= exp_f:
            return None
        return (bytes(payload), exp_f, str(tool_name), str(ns), int(size_bytes))

    def put(
        self,
        key: str,
        tool_name: str,
        namespace: str,
        payload: bytes,
        size_bytes: int,
        created_at: float,
        expires_at_wall: float,
    ) -> None:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO tool_cache "
                    "(cache_key, tool_name, namespace, payload, size_bytes, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (key, tool_name, namespace, payload, size_bytes, created_at, expires_at_wall),
                )
                self._puts += 1
                if self._puts % _WAL_PURGE_EVERY == 0:
                    self._purge()
                self._conn.commit()
            except sqlite3.Error as exc:
                self._failed("put", exc)

    def delete_matching(
        self,
        *,
        key: str | None = None,
        tool_name: str | None = None,
        namespace: str | None = None,
    ) -> int:
        """Delete rows matching ANY given criterion, as the in-memory tier does."""
        clauses: list[str] = []
        params: list[str] = []
        if key is not None:
            clauses.append("cache_key = ?")
            params.append(key)
        if namespace is not None:
            clauses.append("namespace = ?")
            params.append(namespace)
        if tool_name is not None:
            escaped = tool_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("tool_name = ? OR tool_name LIKE ? ESCAPE '\\'")
            params += [tool_name, f"%\\_{escaped}"]
        if not clauses:
            return 0
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM tool_cache WHERE {' OR '.join(clauses)}",  # noqa: S608 - constants
                params,
            )
            self._conn.commit()
            return cur.rowcount

    def clear(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tool_cache")
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()
