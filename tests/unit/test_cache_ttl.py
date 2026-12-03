"""Unit tests for CachedProxyProvider, force_tool_refresh, and backend cache TTL."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import FastMCP
from mcp.types import Tool as McpTool

from genefoundry_router.composition import (
    DEFAULT_CACHE_TTL,
    CachedProxyProvider,
    force_tool_refresh,
    register_backend,
)
from genefoundry_router.registry import BackendDef


def _make_dummy_tool(name: str = "test_tool") -> McpTool:
    return McpTool(
        name=name,
        description="A test tool",
        input_schema={"type": "object", "properties": {}},
    )


@pytest.mark.asyncio
async def test_cached_proxy_provider_caches_list_tools() -> None:
    fetch_count = 0
    dummy = _make_dummy_tool("tool_a")

    async def fake_list() -> list[McpTool]:
        nonlocal fetch_count
        fetch_count += 1
        return [dummy]

    mock_client = MagicMock()
    mock_client.list_tools = AsyncMock(side_effect=fake_list)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    client_factory = MagicMock(return_value=mock_client)
    provider = CachedProxyProvider(client_factory=client_factory, cache_ttl=300.0)

    # First call: fetches from upstream
    tools1 = await provider._list_tools()
    assert len(tools1) == 1
    assert tools1[0].name == "tool_a"
    assert fetch_count == 1

    # Second call (warm): returns cached tools without calling upstream again
    tools2 = await provider._list_tools()
    assert len(tools2) == 1
    assert tools2[0].name == "tool_a"
    assert fetch_count == 1


@pytest.mark.asyncio
async def test_cached_proxy_provider_returns_deep_copies() -> None:
    dummy = _make_dummy_tool("tool_orig")

    mock_client = MagicMock()
    mock_client.list_tools = AsyncMock(return_value=[dummy])
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    provider = CachedProxyProvider(client_factory=lambda: mock_client, cache_ttl=300.0)

    tools1 = await provider._list_tools()
    tools1[0].description = "mutated description"

    tools2 = await provider._list_tools()
    assert tools2[0].description == "A test tool"


@pytest.mark.asyncio
async def test_cached_proxy_provider_force_tool_refresh() -> None:
    fetch_count = 0

    async def fake_list() -> list[McpTool]:
        nonlocal fetch_count
        fetch_count += 1
        return [_make_dummy_tool(f"tool_v{fetch_count}")]

    mock_client = MagicMock()
    mock_client.list_tools = AsyncMock(side_effect=fake_list)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    provider = CachedProxyProvider(client_factory=lambda: mock_client, cache_ttl=300.0)

    # First fetch: warm cache
    tools1 = await provider._list_tools()
    assert tools1[0].name == "tool_v1"
    assert fetch_count == 1

    # Normal fetch: uses cache
    tools2 = await provider._list_tools()
    assert tools2[0].name == "tool_v1"
    assert fetch_count == 1

    # Forced refresh: bypasses fresh cache and fetches new upstream state
    token = force_tool_refresh.set(True)
    try:
        tools3 = await provider._list_tools()
    finally:
        force_tool_refresh.reset(token)

    assert tools3[0].name == "tool_v2"
    assert fetch_count == 2


@pytest.mark.asyncio
async def test_cached_proxy_provider_ttl_zero_disables_cache() -> None:
    fetch_count = 0

    async def fake_list() -> list[McpTool]:
        nonlocal fetch_count
        fetch_count += 1
        return [_make_dummy_tool(f"tool_{fetch_count}")]

    mock_client = MagicMock()
    mock_client.list_tools = AsyncMock(side_effect=fake_list)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    provider = CachedProxyProvider(client_factory=lambda: mock_client, cache_ttl=0.0)

    await provider._list_tools()
    assert fetch_count == 1

    await provider._list_tools()
    assert fetch_count == 2


@pytest.mark.asyncio
async def test_cached_proxy_provider_concurrent_fetches_once() -> None:
    fetch_count = 0

    async def fake_list() -> list[McpTool]:
        nonlocal fetch_count
        fetch_count += 1
        await asyncio.sleep(0.01)
        return [_make_dummy_tool("tool_concurrent")]

    mock_client = MagicMock()
    mock_client.list_tools = AsyncMock(side_effect=fake_list)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    provider = CachedProxyProvider(client_factory=lambda: mock_client, cache_ttl=300.0)

    # Launch 5 concurrent listing requests
    results = await asyncio.gather(*(provider._list_tools() for _ in range(5)))
    assert len(results) == 5
    for r in results:
        assert r[0].name == "tool_concurrent"
    assert fetch_count == 1


def test_register_backend_registers_cached_proxy_provider() -> None:
    server = FastMCP("test-server")
    b1 = BackendDef(
        name="gnomad",
        namespace="gnomad",
        url_env="X",
        url="https://backend.example.org/mcp",
        cache_ttl=600,
    )
    b2 = BackendDef(
        name="hgnc",
        namespace="hgnc",
        url_env="Y",
        url="https://hgnc.example.org/mcp",
    )

    register_backend(server, b1)
    register_backend(server, b2)

    providers = [getattr(p, "_inner", p) for p in server.providers]
    matching = [p for p in providers if isinstance(p, CachedProxyProvider)]
    assert [p._cache_ttl for p in matching] == [600.0, float(DEFAULT_CACHE_TTL)]


@pytest.mark.asyncio
async def test_router_fastmcp_memoizes_get_tool_per_request_and_resets() -> None:
    from fastmcp import Client
    from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

    from genefoundry_router.composition import RequestToolCacheMiddleware, RouterFastMCP

    server = RouterFastMCP("test-memo")
    lookups = 0
    orig_get_tool = FastMCP.get_tool

    async def counting_get_tool(self: FastMCP, name: str, version: object = None) -> object:
        nonlocal lookups
        lookups += 1
        return await orig_get_tool(self, name, version)

    class _DoubleLookupMiddleware(Middleware):
        async def on_call_tool(
            self, context: MiddlewareContext[object], call_next: CallNext[object, object]
        ) -> object:
            fctx = context.fastmcp_context
            assert fctx is not None
            await fctx.fastmcp.get_tool("echo")
            await fctx.fastmcp.get_tool("echo")
            await fctx.fastmcp.get_tool("missing_tool")
            await fctx.fastmcp.get_tool("missing_tool")
            return await call_next(context)

    server.add_middleware(RequestToolCacheMiddleware())
    server.add_middleware(_DoubleLookupMiddleware())

    @server.tool
    def echo(x: str) -> str:
        return x

    orig_super = FastMCP.get_tool
    orig_provider = super(FastMCP, server).get_tool.__func__  # type: ignore[attr-defined]
    provider_misses = 0

    async def counting_provider_get_tool(
        self: FastMCP, name: str, version: object = None
    ) -> object:
        nonlocal provider_misses
        if self is server and name == "missing_tool":
            provider_misses += 1
        return await orig_provider(self, name, version)

    from fastmcp.server.providers.base import Provider

    FastMCP.get_tool = counting_get_tool  # type: ignore[method-assign]
    Provider.get_tool = counting_provider_get_tool  # type: ignore[method-assign]
    try:
        async with Client(server) as client:
            await client.call_tool("echo", {"x": "a"})
            first_lookups = lookups
            # Within one request: 1 FastMCP.get_tool for "echo" (deduped across middleware + dispatch),
            # 0 FastMCP.get_tool for "missing_tool" (short-circuited before list_tools fallback),
            # and 1 Provider.get_tool for "missing_tool" (cached miss across 2 lookups).
            assert first_lookups == 1
            assert provider_misses == 1
            # Next request starts a fresh per-request cache (no stale cross-request bleed)
            await client.call_tool("echo", {"x": "b"})
            assert lookups == 2
            assert provider_misses == 2
    finally:
        FastMCP.get_tool = orig_super  # type: ignore[method-assign]
        Provider.get_tool = orig_provider  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_router_fastmcp_unknown_tool_skips_list_tools_and_preserves_guards() -> None:
    """Unknown tools skip FastMCP's list_tools() fallback; disabled/unauth/injected still work."""
    from fastmcp import Client
    from fastmcp.server.middleware.tool_injection import ToolInjectionMiddleware
    from fastmcp.server.providers.base import Provider
    from fastmcp.tools import Tool

    from genefoundry_router.composition import RequestToolCacheMiddleware, RouterFastMCP
    from genefoundry_router.runtime_drift import RuntimeDriftGuard
    from genefoundry_router.tool_search import CompactBM25SearchTransform

    list_calls = 0

    class _CountingProvider(Provider):
        async def _list_tools(self) -> list[Tool]:
            nonlocal list_calls
            list_calls += 1
            return [Tool.from_function(lambda: "ok", name="remote_ok")]

        async def _get_tool(self, name: str, version: object = None) -> Tool | None:
            if name == "remote_ok":
                return Tool.from_function(lambda: "ok", name="remote_ok")
            return None

    server = RouterFastMCP("test-a2-guards")
    server.add_middleware(RequestToolCacheMiddleware())

    def _injected_ping() -> str:
        return "injected"

    injected_tool = Tool.from_function(_injected_ping, name="injected_ping")
    unauth_injected = Tool.from_function(
        lambda: "secret", name="injected_secret", auth=lambda _ctx: False
    )
    server.add_middleware(ToolInjectionMiddleware([injected_tool, unauth_injected]))
    server.add_provider(_CountingProvider(), namespace="gnomad")
    guard = RuntimeDriftGuard(pinned={}, mode="quarantine")
    guard.quarantined.add("gnomad_remote_ok")
    server.add_transform(guard)

    @server.tool
    def disabled_tool() -> str:
        return "disabled"

    @server.tool(auth=lambda _ctx: False)
    def unauth_tool() -> str:
        return "secret"

    server.disable(names={"disabled_tool"})
    server.add_transform(CompactBM25SearchTransform(max_results=5))

    # (a) Unknown and quarantined tools resolve to None with ZERO list_tools() fan-out
    assert await server.get_tool("unknown_tool") is None
    assert await server.get_tool("gnomad_nonexistent") is None
    assert await server.get_tool("gnomad_remote_ok") is None
    assert list_calls == 0

    # (b) Disabled and unauthorized (provider + injected) tools still resolve to None
    assert await server.get_tool("disabled_tool") is None
    assert await server.get_tool("unauth_tool") is None
    assert await server.get_tool("injected_secret") is None

    # (c) Search meta-tools (search_tools/call_tool) and ToolInjectionMiddleware tools still resolve
    search_t = await server.get_tool("search_tools")
    call_t = await server.get_tool("call_tool")
    injected_t = await server.get_tool("injected_ping")
    assert search_t is not None and search_t.name == "search_tools"
    assert call_t is not None and call_t.name == "call_tool"
    assert injected_t is not None and injected_t.name == "injected_ping"

    # Also verify inside a full Client request (with _request_tool_cache active)
    async with Client(server) as client:
        res = await client.call_tool("injected_ping", {})
        assert res.data == "injected"
        # After client tool-schema hydration, calling an unknown tool via call_tool
        # must trigger ZERO provider list_tools() fan-outs.
        list_calls = 0
        with pytest.raises(Exception, match="Unknown tool"):
            await client.call_tool("call_tool", {"name": "gnomad_nonexistent", "arguments": {}})
        assert list_calls == 0


