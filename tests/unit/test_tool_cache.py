from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from genefoundry_router.cache import (
    ToolResponseCache,
    ToolResponseCacheMiddleware,
    canonicalize_arguments,
    make_cache_key,
)
from genefoundry_router.registry import BackendDef


def test_canonicalize_arguments_ordering_and_nesting() -> None:
    arg1 = {"b": 2, "a": 1, "nested": {"y": [1, 2], "x": "val", "tuple": (3, {"k": "v"})}}
    arg2 = {"a": 1, "nested": {"x": "val", "tuple": [3, {"k": "v"}], "y": [1, 2]}, "b": 2}
    assert canonicalize_arguments(arg1) == canonicalize_arguments(arg2)
    assert make_cache_key("test_tool", arg1) == make_cache_key("test_tool", arg2)

    # Sets and negative zero canonicalization
    assert canonicalize_arguments({"tags": {"b", "a"}}) == canonicalize_arguments(
        {"tags": {"a", "b"}}
    )
    assert canonicalize_arguments({"val": -0.0}) == canonicalize_arguments({"val": 0.0})


def test_canonicalize_arguments_empty() -> None:
    assert canonicalize_arguments(None) == ""
    assert canonicalize_arguments({}) == ""
    assert make_cache_key("test_tool", None) == "test_tool:_empty"
    assert make_cache_key("test_tool", {}) == "test_tool:_empty"


def test_canonicalize_arguments_different_args() -> None:
    key1 = make_cache_key("tool", {"gene": "BRCA1"})
    key2 = make_cache_key("tool", {"gene": "BRCA2"})
    assert key1 != key2


def test_ttl_defaults_for_slow_backends() -> None:
    cache = ToolResponseCache()
    assert cache.get_ttl("vep_recode_variant") == 86400
    assert cache.get_ttl("spliceai_predict_splicing") == 86400
    assert cache.get_ttl("autopvs1_get_variant_pvs1_data") == 86400
    assert cache.get_ttl("clinvar_get_variant") == 86400
    assert cache.get_ttl("gnomad_search_genes") is None
    assert cache.is_cacheable("vep_recode_variant") is True
    assert cache.is_cacheable("gnomad_search_genes") is False


def test_health_probes_are_never_cached() -> None:
    backends = [
        BackendDef(name="autopvs1", url_env="X", namespace="autopvs1", tool_cache_ttl=86400)
    ]
    cache = ToolResponseCache(backends)
    assert cache.is_cacheable("autopvs1_get_variant_pvs1_data") is True
    assert cache.is_cacheable("autopvs1_get_server_health") is False
    assert cache.is_cacheable("vep_check_upstream_health") is False


def test_ttl_overrides_from_registry() -> None:
    backends = [
        BackendDef(
            name="vep",
            url_env="X",
            namespace="vep",
            tool_cache_ttl=3600,
            tool_cache_ttls={"annotate_variant": 7200},
        ),
        BackendDef(
            name="spliceai",
            url_env="Y",
            namespace="spliceai",
            tool_cache_ttl=0,  # disabled
        ),
        BackendDef(
            name="gnomad",
            url_env="Z",
            namespace="gnomad",
            tool_cache_ttl=1800,  # enabled for custom backend
        ),
    ]
    cache = ToolResponseCache(backends)
    # Tool-specific override wins
    assert cache.get_ttl("vep_annotate_variant") == 7200
    # Backend-level override wins over built-in 86400
    assert cache.get_ttl("vep_recode_variant") == 3600
    # Disabled (ttl=0)
    assert cache.get_ttl("spliceai_predict_splicing") == 0
    assert cache.is_cacheable("spliceai_predict_splicing") is False
    # Custom backend enabled
    assert cache.get_ttl("gnomad_search_genes") == 1800
    assert cache.is_cacheable("gnomad_search_genes") is True


def test_cache_set_get_and_meta_injection() -> None:
    cache = ToolResponseCache()
    payload = {"gene": "BRCA1", "_meta": {"tool": "vep_recode_variant", "elapsed_ms": 38000}}
    result = ToolResult(
        structured_content=payload,
        content=[TextContent(type="text", text="BRCA1")],
        is_error=False,
    )

    args = {"variant": "13-32315474-C-T"}
    cache.set("vep_recode_variant", args, result)

    cached = cache.get("vep_recode_variant", args)
    assert cached is not None
    assert isinstance(cached, ToolResult)
    assert cached.structured_content["gene"] == "BRCA1"
    # _meta inside structured_content AND protocol-level meta should have cached=True injected
    assert cached.structured_content["_meta"]["cached"] is True
    assert cached.meta.get("cached") is True
    # Original stored copy was not corrupted
    assert cache.stats["hits"] == 1


def test_cache_dict_set_and_get() -> None:
    cache = ToolResponseCache()
    payload = {"data": [1, 2, 3], "_meta": {"tool": "clinvar_get_variant"}}
    cache.set("clinvar_get_variant", {"id": "123"}, payload)

    cached = cache.get("clinvar_get_variant", {"id": "123"})
    assert isinstance(cached, dict)
    assert cached["data"] == [1, 2, 3]
    assert cached["_meta"]["cached"] is True


def test_cache_expiration() -> None:
    backends = [BackendDef(name="vep", url_env="X", namespace="vep", tool_cache_ttl=1)]
    cache = ToolResponseCache(backends)
    result = ToolResult(structured_content={"ok": True}, content=[])
    cache.set("vep_recode_variant", {"v": "1"}, result)

    # Immediately available
    assert cache.get("vep_recode_variant", {"v": "1"}) is not None

    # Wait for expiration
    time.sleep(1.05)
    assert cache.get("vep_recode_variant", {"v": "1"}) is None


