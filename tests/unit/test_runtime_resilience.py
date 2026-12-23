"""Regressions for list-refresh convoys, cache faults, drift noise and build-safe hints."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.tools.base import ToolResult
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent
from mcp.types import Tool as McpTool

from genefoundry_router.build_drift import _MAX_SESSION_TRANSCRIPTS, BuildDriftTracker
from genefoundry_router.cache import ToolResponseCache, ToolResponseCacheMiddleware
from genefoundry_router.cache_codec import SqliteWalStore
from genefoundry_router.composition import CachedProxyProvider, force_tool_refresh
from genefoundry_router.dossiers import make_dossier_tools
from genefoundry_router.next_tools import derive_next_tools
from genefoundry_router.search_rerank import MAX_QUERY_CHARS
from genefoundry_router.tool_search import CompactBM25SearchTransform


def _provider(list_tools: Any) -> CachedProxyProvider:
    client = MagicMock()
    client.list_tools = AsyncMock(side_effect=list_tools)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return CachedProxyProvider(client_factory=lambda: client, cache_ttl=300.0)


_TOOL = McpTool(name="t", input_schema={"type": "object", "properties": {}})


async def test_queued_listings_share_one_failed_refresh() -> None:
    calls = 0

    async def hung() -> list[McpTool]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        raise RuntimeError("upstream timeout")

    provider = _provider(hung)
    results = await asyncio.gather(
        *(provider._list_tools() for _ in range(5)), return_exceptions=True
    )
    assert [type(r) for r in results] == [MCPError] * 5, results
    assert calls == 1
    # A later request tries again: the shared failure is not a cooldown.
    with pytest.raises(MCPError):
        await provider._list_tools()
    assert calls == 2


async def test_cached_listing_serves_while_a_forced_refresh_is_in_flight() -> None:
    gate = asyncio.Event()
    calls = 0

    async def listing() -> list[McpTool]:
        nonlocal calls
        calls += 1
        if calls > 1:
            await gate.wait()
        return [_TOOL]

    provider = _provider(listing)
    await provider._list_tools()

    async def forced() -> Any:
        force_tool_refresh.set(True)
        return await provider._list_tools()

    poll = asyncio.create_task(forced())
    await asyncio.sleep(0.01)
    tools = await asyncio.wait_for(provider._list_tools(), 0.5)
    assert [t.name for t in tools] == ["t"]
    gate.set()
    await poll
    assert calls == 2


async def test_search_scores_a_bounded_query() -> None:
    transform = CompactBM25SearchTransform(max_results=5)
    seen: list[int] = []

    async def spy(tools: Any, query: str, depth: int | None = None) -> list[Any]:
        seen.append(len(query))
        return []

    transform._search = spy  # type: ignore[method-assign]
    await transform._ranked([], "gene " * 100_000)
    assert seen == [MAX_QUERY_CHARS]


def _put(store: SqliteWalStore, key: str, expires_in: float = 60, size: int = 10) -> None:
    now = time.time()
    store.put(key, f"vep_{key}", "vep", b"x" * size, size, now, now + expires_in)


async def test_wal_fault_never_fails_the_tool_call(tmp_path: Path) -> None:
    cache = ToolResponseCache(default_ttls={"vep": 60}, sqlite_path=tmp_path / "c.sqlite")
    assert cache._wal is not None
    cache._wal._conn.execute("DROP TABLE tool_cache")  # every statement now errors
    mw = ToolResponseCacheMiddleware(cache)
    ctx = SimpleNamespace(message=SimpleNamespace(name="vep_annotate_variant", arguments={}))
    result = await mw.on_call_tool(ctx, AsyncMock(return_value={"success": True}))  # type: ignore[arg-type]
    assert result == {"success": True}
    cache.close()


def test_wal_purges_expired_rows_and_caps_bytes_while_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("genefoundry_router.cache_codec._WAL_PURGE_EVERY", 4)
    store = SqliteWalStore(tmp_path / "c.sqlite", max_bytes=200_000)
    for i in range(3):
        _put(store, f"old{i}", expires_in=-1)
    _put(store, "new")
    count = "SELECT COUNT(*) FROM tool_cache"
    assert store._conn.execute(count).fetchone()[0] == 1
    for i in range(40):
        _put(store, f"big{i}", expires_in=60 + i, size=20_000)
    assert store._used_bytes() <= 200_000
    assert store.get("big39") is not None  # the newest rows survive
    store.close()


def test_wal_delete_matches_any_criterion_like_memory(tmp_path: Path) -> None:
    store = SqliteWalStore(tmp_path / "c.sqlite")
    _put(store, "a")
    _put(store, "b")
    assert store.delete_matching(key="a", tool_name="vep_b") == 2
    assert store.delete_matching() == 0
    store.close()


_NOT_FOUND = {"success": False, "error_code": "not_found", "message": "withdrawn"}


@pytest.mark.parametrize(
    "answer",
    [
        ToolResult(content=[], structured_content=_NOT_FOUND, is_error=True),
        ToolResult(
            content=[TextContent(type="text", text='{"error_code":"not_found"}')], is_error=True
        ),
        ToolError('{"error_code":"not_found"}'),
    ],
)
async def test_definitive_answer_is_not_masked_by_a_stale_hit(answer: Any) -> None:
    cache = ToolResponseCache(default_ttls={"clinvar": 60}, stale_ttl=3600)
    mw = ToolResponseCacheMiddleware(cache)
    ctx: Any = SimpleNamespace(message=SimpleNamespace(name="clinvar_get_variant", arguments={}))
    await mw.on_call_tool(ctx, AsyncMock(return_value={"success": True}))
    for entry in cache._entries.values():
        entry.expires_at = time.monotonic() - 1
    if isinstance(answer, Exception):
        with pytest.raises(ToolError):
            await mw.on_call_tool(ctx, AsyncMock(side_effect=answer))
    else:
        assert await mw.on_call_tool(ctx, AsyncMock(return_value=answer)) is answer
    degraded = ToolResult(
        content=[], structured_content={"error_code": "upstream_unavailable"}, is_error=True
    )
    served = await mw.on_call_tool(ctx, AsyncMock(return_value=degraded))
    assert served["success"] is True


def test_one_answer_with_both_builds_is_not_drift() -> None:
    tracker = BuildDriftTracker()
    both = {"GRCh37", "GRCh38"}
    versions = {"NM_1": {"NM_1.2", "NM_1.3"}}
    assert tracker.observe("s", "clinvar_get_variant", both, versions) == []
    assert tracker.observe("s", "vep", {"GRCh38"}, {"NM_1": {"NM_1.3"}}) == []
    assert tracker.observe("s", "clinvar_get_variant", both, {}) == []
    # A real switch is still reported, once, and not repeated for the calls after it.
    assert len(tracker.observe("s", "vep", {"GRCh37"}, {})) == 1
    assert tracker.observe("s", "vep", {"GRCh37"}, {}) == []


def test_session_transcripts_are_bounded() -> None:
    tracker = BuildDriftTracker()
    many = {f"NM_{i}": {f"NM_{i}.1"} for i in range(_MAX_SESSION_TRANSCRIPTS * 2)}
    tracker.observe("s", "t", set(), many)
    assert len(tracker._sessions["s"].transcripts) == _MAX_SESSION_TRANSCRIPTS


@pytest.mark.parametrize(
    ("arguments", "payload_extra", "pvs1_build", "splice_extra"),
    [
        ({"assembly": "GRCh37"}, {}, "hg19", {"genome_build": "GRCh37"}),
        ({"dataset": "gnomad_r2_1"}, {}, "hg19", {"genome_build": "GRCh37"}),
        ({}, {"assembly": "GRCh37"}, "hg19", {"genome_build": "GRCh37"}),
        ({"assembly": "GRCh38"}, {}, "hg38", {}),
        ({}, {}, "hg38", {}),
    ],
)
def test_next_tools_keep_the_calls_genome_build(
    arguments: dict[str, Any], payload_extra: dict[str, Any], pvs1_build: str, splice_extra: Any
) -> None:
    result = {
        "variant_id": "17-41246481-G-A",
        "most_severe_consequence": "splice_donor_variant",
        **payload_extra,
    }
    hints = derive_next_tools(
        "vep_annotate_variant",
        {"result": result, "_meta": {}},
        available_namespaces={"autopvs1", "spliceai"},
        pinned={"autopvs1_get_variant_pvs1_data", "spliceai_predict_splicing"},
        arguments=arguments,
    )
    by_tool = {h["tool"]: h["call"]["arguments"] for h in hints}
    assert by_tool["autopvs1_get_variant_pvs1_data"]["genome_build"] == pvs1_build
    assert by_tool["spliceai_predict_splicing"] == {
        "variant_id": "17-41246481-G-A",
        **splice_extra,
    }


async def test_dossier_canonicalizes_a_chr_prefixed_variant() -> None:
    called: dict[str, Any] = {}

    async def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
        called[name] = args
        return {"success": True}

    ctx: Any = SimpleNamespace(fastmcp=SimpleNamespace(call_tool=call_tool))
    tool = make_dossier_tools(AsyncMock(return_value=object()), set(), set())["gf_variant_dossier"]
    out = await tool.fn(variant="chr17-43094464-g-a", ctx=ctx)  # type: ignore[attr-defined]
    assert out["canonical_variant_id"] == "17-43094464-G-A"
    assert called["gnomad_get_variant_frequencies"]["variant_id"] == "17-43094464-G-A"
