"""Contract and regression tests for Phase 3 upgrades against real fleet schemas & edge cases.

Guards every bug class caught during deep review:
1. Fleet-baseline schema validation for every tool/arg emitted by dossiers, next_tools, and batch_tool.
2. Dossier real backend shapes (gnomAD summary.overall_af & GRCh37 dataset, HGNC get_gene + GTEx,
   Mondo dict-grouped xrefs & HPO CURIE guard, per-disease ClinGen/GenCC reconciliation, X-GF-Detail).
3. Batch auto-coalescing real error rows (ClinVar found=False, SpliceAI error_code, HGNC unresolved/
   ambiguous/withdrawn, Mondo ok=True obsolete=True), AutoPVS1 maxItems=10 chunking, VEP duplicate
   dedup, and strict-mode null optional params.
4. Cache singleflight + X-GF-Data-Version / _meta.data_version cold-cache key synchronization, and
   SQLite WAL SWR persistence across process restart without premature deletion.
5. Payload distillation on JSON array text blocks without structured_content.
"""

from __future__ import annotations

import asyncio
import json
import time
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from genefoundry_router.batch_tool import _COALESCE_SPECS, _demux_bulk_payload
from genefoundry_router.cache import ToolResponseCache, ToolResponseCacheMiddleware
from genefoundry_router.config import RouterSettings
from genefoundry_router.dossier_reconcile import extract_disease_identity, gene_conflicts
from genefoundry_router.next_tools import derive_next_tools
from genefoundry_router.payload_distill import (
    distill_tool_result,
    reset_detail_override,
    set_detail_override,
)
from genefoundry_router.registry import BackendDef
from genefoundry_router.server import build_server


def _load_fleet_baseline_tools() -> dict[str, dict[str, Any]]:
    raw = json.loads(
        files("genefoundry_router.data").joinpath("fleet-baseline.json").read_text("utf-8")
    )
    by_name: dict[str, dict[str, Any]] = {}
    for ns, bdata in raw["backends"].items():
        for tool in bdata.get("tools", []):
            name = tool["name"]
            qname = name if name.startswith(f"{ns}_") else f"{ns}_{name}"
            by_name[qname] = tool
    return by_name


def _assert_matches_schema(
    by_name: dict[str, dict[str, Any]], tool_name: str, args: dict[str, Any]
) -> None:
    assert tool_name in by_name, f"Tool {tool_name!r} does not exist in fleet-baseline.json"
    schema = by_name[tool_name].get("inputSchema") or {}
    props = schema.get("properties") or {}
    req = set(schema.get("required") or [])
    unknown = [k for k in args if k not in props]
    missing = [k for k in req if k not in args]
    assert not unknown, f"{tool_name}: unknown args {unknown} (allowed: {sorted(props)})"
    assert not missing, f"{tool_name}: missing required args {missing}"
    for k, v in args.items():
        ps = props[k]
        if "enum" in ps:
            assert v in ps["enum"], f"{tool_name}.{k}={v!r} not in {ps['enum']}"