def test_cache_does_not_cache_errors() -> None:
    from mcp.types import CallToolResult

    cache = ToolResponseCache()

    # 1. ToolResult with is_error=True
    res1 = ToolResult(
        structured_content={"success": False, "error_code": "not_found"},
        content=[TextContent(type="text", text="Not found")],
        is_error=True,
    )
    cache.set("vep_recode_variant", {"v": "bad1"}, res1)
    assert cache.get("vep_recode_variant", {"v": "bad1"}) is None

    # 2. ToolResult with is_error=False but structured_content success=False (FastMCP envelope convention)
    res2 = ToolResult(
        structured_content={"success": False, "error_code": "upstream_timeout", "message": "504"},
        content=[TextContent(type="text", text="Timeout")],
        is_error=False,
    )
    cache.set("vep_recode_variant", {"v": "bad2"}, res2)
    assert cache.get("vep_recode_variant", {"v": "bad2"}) is None

    # 3. ToolResult with wrapped result {"result": {"success": False}}
    res3 = ToolResult(
        structured_content={"result": {"success": False, "error_code": "upstream_503"}},
        content=[],
        is_error=False,
    )
    cache.set("vep_recode_variant", {"v": "bad3"}, res3)
    assert cache.get("vep_recode_variant", {"v": "bad3"}) is None

    # 4. Raw dict error
    res4 = {"success": False, "isError": True, "message": "fail"}
    cache.set("vep_recode_variant", {"v": "bad4"}, res4)
    assert cache.get("vep_recode_variant", {"v": "bad4"}) is None

    # 5. MCP CallToolResult with is_error=True
    res5 = CallToolResult(content=[TextContent(type="text", text="Error")], is_error=True)
    cache.set("vep_recode_variant", {"v": "bad5"}, res5)
    assert cache.get("vep_recode_variant", {"v": "bad5"}) is None

    # 6. ToolResult with sc=None, text block JSON with error
    res6 = ToolResult(
        structured_content=None,
        content=[TextContent(type="text", text='{"error": "variant not found"}')],
        is_error=False,
    )
    cache.set("vep_recode_variant", {"v": "bad6"}, res6)
    assert cache.get("vep_recode_variant", {"v": "bad6"}) is None

    # 7. ToolResult with sc=None, text block JSON with status: error
    res7 = ToolResult(
        structured_content=None,
        content=[TextContent(type="text", text='{"status": "error", "detail": "failed"}')],
        is_error=False,
    )
    cache.set("vep_recode_variant", {"v": "bad7"}, res7)
    assert cache.get("vep_recode_variant", {"v": "bad7"}) is None

    # 8. ToolResult with sc=None, text block JSON with status: failed
    res8 = ToolResult(
        structured_content=None,
        content=[TextContent(type="text", text='{"status": "failed"}')],
        is_error=False,
    )
    cache.set("vep_recode_variant", {"v": "bad8"}, res8)
    assert cache.get("vep_recode_variant", {"v": "bad8"}) is None

    # 9. ToolResult with sc=None, valid success JSON without error -> should cache
    res9 = ToolResult(
        structured_content=None,
        content=[TextContent(type="text", text='{"status": "ok", "error": null}')],
        is_error=False,
    )
    cache.set("vep_recode_variant", {"v": "good9"}, res9)
    assert cache.get("vep_recode_variant", {"v": "good9"}) is not None


def test_cache_invalidation() -> None:
    cache = ToolResponseCache()
    cache.set("vep_recode_variant", {"v": "1"}, ToolResult(structured_content={"r": 1}, content=[]))
    cache.set(
        "vep_annotate_variant", {"v": "2"}, ToolResult(structured_content={"r": 2}, content=[])
    )
    cache.set(
        "spliceai_predict_splicing", {"v": "3"}, ToolResult(structured_content={"r": 3}, content=[])
    )

    assert cache.stats["size"] == 3

    # Invalidate specific tool
    count = cache.invalidate_tool("vep_recode_variant")
    assert count == 1
    assert cache.get("vep_recode_variant", {"v": "1"}) is None
    assert cache.get("vep_annotate_variant", {"v": "2"}) is not None

    # Invalidate by namespace
    count = cache.invalidate_namespace("vep")
    assert count == 1
    assert cache.get("vep_annotate_variant", {"v": "2"}) is None
    assert cache.get("spliceai_predict_splicing", {"v": "3"}) is not None

    # Clear all
    cache.clear()
    assert cache.stats["size"] == 0
    assert cache.get("spliceai_predict_splicing", {"v": "3"}) is None


def test_cache_max_size_eviction() -> None:
    cache = ToolResponseCache(max_size=3)
    for i in range(5):
        cache.set("vep_tool", {"i": i}, ToolResult(structured_content={"i": i}, content=[]))
    assert cache.stats["size"] <= 3


def test_cache_lru_eviction() -> None:
    cache = ToolResponseCache(max_size=2)
    cache.set("vep_tool", {"i": 1}, ToolResult(structured_content={"i": 1}, content=[]))
    cache.set("vep_tool", {"i": 2}, ToolResult(structured_content={"i": 2}, content=[]))

    # Access item 1 to make it most recently used
    assert cache.get("vep_tool", {"i": 1}) is not None

    # Insert item 3 -> should evict item 2 (least recently used), keeping item 1
    cache.set("vep_tool", {"i": 3}, ToolResult(structured_content={"i": 3}, content=[]))

    assert cache.get("vep_tool", {"i": 1}) is not None
    assert cache.get("vep_tool", {"i": 2}) is None
    assert cache.get("vep_tool", {"i": 3}) is not None

    # Updating existing item 1 should not cause another eviction
    cache.set(
        "vep_tool", {"i": 1}, ToolResult(structured_content={"i": 1, "updated": True}, content=[])
    )
    assert cache.stats["size"] == 2
    assert cache.get("vep_tool", {"i": 1}) is not None
    assert cache.get("vep_tool", {"i": 3}) is not None


