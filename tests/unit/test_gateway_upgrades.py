"""Tests for Phase 2 gateway upgrades: zstd/WAL/SWR cache, guards, batching, diversity, pooling."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import TextContent

from genefoundry_router.build_drift import BuildDriftTracker, check_batch_drift
from genefoundry_router.cache import ToolResponseCache, ToolResponseCacheMiddleware
from genefoundry_router.composition import _UpstreamClientPool
from genefoundry_router.config import RouterSettings
from genefoundry_router.evidence_state import classify_evidence_state, stamp_evidence_state
from genefoundry_router.id_coercion import coerce_arguments
from genefoundry_router.registry import BackendDef
from genefoundry_router.search_expansion import apply_namespace_diversity
from genefoundry_router.server import build_server


def test_zstd_cache_fixes_nested_mutation_poisoning_and_compresses() -> None:
    cache = ToolResponseCache()
    payload = {
        "success": True,
        "results": [{"id": f"MONDO:{i:07d}", "name": f"Disease syndrome {i}"} for i in range(40)],
        "_meta": {"source": "mondo-link", "nested": {"tag": "orig"}},
    }
    text = json.dumps(payload, separators=(",", ":"))
    res = ToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=payload,
        is_error=False,
    )
    cache.set("vep_annotate_variant", {"v": "1-100-A-T"}, res)
    assert cache.stats["stored_bytes"] < cache.stats["bytes"]

    hit1 = cache.get("vep_annotate_variant", {"v": "1-100-A-T"})
    assert hit1 is not None
    assert hit1.structured_content["_meta"]["cached"] is True
    # Mutate deeply nested dict & list on hit1; hit2 must remain completely isolated.
    hit1.structured_content["_meta"]["nested"]["tag"] = "POISONED"
    hit1.structured_content["results"].clear()

    hit2 = cache.get("vep_annotate_variant", {"v": "1-100-A-T"})
    assert hit2 is not None
    assert hit2.structured_content["_meta"]["nested"]["tag"] == "orig"
    assert len(hit2.structured_content["results"]) == 40


def test_cache_data_version_invalidation_and_wal_persistence(tmp_path: Path) -> None:
    wal_db = tmp_path / "router_cache.sqlite"
    c1 = ToolResponseCache(sqlite_path=wal_db)
    c1.set_backend_version("clinvar", "bundle-2026-11-30")
    res = ToolResult(structured_content={"ok": True, "_meta": {"source": "clinvar"}}, content=[])
    c1.set("clinvar_get_variant", {"id": "VCV0001"}, res)
    c1.close()

    # Cold restart: new instance loads from WAL for matching version, misses on bumped version.
    c2 = ToolResponseCache(sqlite_path=wal_db)
    try:
        c2.set_backend_version("clinvar", "bundle-2026-11-30")
        loaded = c2.get("clinvar_get_variant", {"id": "VCV0001"})
        assert loaded is not None
        assert loaded.structured_content["ok"] is True
        assert loaded.structured_content["_meta"]["cached"] is True

        c2.set_backend_version("clinvar", "bundle-2026-12-07")
        assert c2.get("clinvar_get_variant", {"id": "VCV0001"}) is None
    finally:
        c2.close()


@pytest.mark.asyncio
async def test_cache_swr_serves_stale_on_upstream_error() -> None:
    backends = [BackendDef(name="vep", url_env="X", namespace="vep", tool_cache_ttl=1)]
    cache = ToolResponseCache(backends, stale_ttl=60)
    mw = ToolResponseCacheMiddleware(cache)

    ctx = MagicMock()
    ctx.message = MagicMock()
    ctx.message.name = "vep_recode_variant"
    ctx.message.arguments = {"variant": "17-43094464-G-A"}

    ok = ToolResult(
        structured_content={"success": True, "result": {"v": "ok"}, "_meta": {"source": "vep"}},
        content=[],
        is_error=False,
    )
    await mw.on_call_tool(ctx, AsyncMock(return_value=ok))
    # Force entry expiry into stale window
    for entry in cache._entries.values():
        entry.expires_at = time.monotonic() - 1.0

    failing_next = AsyncMock(side_effect=RuntimeError("503 upstream down"))
    stale = await mw.on_call_tool(ctx, failing_next)
    assert stale.structured_content["result"]["v"] == "ok"
    assert stale.structured_content["_meta"]["cached"] is True
    assert stale.structured_content["_meta"]["cache_stale"] is True


def test_id_coercion_positive_and_zero_false_positives() -> None:
    coerced, recs = coerce_arguments(
        {
            "mondo_id": "MONDO_0007947",
            "hpo_id": " hp_0001166 ",
            "variant_id": "chr17:43094464:G:A",
            "gene": "BRCA1",
        }
    )
    assert coerced == {
        "mondo_id": "MONDO:0007947",
        "hpo_id": "HP:0001166",
        "variant_id": "17-43094464-G-A",
        "gene": "BRCA1",
    }
    assert len(recs) == 3

    # Already-valid inputs produce zero mutations
    clean_args = {
        "mondo_id": "MONDO:0007947",
        "hpo_id": "HP:0001166",
        "query": "hemolytic anemia",
        "variant_id": "17-43094464-G-A",
    }
    same, recs2 = coerce_arguments(clean_args)
    assert same is clean_args
    assert recs2 == []


def test_evidence_state_classifier_covers_all_states() -> None:
    assert classify_evidence_state({"success": True, "result": {"id": "1"}})[0] == "found"
    assert (
        classify_evidence_state({"success": True, "results": [], "total": 0, "truncated": False})[0]
        == "absent_confirmed"
    )
    st, note = classify_evidence_state(
        {"success": True, "results": [{"id": "1"}], "total": 292, "truncated": True}
    )
    assert st == "incomplete_truncated"
    assert note is not None and "292" in note
    assert (
        classify_evidence_state(
            {"success": False, "error_code": "upstream_unavailable", "retryable": True},
            is_error=True,
        )[0]
        == "upstream_degraded"
    )
    assert (
        classify_evidence_state({"success": False, "error_code": "invalid_input"}, is_error=True)[0]
        is None
    )

    tr = ToolResult(
        structured_content={"success": True, "results": [], "total": 0, "_meta": {"source": "x"}},
        content=[],
    )
    stamped = stamp_evidence_state(tr)
    assert stamped.structured_content["_meta"]["evidence_state"] == "absent_confirmed"


def test_build_and_transcript_drift_detection() -> None:
    tracker = BuildDriftTracker()
    assert tracker.observe("s1", "tool_a", {"GRCh38"}, {"NM_007294": {"NM_007294.4"}}) == []
    warnings = tracker.observe("s1", "tool_b", {"GRCh37"}, {"NM_007294": {"NM_007294.3"}})
    codes = {w["code"] for w in warnings}
    assert codes == {"genome_build_drift", "transcript_version_drift"}
    # Different session has zero cross-session bleed
    assert tracker.observe("s2", "tool_b", {"GRCh37"}, {"NM_007294": {"NM_007294.3"}}) == []

    batch_warn = check_batch_drift(
        [
            ("clinvar_lookup", {"assembly": "GRCh37"}, {"pos": 41245466}),
            ("vep_annotate", {"assembly": "GRCh38"}, {"transcript": "NM_007294.4"}),
        ]
    )
    assert any(w["code"] == "genome_build_drift" for w in batch_warn)


def test_namespace_diversity_cap_respects_explicit_namespace() -> None:
    tools = [
        Tool(name=f"clinvar_t{i}", description="clinvar", parameters={"type": "object"})
        for i in range(4)
    ] + [
        Tool(name="mondo_t1", description="mondo", parameters={"type": "object"}),
        Tool(name="hgnc_t1", description="hgnc", parameters={"type": "object"}),
    ]
    generic = apply_namespace_diversity(tools, "pathogenic variant disease", 5)
    assert [t.name for t in generic[:4]] == ["clinvar_t0", "clinvar_t1", "mondo_t1", "hgnc_t1"]

    named = apply_namespace_diversity(tools, "clinvar pathogenic variant", 5)
    assert [t.name for t in named[:4]] == ["clinvar_t0", "clinvar_t1", "clinvar_t2", "clinvar_t3"]


@pytest.mark.asyncio
async def test_call_tools_batch_parallel_isolation_coercion_and_drift() -> None:
    backend = FastMCP("demo-link")

    @backend.tool
    async def lookup_term(term_id: str, assembly: str = "GRCh38") -> dict[str, object]:
        await asyncio.sleep(0.01)
        return {
            "success": True,
            "result": {"term_id": term_id, "assembly": assembly},
            "_meta": {
                "source": "demo-link",
                "data_version": "v1",
                "retrieved_at": "2026-12-03T00:00:00Z",
            },
        }

    settings = RouterSettings(_env_file=None)
    registry = [BackendDef(name="demo", url_env="X", namespace="demo")]
    server = build_server(settings, registry, proxy_targets={"demo": backend})

    async with Client(server) as client:
        listed = {t.name for t in await client.list_tools()}
        assert "call_tools_batch" in listed
        res = await client.call_tool(
            "call_tools_batch",
            {
                "calls": [
                    {
                        "name": "demo_lookup_term",
                        "arguments": {"term_id": "MONDO_0007947", "assembly": "GRCh37"},
                    },
                    {
                        "name": "demo_lookup_term",
                        "arguments": {"term_id": "HP_0001166", "assembly": "GRCh38"},
                    },
                    {"name": "demo_nonexistent", "arguments": {}},
                ]
            },
        )
    data = res.data
    assert data["_meta"]["batch_count"] == 3
    assert data["_meta"]["succeeded"] == 2
    assert data["_meta"]["failed"] == 1
    assert data["results"][0]["response"]["result"]["term_id"] == "MONDO:0007947"
    assert data["results"][0]["response"]["_meta"]["evidence_state"] == "found"
    assert (
        data["results"][0]["response"]["_meta"]["resolved_from"]["normalized_to"] == "MONDO:0007947"
    )
    assert data["results"][1]["response"]["result"]["term_id"] == "HP:0001166"
    assert data["results"][2]["ok"] is False
    assert any(w["code"] == "genome_build_drift" for w in data["_meta"]["warnings"])


@pytest.mark.asyncio
async def test_upstream_client_pool_reuses_and_closes() -> None:
    created = 0

    class _FakePooled:
        def __init__(self, pool: _UpstreamClientPool) -> None:
            nonlocal created
            created += 1
            self.pool = pool
            self.connected = True
            self.closed = False

        def is_connected(self) -> bool:
            return self.connected

        async def release_base_hold(self) -> None:
            self.closed = True
            self.connected = False

    pool = _UpstreamClientPool(lambda p: _FakePooled(p), max_idle=2)
    c1 = pool.acquire()
    assert created == 1
    assert pool.release(c1) is True  # type: ignore[arg-type]
    c2 = pool.acquire()
    assert c2 is c1
    assert created == 1
    assert pool.release(c2) is True  # type: ignore[arg-type]
    await pool.aclose()
    assert c1.closed is True  # type: ignore[attr-defined]