def test_phase3_tools_match_fleet_baseline_schemas() -> None:
    by_name = _load_fleet_baseline_tools()
    all_ns = {name.split("_", 1)[0] for name in by_name}

    # 1. Every derive_next_tools rule must emit valid fleet tools and arguments.
    payloads = [
        (
            "vep_annotate_variant",
            {
                "result": {
                    "variant_id": "17-43094464-G-A",
                    "gene_symbol": "BRCA1",
                    "most_severe_consequence": "stop_gained",
                }
            },
        ),
        (
            "clinvar_get_variant",
            {
                "result": {
                    "variant_id": "17-43094464-G-A",
                    "gene_symbol": "BRCA1",
                    "clinical_significance": "Uncertain significance",
                    "most_severe_consequence": "missense_variant",
                }
            },
        ),
        (
            "clinvar_get_variant",
            {
                "result": {
                    "variant_id": "7-140753336-A-T",
                    "gene_symbol": "BRAF",
                    "somatic_clinical_impact": {"tier": "Tier I"},
                }
            },
        ),
        (
            "clingen_get_gene_validity",
            {
                "result": {"gene_symbol": "BRCA1"},
                "_meta": {"evidence_state": "absent_confirmed"},
            },
        ),
    ]
    for source_tool, payload in payloads:
        hints = derive_next_tools(source_tool, payload, available_namespaces=all_ns)
        assert hints, f"Expected next_tools hints for {source_tool}"
        for hint in hints:
            call = hint["call"]
            if call["tool"] == "call_tool":
                target = call["arguments"]["name"]
                target_args = call["arguments"]["arguments"]
            else:
                target = call["tool"]
                target_args = call["arguments"]
            _assert_matches_schema(by_name, target, target_args)

    # 2. Every _COALESCE_SPECS single -> bulk mapping must match real baseline schemas.
    for single_name, spec in _COALESCE_SPECS.items():
        assert single_name in by_name
        assert spec.bulk_tool in by_name
        s_props = by_name[single_name]["inputSchema"]["properties"]
        b_props = by_name[spec.bulk_tool]["inputSchema"]["properties"]
        if spec.item_key is not None:
            assert spec.item_key in s_props
        else:
            for k in spec.item_keys:
                assert k in s_props
        assert spec.bulk_list_key in b_props
        for k in spec.shared_keys:
            assert k in s_props, f"{single_name} missing shared_key {k}"
            assert k in b_props, f"{spec.bulk_tool} missing shared_key {k}"
        max_items = b_props[spec.bulk_list_key].get("maxItems")
        if max_items is not None and max_items < 12:
            assert spec.max_items is not None and spec.max_items <= max_items

    # 3. Every dossier subcall contract must match fleet-baseline.json.
    dossier_subcalls = [
        ("gnomad_resolve_variant_id", {"query": "rs80357906", "dataset": "gnomad_r2_1"}),
        (
            "vep_annotate_variant",
            {"variant": "17-43094464-G-A", "assembly": "GRCh38", "response_mode": "compact"},
        ),
        (
            "gnomad_get_variant_frequencies",
            {"variant_id": "17-43094464-G-A", "dataset": "gnomad_r2_1", "response_mode": "compact"},
        ),
        ("clinvar_get_variant", {"identifier": "rs80357906", "response_mode": "compact"}),
        ("litvar_get_variant_literature", {"variant_id": "rs80357906"}),
        (
            "spliceai_predict_splicing",
            {"variant_id": "17-43094464-G-A", "genome_build": "GRCh38", "response_mode": "compact"},
        ),
        ("hgnc_get_gene", {"query": "BRCA1", "response_mode": "compact"}),
        ("hgnc_resolve_symbol", {"query": "BRCA1"}),
        ("clingen_get_gene_validity", {"gene_symbol": "BRCA1", "response_mode": "compact"}),
        ("clingen_get_gene_dosage", {"gene_symbol": "BRCA1", "response_mode": "compact"}),
        ("gencc_get_gene_curations", {"gene_symbol": "BRCA1", "response_mode": "compact"}),
        ("gnomad_get_gene_details", {"gene": "BRCA1", "response_mode": "compact"}),
        ("hpo_get_phenotypes_for_gene", {"gene": "BRCA1", "limit": 20, "response_mode": "compact"}),
        (
            "gtex_get_median_expression_levels",
            {"gencode_id": ["ENSG00000012048"], "top_n": 10, "response_mode": "compact"},
        ),
        ("mondo_get_disease", {"term": "Marfan syndrome", "response_mode": "compact"}),
        ("mondo_resolve_disease", {"query": "Marfan syndrome"}),
        ("mondo_search_diseases", {"query": "Marfan syndrome", "limit": 3}),
        (
            "hpo_get_genes_for_disease",
            {"disease_id": "OMIM:154700", "limit": 30, "response_mode": "compact"},
        ),
        ("orphanet_get_disease_genes", {"term": "ORPHA:558", "response_mode": "compact"}),
        (
            "orphanet_search_diseases",
            {"query": "Marfan syndrome", "limit": 5, "response_mode": "compact"},
        ),
        ("clingen_search_validity", {"mondo": "MONDO:0007947", "response_mode": "compact"}),
        ("panelapp_search_panels", {"query": "Marfan syndrome"}),
    ]
    for tool_name, args in dossier_subcalls:
        _assert_matches_schema(by_name, tool_name, args)