@pytest.mark.asyncio
async def test_cache_middleware_intercepts_and_caches() -> None:
    cache = ToolResponseCache()
    middleware = ToolResponseCacheMiddleware(cache)

    mock_result = ToolResult(structured_content={"score": 0.99}, content=[], is_error=False)
    call_next = AsyncMock(return_value=mock_result)

    context = MagicMock()
    context.message = MagicMock()
    context.message.name = "spliceai_predict_splicing"
    context.message.arguments = {"variant": "1-100-A-T"}

    # First call: miss -> executes call_next
    res1 = await middleware.on_call_tool(context, call_next)
    assert call_next.call_count == 1
    assert res1.structured_content["score"] == 0.99
    assert cache.stats["misses"] == 1
    assert cache.stats["hits"] == 0

    # Second call with same arguments: hit -> does NOT execute call_next
    res2 = await middleware.on_call_tool(context, call_next)
    assert call_next.call_count == 1  # unchanged!
    assert res2.structured_content["score"] == 0.99
    assert cache.stats["hits"] == 1


@pytest.mark.asyncio
async def test_cache_middleware_ignores_synthetic_tools() -> None:
    cache = ToolResponseCache()
    middleware = ToolResponseCacheMiddleware(cache)

    call_next = AsyncMock(return_value={"tools": []})
    context = MagicMock()
    context.message = MagicMock()
    context.message.name = "search_tools"

    await middleware.on_call_tool(context, call_next)
    assert call_next.call_count == 1
    assert cache.stats["hits"] == 0
    assert cache.stats["misses"] == 0


def test_cache_max_bytes_eviction_and_oversized_skip() -> None:
    cache = ToolResponseCache(max_size=100, max_bytes=800)  # max_entry_bytes = 100
    # Each entry is 95 bytes (<= 100); 8 entries = 760 bytes <= 800, 9th triggers byte LRU eviction.
    for i in range(8):
        r = ToolResult(structured_content={"v": chr(ord("a") + i) * 87}, content=[], is_error=False)
        cache.set("vep_tool", {"i": i}, r)
    assert cache.stats["size"] == 8
    assert 0 < cache.stats["bytes"] <= 800

    # Oversized entry (> max_bytes) is skipped without evicting existing healthy entries
    huge = ToolResult(structured_content={"v": "x" * 1000}, content=[], is_error=False)
    cache.set("vep_tool", {"i": 99}, huge)
    assert cache.get("vep_tool", {"i": 99}) is None
    assert cache.stats["size"] == 8

    # Touch entry 0 so entry 1 is LRU, then insert entry 8 -> evicts entry 1 to stay <= 800 bytes
    assert cache.get("vep_tool", {"i": 0}) is not None
    r_new = ToolResult(structured_content={"v": "z" * 87}, content=[], is_error=False)
    cache.set("vep_tool", {"i": 8}, r_new)
    assert cache.get("vep_tool", {"i": 0}) is not None
    assert cache.get("vep_tool", {"i": 1}) is None
    assert cache.get("vep_tool", {"i": 8}) is not None
    assert cache.stats["bytes"] <= 800

    # Invalidation and clear release byte accounting cleanly
    cache.invalidate_tool("vep_tool")
    assert cache.stats["size"] == 0
    assert cache.stats["bytes"] == 0


def test_cache_per_entry_cap_skips_large_entry_without_eviction() -> None:
    # max_bytes=800 -> max_entry_bytes = max(1, 800 // 8) = 100
    cache = ToolResponseCache(max_size=100, max_bytes=800)
    # Fill 700/800 bytes (7 entries at the exact 100 B cap) so a 750 B batch WOULD flush
    # existing entries if the per-entry cap were missing.
    for i in range(7):
        entry = ToolResult(
            content=[TextContent(type="text", text=chr(ord("a") + i) * 100)],
            structured_content=None,
        )
        cache.set("vep_tool", {"i": i}, entry)
    assert cache.stats["size"] == 7
    assert cache.stats["bytes"] == 700

    # Entries > max_bytes // 8 (101 B just-over and 750 B VEP-like batch < max_bytes=800
    # where 700 + 750 > 800) are NOT cached and do NOT evict existing entries.
    just_over = ToolResult(
        content=[TextContent(type="text", text="x" * 101)], structured_content=None
    )
    large_batch = ToolResult(
        content=[TextContent(type="text", text="y" * 750)], structured_content=None
    )
    cache.set("vep_tool", {"i": 98}, just_over)
    cache.set("vep_tool", {"i": 99}, large_batch)
    assert cache.get("vep_tool", {"i": 98}) is None
    assert cache.get("vep_tool", {"i": 99}) is None
    assert cache.stats["size"] == 7
    assert cache.stats["bytes"] == 700
    for i in range(7):
        assert cache.get("vep_tool", {"i": i}) is not None

    # Tiny max_bytes (< 8) clamps per-entry cap to max(1, max_bytes // 8) == 1
    tiny = ToolResponseCache(max_size=10, max_bytes=4)
    tiny.set("vep_tool", {"i": 1}, ToolResult(content=[TextContent(type="text", text="x")]))
    tiny.set("vep_tool", {"i": 2}, ToolResult(content=[TextContent(type="text", text="xy")]))
    assert tiny.stats["size"] == 1
    assert tiny.get("vep_tool", {"i": 1}) is not None
    assert tiny.get("vep_tool", {"i": 2}) is None