@pytest.mark.asyncio
async def test_router_fastmcp_dedups_get_tool_across_outer_and_nested_call_tool() -> None:
    """End-to-end: FastMCP.get_tool runs ONCE per tool name across outer call_tool + nested dispatch."""
    from collections import Counter

    from fastmcp import Client

    from genefoundry_router.composition import RequestToolCacheMiddleware, RouterFastMCP
    from genefoundry_router.schema_strict import StrictNullMiddleware
    from genefoundry_router.tool_search import CompactBM25SearchTransform

    server = RouterFastMCP("test-nested-memo")
    server.add_middleware(RequestToolCacheMiddleware())
    server.add_middleware(StrictNullMiddleware())

    @server.tool
    def vep_annotate(variant: str, limit: int = 5) -> str:
        return f"{variant}:{limit}"

    server.add_transform(CompactBM25SearchTransform(max_results=5))

    counts: Counter[str] = Counter()
    orig_get_tool = FastMCP.get_tool

    async def counting_get_tool(self: FastMCP, name: str, version: object = None) -> object:
        counts[name] += 1
        return await orig_get_tool(self, name, version)

    FastMCP.get_tool = counting_get_tool  # type: ignore[method-assign]
    try:
        async with Client(server) as client:
            res = await client.call_tool(
                "call_tool",
                {"name": "vep_annotate", "arguments": {"variant": "1-100-A-T", "limit": None}},
            )
            assert res.data == "1-100-A-T:5"
            assert counts == Counter({"call_tool": 1, "vep_annotate": 1})
    finally:
        FastMCP.get_tool = orig_get_tool  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_router_fastmcp_hashed_tool_bypasses_request_memo() -> None:
    """Hashed tool name (__<hash>_x) bypasses per-request memo so identity resolution works."""
    from fastmcp import Client
    from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
    from fastmcp.server.providers.addressing import TOOL_HASH_META_KEY, hash_tool
    from fastmcp.server.providers.local_provider import LocalProvider

    from genefoundry_router.composition import (
        RequestToolCacheMiddleware,
        RouterFastMCP,
        _request_tool_cache,
    )

    server = RouterFastMCP("test-hash-bypass")
    tool_hash = hash_tool("app", "x")
    memo_restored = False

    class _PrimeMemoMiddleware(Middleware):
        async def on_call_tool(
            self, context: MiddlewareContext[object], call_next: CallNext[object, object]
        ) -> object:
            nonlocal memo_restored
            fctx = context.fastmcp_context
            assert fctx is not None
            # Prime per-request memo with the shadowing plain tool 'x'
            shadow = await fctx.fastmcp.get_tool("x")
            assert shadow is not None
            res = await call_next(context)
            memo_restored = _request_tool_cache.get() is not None
            return res

    server.add_middleware(RequestToolCacheMiddleware())
    server.add_middleware(_PrimeMemoMiddleware())

    @server.tool
    def x(val: str) -> str:
        return f"shadow:{val}"

    app_provider = LocalProvider()

    @app_provider.tool(
        meta={"ui": {"visibility": ["app"]}, "fastmcp": {TOOL_HASH_META_KEY: tool_hash}}
    )
    def x(val: str) -> str:  # noqa: F811
        return f"hashed:{val}"

    server.add_provider(app_provider)

    async with Client(server) as client:
        plain = await client.call_tool("x", {"val": "a"})
        hashed = await client.call_tool(f"__{tool_hash}_x", {"val": "b"})
        assert plain.data == "shadow:a"
        assert hashed.data == "hashed:b"
        assert memo_restored is True