def test_real_mondo_dict_xrefs_and_per_disease_gene_conflicts() -> None:
    mondo_payload = {
        "mondo_id": "MONDO:0007947",
        "name": "Marfan syndrome",
        "xrefs": {
            "OMIM": [
                {"object_id": "OMIM:999999", "predicate": "relatedMatch"},
                {"object_id": "OMIM:154700", "predicate": "exactMatch"},
            ],
            "ORPHA": [{"object_id": "ORPHA:558", "predicate": "equivalentTo"}],
        },
    }
    assert extract_disease_identity("Marfan syndrome", mondo_payload) == (
        "MONDO:0007947",
        "OMIM:154700",
        "ORPHA:558",
    )
    # Direct CURIE input works even when Mondo is down.
    assert extract_disease_identity("OMIM:154700", None) == (None, "OMIM:154700", None)

    # Multi-disease gene: Definitive for disease A + Disputed for disease B is NOT a conflict.
    no_conflict = gene_conflicts(
        {
            "clingen_validity": {
                "records": [{"mondo": "MONDO:0000001", "classification": "Definitive"}]
            },
            "gencc": {
                "diseases": [
                    {"disease_curie": "MONDO:0000001", "strongest_classification": "Definitive"},
                    {"disease_curie": "MONDO:0000002", "strongest_classification": "Disputed"},
                ]
            },
        }
    )
    assert no_conflict == []

    # Same-disease discordance IS flagged with the discordant MONDO ID.
    same_disease = gene_conflicts(
        {
            "clingen_validity": {
                "records": [{"mondo": "MONDO:0000001", "classification": "Definitive"}]
            },
            "gencc": {
                "diseases": [
                    {"disease_curie": "MONDO:0000001", "strongest_classification": "Disputed"}
                ]
            },
        }
    )
    assert len(same_disease) == 1
    assert same_disease[0]["diseases"] == ["MONDO:0000001"]