@pytest.mark.asyncio
async def test_per_entry_cap_shares_oversized_batch_via_singleflight_without_eviction() -> None:
    # Mirrors the 15 MiB VEP batch in a 16 MiB cache: > max_bytes // 8, < max_bytes,
    # and existing_bytes + batch_bytes > max_bytes.
    cache = ToolResponseCache(max_size=100, max_bytes=800)  # max_entry_bytes = 100
    for i in range(7):
        cache.set(
            "vep_tool",
            {"i": i},
            ToolResult(content=[TextContent(type="text", text="a" * 100)], structured_content=None),
        )
    assert cache.stats["size"] == 7 and cache.stats["bytes"] == 700

    mw = ToolResponseCacheMiddleware(cache)
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def batch_upstream(_ctx: object) -> ToolResult:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return ToolResult(
            content=[TextContent(type="text", text="b" * 750)],
            structured_content={"batch": "b" * 750},
            is_error=False,
        )

    def _ctx() -> MagicMock:
        c = MagicMock()
        c.message = MagicMock()
        c.message.name = "vep_tool"
        c.message.arguments = {"batch": True}
        return c

    tasks = [asyncio.create_task(mw.on_call_tool(_ctx(), batch_upstream)) for _ in range(3)]
    await started.wait()
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1
    assert len(results) == 3
    results[0].structured_content["batch"] = "mutated"
    assert results[1].structured_content["batch"] == "b" * 750
    # Uncached, and none of the 7 existing entries were evicted
    assert cache.get("vep_tool", {"batch": True}) is None
    assert cache.stats["size"] == 7
    assert cache.stats["bytes"] == 700


@pytest.mark.asyncio
async def test_cache_middleware_singleflight_coalesces_concurrent_misses() -> None:
    cache = ToolResponseCache()
    middleware = ToolResponseCacheMiddleware(cache)
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_upstream(_ctx: object) -> ToolResult:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return ToolResult(structured_content={"score": 0.91}, content=[], is_error=False)

    def _ctx() -> MagicMock:
        c = MagicMock()
        c.message = MagicMock()
        c.message.name = "vep_annotate_variant"
        c.message.arguments = {"variant": "17-43094464-G-A"}
        return c

    tasks = [asyncio.create_task(middleware.on_call_tool(_ctx(), slow_upstream)) for _ in range(5)]
    await started.wait()
    await asyncio.sleep(0)  # let all waiters reach inflight.wait()
    release.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1
    assert cache.stats["misses"] == 1
    assert cache.stats["hits"] == 4
    assert all(r.structured_content["score"] == 0.91 for r in results)
    # Waiters received independent copies (mutating one does not corrupt another)
    results[1].structured_content["score"] = -1.0
    assert results[2].structured_content["score"] == 0.91


@pytest.mark.asyncio
async def test_cache_middleware_singleflight_waiter_cancel_and_leader_error() -> None:
    import httpx2

    cache = ToolResponseCache()
    middleware = ToolResponseCacheMiddleware(cache)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    req = httpx2.Request("POST", "https://spliceai.internal/mcp")
    resp = httpx2.Response(429, request=req)

    async def rate_limited_upstream(_ctx: object) -> ToolResult:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        raise httpx2.HTTPStatusError("429 Too Many Requests", request=req, response=resp)

    def _ctx() -> MagicMock:
        c = MagicMock()
        c.message = MagicMock()
        c.message.name = "spliceai_predict_splicing"
        c.message.arguments = {"variant": "1-100-A-G"}
        return c

    leader = asyncio.create_task(middleware.on_call_tool(_ctx(), rate_limited_upstream))
    await started.wait()
    waiter_cancel = asyncio.create_task(middleware.on_call_tool(_ctx(), rate_limited_upstream))
    waiter_a = asyncio.create_task(middleware.on_call_tool(_ctx(), rate_limited_upstream))
    waiter_b = asyncio.create_task(middleware.on_call_tool(_ctx(), rate_limited_upstream))
    await asyncio.sleep(0)

    # Cancelling one waiter must not affect leader or other waiters
    waiter_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter_cancel

    release.set()
    exc_leader, exc_a, exc_b = await asyncio.gather(
        leader, waiter_a, waiter_b, return_exceptions=True
    )
    # Leader failure propagates directly to waiters (1 upstream call, no retry wave)
    assert calls == 1
    assert isinstance(exc_leader, httpx2.HTTPStatusError)
    assert isinstance(exc_a, httpx2.HTTPStatusError)
    assert isinstance(exc_b, httpx2.HTTPStatusError)
    assert exc_a.response.status_code == 429
    # Waiters receive isolated exception copies (no shared mutable __traceback__)
    assert exc_a is not exc_leader
    assert exc_b is not exc_leader
    assert exc_a is not exc_b


def test_cache_estimate_size_counts_image_and_respects_max_size_zero() -> None:
    from mcp.types import ImageContent, TextContent

    from genefoundry_router.cache import _estimate_size

    img = ToolResult(
        content=[
            TextContent(type="text", text="ok"),
            ImageContent(type="image", data="A" * 50_000, mimeType="image/png"),
        ],
        structured_content=None,
    )
    assert _estimate_size(img) == 50_002

    # When structured_content is present, content is not double-counted
    both = ToolResult(
        content=[TextContent(type="text", text='{"v":"' + "x" * 100 + '"}')],
        structured_content={"v": "x" * 100},
    )
    assert _estimate_size(both) == len('{"v":"' + "x" * 100 + '"}')

    # Empty structured_content={} must fall back to measuring content (cannot bypass max_bytes)
    empty_sc = ToolResult(
        content=[TextContent(type="text", text="A" * 10_000)],
        structured_content={},
    )
    assert _estimate_size(empty_sc) == 10_000

    c_small = ToolResponseCache(max_size=10, max_bytes=1_000)
    c_small.set("vep_tool", {"i": 1}, img)
    assert c_small.stats["size"] == 0

    c_zero = ToolResponseCache(max_size=0)
    c_zero.set("vep_tool", {"i": 1}, ToolResult(structured_content={"ok": 1}, content=[]))
    assert c_zero.stats["size"] == 0