@pytest.mark.asyncio
async def test_dossiers_real_backend_shapes_and_detail_override() -> None:
    seen_gnomad_datasets: list[str] = []
    seen_hpo_disease_ids: list[str] = []

    vep = FastMCP("vep-link")

    @vep.tool
    async def annotate_variant(
        variant: str, assembly: str = "GRCh38", response_mode: str = "compact"
    ) -> dict[str, Any]:
        return {
            "success": True,
            "result": {
                "variant_id": variant,
                "most_severe_consequence": "stop_gained",
                "transcript_consequences": [
                    {"transcript_id": "ENST1", "mane_select": "NM_001.1", "impact": "HIGH"},
                    {"transcript_id": "ENST2", "impact": "MODIFIER"},
                    {"transcript_id": "ENST3", "impact": "MODIFIER"},
                ],
            },
        }

    gnomad = FastMCP("gnomad-link")

    @gnomad.tool
    async def get_variant_frequencies(
        variant_id: str, dataset: str = "gnomad_r4", response_mode: str = "compact"
    ) -> dict[str, Any]:
        seen_gnomad_datasets.append(dataset)
        return {
            "success": True,
            "headline": "Common variant",
            "variant_id": variant_id,
            "dataset": dataset,
            "summary": {"overall_af": 0.032, "max_pop_af": 0.05},
        }

    @gnomad.tool
    async def get_gene_details(gene: str, response_mode: str = "compact") -> dict[str, Any]:
        return {"success": True, "gene": gene, "pLI": 0.99}

    clinvar = FastMCP("clinvar-link")

    @clinvar.tool
    async def get_variant(identifier: str, response_mode: str = "compact") -> dict[str, Any]:
        return {"success": True, "identifier": identifier, "clinical_significance": "Pathogenic"}

    hgnc = FastMCP("hgnc-link")

    @hgnc.tool
    async def get_gene(query: str, response_mode: str = "compact") -> dict[str, Any]:
        return {
            "success": True,
            "symbol": "BRCA1",
            "hgnc_id": "HGNC:1100",
            "ensembl_gene_id": "ENSG00000012048",
        }

    gtex = FastMCP("gtex-link")

    @gtex.tool
    async def get_median_expression_levels(
        gencode_id: list[str], top_n: int = 10, response_mode: str = "compact"
    ) -> dict[str, Any]:
        return {"success": True, "gencode_id": gencode_id, "tissues": [{"tissue": "Ovary"}]}

    mondo = FastMCP("mondo-link")

    @mondo.tool
    async def get_disease(term: str, response_mode: str = "compact") -> dict[str, Any]:
        if term == "NoXrefDisease":
            return {"success": True, "mondo_id": "MONDO:0099999", "name": term, "xrefs": {}}
        return {
            "success": True,
            "mondo_id": "MONDO:0007947",
            "name": "Marfan syndrome",
            "xrefs": {
                "OMIM": [{"object_id": "OMIM:154700", "predicate": "exactMatch"}],
                "ORPHA": [{"object_id": "ORPHA:558", "predicate": "exactMatch"}],
            },
        }

    hpo = FastMCP("hpo-link")

    @hpo.tool
    async def get_genes_for_disease(
        disease_id: str, limit: int = 30, response_mode: str = "compact"
    ) -> dict[str, Any]:
        seen_hpo_disease_ids.append(disease_id)
        return {"success": True, "disease_id": disease_id, "genes": [{"gene_symbol": "FBN1"}]}

    clingen = FastMCP("clingen-link")

    @clingen.tool
    async def search_validity(
        mondo: str | None = None, disease: str | None = None, response_mode: str = "compact"
    ) -> dict[str, Any]:
        return {"success": True, "records": [{"mondo": mondo, "classification": "Definitive"}]}

    registry = [
        BackendDef(name=ns, url_env="X", namespace=ns)
        for ns in ("vep", "gnomad", "clinvar", "hgnc", "gtex", "mondo", "hpo", "clingen")
    ]
    server = build_server(
        RouterSettings(_env_file=None),
        registry,
        proxy_targets={
            "vep": vep,
            "gnomad": gnomad,
            "clinvar": clinvar,
            "hgnc": hgnc,
            "gtex": gtex,
            "mondo": mondo,
            "hpo": hpo,
            "clingen": clingen,
        },
    )

    async with Client(server) as client:
        # GRCh37 passes dataset=gnomad_r2_1, extracts summary.overall_af, and honors explicit
        # detail="full" / detail="summary" even if an outer detail override is active.
        tok = set_detail_override("summary")
        try:
            vd_full = (
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gf_variant_dossier",
                        "arguments": {
                            "variant": "17-41245466-G-A",
                            "assembly": "GRCh37",
                            "detail": "full",
                        },
                    },
                )
            ).data
            vd_sum = (
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gf_variant_dossier",
                        "arguments": {
                            "variant": "17-41245466-G-A",
                            "assembly": "GRCh37",
                            "detail": "summary",
                        },
                    },
                )
            ).data
        finally:
            reset_detail_override(tok)

        assert seen_gnomad_datasets == ["gnomad_r2_1", "gnomad_r2_1"]
        assert len(vd_full["sections"]["vep"]["result"]["transcript_consequences"]) == 3
        assert vd_full["_meta"]["omitted_transcripts"] == 0
        assert len(vd_sum["sections"]["vep"]["result"]["transcript_consequences"]) == 1
        assert vd_sum["_meta"]["omitted_transcripts"] == 2
        assert any(c["code"] == "clinvar_gnomad_frequency_discordance" for c in vd_sum["conflicts"])

        # Gene dossier hits hgnc_get_gene, gnomad_get_gene_details(gene=...), and gtex!
        gd = (
            await client.call_tool(
                "call_tool",
                {"name": "gf_gene_dossier", "arguments": {"gene": "BRCA1"}},
            )
        ).data
        assert gd["canonical"]["ensembl_gene_id"] == "ENSG00000012048"
        assert gd["sections"]["gnomad"]["gene"] == "BRCA1"
        assert gd["sections"]["gtex"]["gencode_id"] == ["ENSG00000012048"]

        # Disease dossier resolves dict-grouped OMIM/ORPHA xrefs and queries ClinGen + HPO.
        dd = (
            await client.call_tool(
                "call_tool",
                {"name": "gf_disease_dossier", "arguments": {"disease": "Marfan syndrome"}},
            )
        ).data
        assert dd["canonical"] == {
            "mondo_id": "MONDO:0007947",
            "omim_id": "OMIM:154700",
            "orpha_id": "ORPHA:558",
        }
        assert seen_hpo_disease_ids == ["OMIM:154700"]
        assert "clingen_validity" in dd["sections"]

        # When Mondo has no OMIM/ORPHA xref, HPO is skipped cleanly instead of sending MONDO:...
        dd_noxref = (
            await client.call_tool(
                "call_tool",
                {"name": "gf_disease_dossier", "arguments": {"disease": "NoXrefDisease"}},
            )
        ).data
        assert dd_noxref["missing_sources"]["hpo_genes"] == "no_hpo_disease_curie"
        assert seen_hpo_disease_ids == ["OMIM:154700"]


@pytest.mark.asyncio
async def test_batch_coalescing_real_errors_chunking_dedup_and_strict_nulls() -> None:
    # Real per-row miss/error contracts across ClinVar, SpliceAI, HGNC, and Mondo.
    clinvar_demux = _demux_bulk_payload(
        _COALESCE_SPECS["clinvar_get_variant"],
        {
            "success": True,
            "results": [
                {"identifier": "VCV1", "found": True},
                {"identifier": "VCV2", "found": False},
            ],
        },
        ["VCV1", "VCV2"],
    )
    assert clinvar_demux is not None
    assert [ok for ok, _ in clinvar_demux] == [True, False]

    splice_demux = _demux_bulk_payload(
        _COALESCE_SPECS["spliceai_predict_splicing"],
        {
            "success": True,
            "results": [
                {"variant": "v1", "delta": 0.9},
                {"variant": "v2", "error_code": "not_found"},
            ],
        },
        ["v1", "v2"],
    )
    assert splice_demux is not None
    assert [ok for ok, _ in splice_demux] == [True, False]

    hgnc_demux = _demux_bulk_payload(
        _COALESCE_SPECS["hgnc_resolve_symbol"],
        {
            "success": True,
            "results": [
                {"query": "BRCA1", "hgnc_id": "HGNC:1100"},
                {"query": "NOPE", "hgnc_id": None, "unresolved": True},
                {"query": "AMB", "hgnc_id": None, "ambiguous": True},
                {"query": "OLD", "hgnc_id": None, "obsolete": True},
            ],
        },
        ["BRCA1", "NOPE", "AMB", "OLD"],
    )
    assert hgnc_demux is not None
    assert [ok for ok, _ in hgnc_demux] == [True, False, False, False]

    # Mondo resolved obsolete terms have ok=True and must stay ok=True.
    mondo_demux = _demux_bulk_payload(
        _COALESCE_SPECS["mondo_resolve_disease"],
        {
            "success": True,
            "results": [
                {"index": 0, "mondo_id": "MONDO:0001", "obsolete": True, "ok": True},
                {"index": 1, "ok": False, "error_code": "not_found"},
            ],
        },
        ["q1", "q2"],
    )
    assert mondo_demux is not None
    assert [ok for ok, _ in mondo_demux] == [True, False]

    # End-to-end: 12 AutoPVS1 calls chunk to 10+2; duplicate VEP + strict null allele coalesces once.
    pvs1_chunk_sizes: list[int] = []
    vep_received: list[list[str]] = []

    autopvs1 = FastMCP("autopvs1-link")

    @autopvs1.tool
    async def get_variant_pvs1_data(genome_build: str, variant_id: str) -> dict[str, Any]:
        return {"success": True, "result": {"variant_id": variant_id}}

    @autopvs1.tool
    async def get_variants_pvs1_data_bulk(items: list[dict[str, str]]) -> dict[str, Any]:
        assert len(items) <= 10
        pvs1_chunk_sizes.append(len(items))
        return {
            "success": True,
            "results": [{"ok": True, "input": it, "data": it} for it in items],
        }

    vep = FastMCP("vep-link")

    @vep.tool
    async def annotate_variant(
        variant: str, assembly: str = "GRCh38", allele: str | None = None
    ) -> dict[str, Any]:
        return {"success": True, "result": {"input": variant}}

    @vep.tool
    async def annotate_variants_batch(
        variants: list[str], assembly: str = "GRCh38"
    ) -> dict[str, Any]:
        vep_received.append(list(variants))
        return {
            "success": True,
            "results": [{"input": v, "consequence": "missense_variant"} for v in variants],
            "errors": [],
        }

    registry = [
        BackendDef(name="autopvs1", url_env="X", namespace="autopvs1"),
        BackendDef(name="vep", url_env="X", namespace="vep"),
    ]
    server = build_server(
        RouterSettings(_env_file=None),
        registry,
        proxy_targets={"autopvs1": autopvs1, "vep": vep},
    )

    async with Client(server) as client:
        # 12 AutoPVS1 calls -> chunked 10 + 2
        res_pvs1 = (
            await client.call_tool(
                "call_tools_batch",
                {
                    "calls": [
                        {
                            "name": "autopvs1_get_variant_pvs1_data",
                            "arguments": {"genome_build": "hg38", "variant_id": f"1-{i}-A-G"},
                        }
                        for i in range(1, 13)
                    ]
                },
            )
        ).data
        assert sorted(pvs1_chunk_sizes) == [2, 10]
        assert res_pvs1["_meta"]["coalesced_batches"] == 2
        assert all(r["ok"] for r in res_pvs1["results"])

        # Duplicate VEP input + strict null optional param (`allele: None`)
        res_vep = (
            await client.call_tool(
                "call_tools_batch",
                {
                    "calls": [
                        {
                            "name": "vep_annotate_variant",
                            "arguments": {
                                "variant": "1-10-A-G",
                                "assembly": "GRCh38",
                                "allele": None,
                            },
                        },
                        {
                            "name": "vep_annotate_variant",
                            "arguments": {
                                "variant": "1-10-A-G",
                                "assembly": "GRCh38",
                                "allele": None,
                            },
                        },
                    ]
                },
            )
        ).data
        assert vep_received == [["1-10-A-G"]]
        assert res_vep["_meta"]["coalesced_batches"] == 1
        assert isinstance(res_vep["results"][0]["response"]["result"], dict)
        assert isinstance(res_vep["results"][1]["response"]["result"], dict)