def test_estimate_size_prefers_content_without_json_dumps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from mcp.types import BlobResourceContents, EmbeddedResource, TextResourceContents

    import genefoundry_router.cache as cache_mod
    from genefoundry_router.cache import _estimate_size

    def _forbid_dumps(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("json.dumps must not run when content already has non-zero size")

    # Non-empty content (text, embedded resource blob/text, dict blocks) short-circuits json.dumps
    with monkeypatch.context() as mp:
        mp.setattr(cache_mod.json, "dumps", _forbid_dumps)
        res = ToolResult(
            content=[TextContent(type="text", text="hello world")],
            structured_content={"big": "payload" * 100},
        )
        assert _estimate_size(res) == len("hello world")

        er_blob = ToolResult(
            content=[
                EmbeddedResource(
                    type="resource",
                    resource=BlobResourceContents(uri="file:///x", blob="A" * 50_000),
                )
            ],
            structured_content={},
        )
        assert _estimate_size(er_blob) == 50_000

        er_text = ToolResult(
            content=[
                EmbeddedResource(
                    type="resource",
                    resource=TextResourceContents(uri="file:///x", text="B" * 12_345),
                )
            ],
            structured_content={},
        )
        assert _estimate_size(er_text) == 12_345

        dict_block = SimpleNamespace(
            content=[{"type": "text", "text": "C" * 500}],
            structured_content={},
        )
        assert _estimate_size(dict_block) == 500

    # Empty content (or 0-length text block) falls back to json.dumps(structured_content)
    empty_blocks = ToolResult(content=[], structured_content={"k": "v"})
    zero_len_block = ToolResult(
        content=[TextContent(type="text", text="")],
        structured_content={"k": "v"},
    )
    assert _estimate_size(empty_blocks) == len('{"k":"v"}')
    assert _estimate_size(zero_len_block) == len('{"k":"v"}')

    # Non-sequence / memoryview / generator content never crashes or exhausts iterators
    assert _estimate_size(SimpleNamespace(content=123, structured_content={"ok": True})) == len(
        '{"ok":true}'
    )
    assert _estimate_size(
        SimpleNamespace(content=memoryview(b"abc"), structured_content={"ok": True})
    ) == len('{"ok":true}')
    gen = (b for b in [TextContent(type="text", text="hi")])
    assert _estimate_size(SimpleNamespace(content=gen, structured_content={"ok": True})) == len(
        '{"ok":true}'
    )
    assert len(list(gen)) == 1


@pytest.mark.asyncio
async def test_singleflight_no_retry_wave_on_error_cancel_and_oversized() -> None:
    def _ctx(name: str = "vep_tool") -> MagicMock:
        c = MagicMock()
        c.message = MagicMock()
        c.message.name = name
        c.message.arguments = {"a": 1}
        return c

    # 1) Leader exception with 4 waiters -> propagated directly (1 upstream call, isolated copies)
    mw_err = ToolResponseCacheMiddleware(ToolResponseCache())
    err_calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def failing(_ctx: object) -> ToolResult:
        nonlocal err_calls
        err_calls += 1
        started.set()
        await release.wait()
        raise RuntimeError("upstream timeout")

    leader = asyncio.create_task(mw_err.on_call_tool(_ctx(), failing))
    await started.wait()
    waiters = [asyncio.create_task(mw_err.on_call_tool(_ctx(), failing)) for _ in range(4)]
    await asyncio.sleep(0)
    release.set()
    outcomes = await asyncio.gather(leader, *waiters, return_exceptions=True)
    assert err_calls == 1
    assert all(isinstance(o, RuntimeError) and str(o) == "upstream timeout" for o in outcomes)
    assert len({id(o) for o in outcomes}) == 5

    # 2) Leader error_result (is_error_response=True) with 4 waiters -> propagated directly (1 call)
    mw_err_res = ToolResponseCacheMiddleware(ToolResponseCache())
    err_res_calls = 0
    started_er = asyncio.Event()
    release_er = asyncio.Event()

    async def err_envelope(_ctx: object) -> ToolResult:
        nonlocal err_res_calls
        err_res_calls += 1
        started_er.set()
        await release_er.wait()
        return ToolResult(
            structured_content={"success": False, "error_code": "upstream_503"},
            content=[],
            is_error=True,
        )

    t_er = [asyncio.create_task(mw_err_res.on_call_tool(_ctx(), err_envelope)) for _ in range(5)]
    await started_er.wait()
    await asyncio.sleep(0)
    release_er.set()
    res_er = await asyncio.gather(*t_er)
    assert err_res_calls == 1
    assert all(r.structured_content["error_code"] == "upstream_503" for r in res_er)
    res_er[0].structured_content["error_code"] = "mutated"
    assert res_er[1].structured_content["error_code"] == "upstream_503"

    # 3) Leader cancellation with 4 waiters -> one waiter takes over, rest coalesce (2 calls, not 5)
    mw_can = ToolResponseCacheMiddleware(ToolResponseCache())
    can_calls = 0
    started_can = asyncio.Event()

    async def slow(_ctx: object) -> ToolResult:
        nonlocal can_calls
        can_calls += 1
        started_can.set()
        await asyncio.sleep(0.03)
        return ToolResult(structured_content={"ok": True}, content=[], is_error=False)

    leader_can = asyncio.create_task(mw_can.on_call_tool(_ctx(), slow))
    await started_can.wait()
    waiters_can = [asyncio.create_task(mw_can.on_call_tool(_ctx(), slow)) for _ in range(4)]
    await asyncio.sleep(0)
    leader_can.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader_can
    res_can = await asyncio.gather(*waiters_can)
    assert can_calls == 2
    assert all(r.structured_content == {"ok": True} for r in res_can)

    # 4) Oversized valid response (> max_bytes) shared across concurrent waiters (1 call, isolated copies)
    mw_big = ToolResponseCacheMiddleware(ToolResponseCache(max_bytes=10))
    big_calls = 0
    started_big = asyncio.Event()
    release_big = asyncio.Event()

    async def big_upstream(_ctx: object) -> ToolResult:
        nonlocal big_calls
        big_calls += 1
        started_big.set()
        await release_big.wait()
        return ToolResult(structured_content={"v": "x" * 100}, content=[], is_error=False)

    tasks_big = [asyncio.create_task(mw_big.on_call_tool(_ctx(), big_upstream)) for _ in range(5)]
    await started_big.wait()
    await asyncio.sleep(0)
    release_big.set()
    res_big = await asyncio.gather(*tasks_big)
    assert big_calls == 1
    res_big[0].structured_content["v"] = "changed"
    assert res_big[1].structured_content["v"] == "x" * 100


@pytest.mark.asyncio
async def test_uncontended_miss_avoids_duplicate_error_check_and_unneeded_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import genefoundry_router.cache as cache_mod

    err_checks = 0
    clones = 0
    orig_is_err = cache_mod.is_error_response
    orig_clone = cache_mod._clone_result

    def count_err(result: object) -> bool:
        nonlocal err_checks
        err_checks += 1
        return orig_is_err(result)

    def count_clone(result: object) -> object:
        nonlocal clones
        clones += 1
        return orig_clone(result)

    monkeypatch.setattr(cache_mod, "is_error_response", count_err)
    monkeypatch.setattr(cache_mod, "_clone_result", count_clone)

    def _ctx(i: int) -> MagicMock:
        c = MagicMock()
        c.message = MagicMock()
        c.message.name = "vep_tool"
        c.message.arguments = {"i": i}
        return c

    # Uncontended error response: 1 is_error_response check, 0 clones
    mw = ToolResponseCacheMiddleware(ToolResponseCache(max_bytes=200))  # max_entry_bytes = 25
    err_res = ToolResult(structured_content={"success": False}, content=[], is_error=True)
    await mw.on_call_tool(_ctx(1), AsyncMock(return_value=err_res))
    assert err_checks == 1
    assert clones == 0

    # Uncontended oversized valid response: 1 is_error_response check, 0 clones
    err_checks = 0
    big_res = ToolResult(structured_content={"v": "x" * 200}, content=[], is_error=False)
    await mw.on_call_tool(_ctx(2), AsyncMock(return_value=big_res))
    assert err_checks == 1
    assert clones == 0

    # Uncontended cached valid response: 1 is_error_response check (not 2!), 0 deep-clones
    # (zstd byte encoding serializes directly without copy.deepcopy).
    err_checks = 0
    ok_res = ToolResult(structured_content={"v": "ok"}, content=[], is_error=False)
    await mw.on_call_tool(_ctx(3), AsyncMock(return_value=ok_res))
    assert err_checks == 1
    assert clones == 0


@pytest.mark.asyncio
async def test_singleflight_isolates_pinned_mode_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextvars import ContextVar

    req_mode: ContextVar[str] = ContextVar("req_mode", default="default")
    monkeypatch.setattr("genefoundry_router.cache.request_mode", lambda _default: req_mode.get())

    mw = ToolResponseCacheMiddleware(ToolResponseCache(), pinned_default="default")
    calls: list[str] = []
    release = asyncio.Event()

    async def upstream(_ctx: object) -> ToolResult:
        mode = req_mode.get()
        calls.append(mode)
        await release.wait()
        return ToolResult(structured_content={"mode": mode}, content=[])

    async def invoke(mode: str) -> ToolResult:
        tok = req_mode.set(mode)
        try:
            c = MagicMock()
            c.message = MagicMock()
            c.message.name = "vep_tool"
            c.message.arguments = {"a": 1}
            return await mw.on_call_tool(c, upstream)
        finally:
            req_mode.reset(tok)

    t1 = asyncio.create_task(invoke("default"))
    t2 = asyncio.create_task(invoke("minimal"))
    await asyncio.sleep(0)
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.structured_content == {"mode": "default"}
    assert r2.structured_content == {"mode": "minimal"}
    assert sorted(calls) == ["default", "minimal"]


def test_clone_exception_preserves_slots_notes_exception_group_and_pydantic() -> None:
    import pydantic

    from genefoundry_router.cache import _clone_exception

    class _SlottedError(Exception):
        __slots__ = ("code",)

        def __init__(self, msg: str, code: int) -> None:
            super().__init__(msg)
            self.code = code

    slotted = _SlottedError("rate limited", 429)
    slotted_clone = _clone_exception(slotted)
    assert slotted_clone is not slotted
    assert isinstance(slotted_clone, _SlottedError)
    assert slotted_clone.code == 429
    assert str(slotted_clone) == "rate limited"

    # __notes__ list must not be shared across concurrent waiters
    noted = RuntimeError("boom")
    noted.add_note("leader note")
    noted_clone = _clone_exception(noted)
    noted_clone.add_note("waiter note")
    assert noted.__notes__ == ["leader note"]
    assert noted_clone.__notes__ == ["leader note", "waiter note"]

    # ExceptionGroup clones cleanly and supports except*
    eg = ExceptionGroup("multi", [ValueError("v1"), KeyError("k1")])
    eg_clone = _clone_exception(eg)
    assert eg_clone is not eg
    caught = []
    try:
        raise eg_clone
    except* ValueError as vg:
        caught.extend(vg.exceptions)
    except* KeyError as kg:
        caught.extend(kg.exceptions)
    assert len(caught) == 2

    # C-extension pydantic.ValidationError clones cleanly with intact .errors()
    class _Model(pydantic.BaseModel):
        x: int

    with pytest.raises(pydantic.ValidationError) as exc_info:
        _Model(x="bad")  # type: ignore[arg-type]
    ve_clone = _clone_exception(exc_info.value)
    assert ve_clone is not exc_info.value
    assert isinstance(ve_clone, pydantic.ValidationError)
    assert len(ve_clone.errors()) == 1


@pytest.mark.asyncio
async def test_singleflight_evicted_before_waiter_wakes_refetches_cleanly() -> None:
    cache = ToolResponseCache(max_size=1)
    mw = ToolResponseCacheMiddleware(cache)
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()
    evicted = False
    orig_set = cache._set_by_key

    def evicting_set(
        key: str, tool_name: str, result: object, ttl: int, *, check_error: bool = True
    ) -> bool:
        nonlocal evicted
        stored = orig_set(key, tool_name, result, ttl, check_error=check_error)
        if not evicted and stored:
            evicted = True
            # Evict key(1) immediately after leader stores it, before waking waiter reads cache.
            cache.set(
                "vep_tool", {"i": 2}, ToolResult(structured_content={"other": True}, content=[])
            )
        return stored

    cache._set_by_key = evicting_set  # type: ignore[method-assign]

    async def upstream(_ctx: object) -> ToolResult:
        nonlocal calls
        calls += 1
        started.set()
        if calls == 1:
            await release.wait()
        return ToolResult(structured_content={"n": calls}, content=[])

    def _ctx(i: int) -> MagicMock:
        c = MagicMock()
        c.message = MagicMock()
        c.message.name = "vep_tool"
        c.message.arguments = {"i": i}
        return c

    leader = asyncio.create_task(mw.on_call_tool(_ctx(1), upstream))
    await started.wait()
    waiter = asyncio.create_task(mw.on_call_tool(_ctx(1), upstream))
    await asyncio.sleep(0)

    release.set()
    res_leader, res_waiter = await asyncio.gather(leader, waiter)

    assert res_leader.structured_content == {"n": 1}
    assert res_waiter.structured_content == {"n": 2}
    assert calls == 2


def test_shallow_hit_preserves_cached_entry_byte_identical_across_full_stack_and_pinned_modes() -> (
    None
):
    """Full-stack cached hits (incl. differing X-GF-Pinned-Mode) leave stored entries byte-identical."""
    import json

    from fastapi.testclient import TestClient
    from fastmcp import FastMCP

    from genefoundry_router.config import RouterSettings
    from genefoundry_router.server import build_app

    backend_calls = 0
    vep = FastMCP("vep-link")

    @vep.tool
    def recode_variant(variant: str) -> dict[str, object]:
        nonlocal backend_calls
        backend_calls += 1
        return {
            "success": True,
            "result": {"variant": variant, "consequences": [{"gene": "BRCA1", "impact": "HIGH"}]},
            "_meta": {
                "source": "vep",
                "data_version": "113",
                "retrieved_at": "2026-11-20T08:00:00Z",
                "next_commands": [
                    {
                        "tool": "annotate_variant",
                        "arguments": {"variant": variant},
                    }
                ],
            },
        }

    @vep.tool
    def annotate_variant(variant: str) -> dict[str, object]:
        return {"success": True, "result": {"variant": variant}}

    settings = RouterSettings(
        _env_file=None,
        GF_PINNED_MINIMAL=["vep_recode_variant"],
        GF_REWRITE_HINTS=True,
    )
    registry = [
        BackendDef(
            name="vep",
            url_env="X",
            namespace="vep",
            entrypoints=["recode_variant", "annotate_variant"],
        )
    ]
    app = build_app(settings, registry, proxy_targets={"vep": vep})
    cache: ToolResponseCache = app.state.tool_cache

    def _call(client: TestClient, pinned_mode: str) -> dict[str, object]:
        resp = client.post(
            "/mcp",
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "x-gf-pinned-mode": pinned_mode,
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "vep_recode_variant",
                    "arguments": {"variant": "17-43094464-G-A"},
                },
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["result"]

    def _snapshot_entries() -> dict[str, str]:
        return {
            k: json.dumps(v.result.model_dump(mode="json"), sort_keys=True)
            for k, v in cache._entries.items()
        }

    with TestClient(app, follow_redirects=False) as client:
        # Mode "default": vep_annotate_variant IS pinned -> direct hint form; 1 miss + 2 cached hits
        r_def_miss = _call(client, "default")
        assert backend_calls == 1
        assert r_def_miss["structuredContent"]["_meta"].get("cached") is None
        assert (
            r_def_miss["structuredContent"]["_meta"]["next_commands"][0]["tool"]
            == "vep_annotate_variant"
        )
        snap_after_default = _snapshot_entries()
        assert len(snap_after_default) == 1

        r_def_hit1 = _call(client, "default")
        r_def_hit2 = _call(client, "default")
        assert backend_calls == 1
        assert r_def_hit1["structuredContent"]["_meta"]["cached"] is True
        assert r_def_hit2["structuredContent"]["_meta"]["cached"] is True
        assert _snapshot_entries() == snap_after_default

        # Mode "minimal": vep_annotate_variant is NOT pinned -> call_tool hint form; separate key
        r_min_miss = _call(client, "minimal")
        assert backend_calls == 2
        assert r_min_miss["structuredContent"]["_meta"].get("cached") is None
        assert r_min_miss["structuredContent"]["_meta"]["next_commands"][0]["tool"] == "call_tool"
        snap_after_minimal = _snapshot_entries()
        assert len(snap_after_minimal) == 2

        r_min_hit1 = _call(client, "minimal")
        r_min_hit2 = _call(client, "minimal")
        assert backend_calls == 2
        assert r_min_hit1["structuredContent"]["_meta"]["cached"] is True
        assert r_min_hit2["structuredContent"]["_meta"]["cached"] is True
        assert _snapshot_entries() == snap_after_minimal

    # Top-level mutation on a returned hit must not alias the stored CacheEntry
    hit = cache.get("vep_recode_variant", {"variant": "17-43094464-G-A"})
    assert hit is not None
    hit.structured_content["injected"] = True
    hit.structured_content["_meta"]["mutated"] = True
    hit.meta["extra"] = 1
    hit.content.append(TextContent(type="text", text="extra"))
    assert _snapshot_entries() == snap_after_minimal


def test_stamp_cached_hit_edge_cases() -> None:
    """Shallow hit stamper preserves existing meta, supports BaseModel without meta, and plain dicts."""
    import pydantic

    from genefoundry_router.cache import _stamp_cached_hit

    # ToolResult with pre-existing meta dict -> preserved and not aliased
    tr = ToolResult(
        content=[TextContent(type="text", text="ok")],
        structured_content={"ok": True, "_meta": {"source": "vep"}},
        meta={"trace": "abc"},
    )
    stamped = _stamp_cached_hit(tr)
    assert stamped.meta == {"trace": "abc", "cached": True}
    assert tr.meta == {"trace": "abc"}
    assert stamped.structured_content["_meta"] == {"source": "vep", "cached": True}
    assert tr.structured_content["_meta"] == {"source": "vep"}

    # Arbitrary Pydantic BaseModel without a `meta` field must not raise ValueError
    class _PlainModel(pydantic.BaseModel):
        value: int

    m = _PlainModel(value=42)
    m_copy = _stamp_cached_hit(m)
    assert isinstance(m_copy, _PlainModel) and m_copy is not m and m_copy.value == 42

    # Plain dict with and without _meta
    d_with = {"ok": 1, "_meta": {"source": "vep"}}
    d_with_hit = _stamp_cached_hit(d_with)
    assert d_with_hit["_meta"] == {"source": "vep", "cached": True}
    assert d_with["_meta"] == {"source": "vep"}

    d_no = {"ok": 1}
    d_no_hit = _stamp_cached_hit(d_no)
    assert d_no_hit == {"ok": 1} and d_no_hit is not d_no


@pytest.mark.asyncio
async def test_singleflight_leader_cancel_retry_cap_and_never_raises_cancelled_to_waiter() -> None:
    """Bounded leader-cancel retries terminate cleanly and never raise leader's CancelledError."""
    from genefoundry_router.cache import _MAX_SINGLEFLIGHT_RETRIES, _Inflight

    cache = ToolResponseCache()
    mw = ToolResponseCacheMiddleware(cache)

    def _ctx() -> MagicMock:
        c = MagicMock()
        c.message = MagicMock()
        c.message.name = "vep_tool"
        c.message.arguments = {"k": "cap"}
        return c

    # Part 1: real leader CancelledError is never re-raised into a coalesced waiter
    started = asyncio.Event()
    calls = 0

    async def upstream(_ctx: object) -> ToolResult:
        nonlocal calls
        calls += 1
        started.set()
        if calls == 1:
            await asyncio.sleep(10)
        return ToolResult(structured_content={"attempt": calls}, content=[])

    leader = asyncio.create_task(mw.on_call_tool(_ctx(), upstream))
    await started.wait()
    waiter1 = asyncio.create_task(mw.on_call_tool(_ctx(), upstream))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    res1 = await waiter1
    assert res1.structured_content == {"attempt": 2}

    # Part 2: repeated cancelled leaders hit _MAX_SINGLEFLIGHT_RETRIES and fall back to direct call
    cache.clear()
    key = make_cache_key("vep_tool", {"k": "cap"})
    flights: list[_Inflight] = [_Inflight(event=asyncio.Event())]
    mw._inflight[key] = flights[0]
    direct_calls = 0

    async def waiter_call(_ctx: object) -> ToolResult:
        nonlocal direct_calls
        direct_calls += 1
        return ToolResult(structured_content={"who": "waiter", "n": direct_calls}, content=[])

    waiter2 = asyncio.create_task(mw.on_call_tool(_ctx(), waiter_call))
    await asyncio.sleep(0)

    for _ in range(_MAX_SINGLEFLIGHT_RETRIES):
        prev = flights[-1]
        assert prev.waiters == 1
        # Atomically replace with a fresh inflight slot before waking prev (cancelled leader + immediate takeover)
        nxt = _Inflight(event=asyncio.Event())
        flights.append(nxt)
        mw._inflight[key] = nxt
        prev.event.set()
        await asyncio.sleep(0)

    # After _MAX_SINGLEFLIGHT_RETRIES wakes, waiter2 must NOT park on flights[-1] — it executes directly!
    res2 = await asyncio.wait_for(waiter2, timeout=2.0)
    assert res2.structured_content == {"who": "waiter", "n": 1}
    assert direct_calls == 1
    assert flights[-1].waiters == 0
    mw._inflight.pop(key, None)