@pytest.mark.asyncio
async def test_cache_singleflight_with_data_version_and_wal_swr(tmp_path: Path) -> None:
    wal = tmp_path / "swr-cache.sqlite3"
    cache = ToolResponseCache(default_ttls={"clinvar": 300}, stale_ttl=3600, sqlite_path=wal)
    mw = ToolResponseCacheMiddleware(cache)
    upstream_calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_call_next(_ctx: Any) -> dict[str, Any]:
        nonlocal upstream_calls
        upstream_calls += 1
        started.set()
        await release.wait()
        # Simulate X-GF-Data-Version HTTP response hook setting the namespace version mid-flight!
        cache.set_backend_version("clinvar", "bundle-2026-12-03")
        return {
            "success": True,
            "result": {"id": "VCV1"},
            "_meta": {"data_version": "bundle-2026-12-03"},
        }

    ctx = SimpleNamespace(
        message=SimpleNamespace(name="clinvar_get_variant", arguments={"identifier": "VCV1"})
    )
    t1 = asyncio.create_task(mw.on_call_tool(ctx, fake_call_next))
    await started.wait()
    t2 = asyncio.create_task(mw.on_call_tool(ctx, fake_call_next))
    await asyncio.sleep(0.02)
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert upstream_calls == 1
    assert r1["result"]["id"] == "VCV1"
    assert r2["result"]["id"] == "VCV1"

    # Third call must HIT the cache under the new versioned key (no second upstream call).
    r3 = await mw.on_call_tool(ctx, fake_call_next)
    assert upstream_calls == 1
    assert r3["_meta"]["cached"] is True
    cache.close()

    # WAL SWR persistence across restart: expired row inside stale_ttl must NOT be deleted on miss.
    wal2 = tmp_path / "swr-restart.sqlite3"
    c1 = ToolResponseCache(default_ttls={"clinvar": 1}, stale_ttl=3600, sqlite_path=wal2)
    c1.set(
        "clinvar_get_variant",
        {"identifier": "VCV2"},
        {"success": True, "result": {"v": 2}, "_meta": {}},
        ttl=1,
    )
    c1.close()

    # Backdate expires_at in SQLite so the entry is expired (but well inside 3600s stale_ttl).
    import sqlite3

    with sqlite3.connect(str(wal2)) as conn:
        conn.execute("UPDATE tool_cache SET expires_at = ?", (time.time() - 10,))
        conn.commit()

    c2 = ToolResponseCache(default_ttls={"clinvar": 1}, stale_ttl=3600, sqlite_path=wal2)
    try:
        mw2 = ToolResponseCacheMiddleware(c2)
        ctx2 = SimpleNamespace(
            message=SimpleNamespace(name="clinvar_get_variant", arguments={"identifier": "VCV2"})
        )

        async def failing_upstream(_ctx: Any) -> Any:
            raise RuntimeError("backend down")

        # Middleware first calls _get_by_key(allow_stale=False) -> miss (must NOT delete WAL row),
        # then upstream fails -> _get_by_key(allow_stale=True) -> serves stale WAL entry!
        stale_res = await mw2.on_call_tool(ctx2, failing_upstream)
        assert stale_res["result"]["v"] == 2
        assert stale_res["_meta"]["cached"] is True
        assert stale_res["_meta"]["cache_stale"] is True
    finally:
        c2.close()


def test_distill_json_array_text_without_structured_content() -> None:
    arr = [
        {
            "most_severe_consequence": "stop_gained",
            "transcript_consequences": [
                {"transcript_id": "ENST1", "mane_select": "NM_1", "impact": "HIGH"},
                {"transcript_id": "ENST2", "impact": "MODIFIER"},
            ],
        }
    ]
    tr = ToolResult(
        content=[TextContent(type="text", text=json.dumps(arr, indent=2))],
        structured_content=None,
        is_error=False,
    )
    out = distill_tool_result(tr, detail="summary")
    parsed = json.loads(out.content[0].text)
    assert "\n" not in out.content[0].text
    assert len(parsed[0]["transcript_consequences"]) == 1
    assert parsed[0]["omitted_transcripts"] == 1
