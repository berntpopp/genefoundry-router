"""Comprehensive tests for Phase 3 router upgrades.

Covers:
1. Deterministic composite dossier tools (variant, gene, disease) with conflict detection.
2. Payload distillation, MANE-first transcript pruning, and minified JSON text output.
3. Batch auto-coalescing in ``call_tools_batch`` (positional, keyed/VEP, dict-item/AutoPVS1, fallback).
4. Deterministic ``_meta.next_tools`` affordances and offline hybrid concept/ngram + BM25 RRF search.
5. Persistent WAL/SWR cache wiring and ``X-GF-Data-Version`` header auto-propagation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import Client, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from genefoundry_router.composition import _observe_http_errors
from genefoundry_router.config import RouterSettings
from genefoundry_router.hybrid_search import HybridConceptIndex, rrf_fuse
from genefoundry_router.next_tools import derive_next_tools
from genefoundry_router.payload_distill import (
    distill_payload,
    distill_tool_result,
    prune_transcripts_mane_first,
)
from genefoundry_router.registry import BackendDef
from genefoundry_router.server import build_server


def test_mane_first_transcript_pruning_and_minification() -> None:
    transcripts = [
        {
            "transcript_id": "ENST0001",
            "impact": "MODIFIER",
            "consequence_terms": ["intron_variant"],
        },
        {
            "transcript_id": "ENST0002",
            "mane_select": "NM_0001.4",
            "impact": "MODERATE",
            "consequence_terms": ["missense_variant"],
        },
        {
            "transcript_id": "ENST0003",
            "mane_plus_clinical": "NM_0002.1",
            "impact": "MODERATE",
            "consequence_terms": ["missense_variant"],
        },
        {
            "transcript_id": "ENST0004",
            "canonical": 1,
            "impact": "LOW",
            "consequence_terms": ["synonymous_variant"],
        },
        {
            "transcript_id": "ENST0005",
            "impact": "HIGH",
            "consequence_terms": ["stop_gained"],
        },
        {
            "transcript_id": "ENST0006",
            "impact": "MODIFIER",
            "consequence_terms": ["downstream_gene_variant"],
        },
    ]
    kept, omitted = prune_transcripts_mane_first(transcripts, most_severe="stop_gained")
    assert [t["transcript_id"] for t in kept] == ["ENST0002", "ENST0003", "ENST0004", "ENST0005"]
    assert omitted == 2

    payload = {
        "success": True,
        "most_severe_consequence": "stop_gained",
        "transcript_consequences": transcripts,
        "notes": {"kind": "untrusted_text", "text": "raw", "transcripts": transcripts},
        "_meta": {"source": "vep"},
    }
    distilled, total_omitted = distill_payload(payload, detail="summary")
    assert total_omitted == 2
    assert distilled["omitted_transcripts"] == 2
    assert distilled["total_transcripts"] == 6
    # Untrusted text block is never mutated/pruned.
    assert len(distilled["notes"]["transcripts"]) == 6

    pretty = json.dumps(payload, indent=2)
    tr = ToolResult(
        content=[TextContent(type="text", text=pretty)],
        structured_content=payload,
        is_error=False,
    )
    minified_full = distill_tool_result(tr, detail="full")
    assert "\n" not in minified_full.content[0].text
    assert ": " not in minified_full.content[0].text
    assert len(minified_full.structured_content["transcript_consequences"]) == 6

    distilled_tr = distill_tool_result(tr, detail="summary")
    assert len(distilled_tr.structured_content["transcript_consequences"]) == 4
    assert distilled_tr.structured_content["_meta"]["omitted_transcripts"] == 2


def test_deterministic_next_tools_rules_and_filtering() -> None:
    ns = {"vep", "autopvs1", "clingen", "spliceai", "mavedb", "metadome", "litvar", "gencc"}
    lof_payload = {
        "success": True,
        "result": {
            "variant_id": "17-43094464-G-A",
            "gene_symbol": "BRCA1",
            "most_severe_consequence": "stop_gained",
        },
        "_meta": {"source": "vep"},
    }
    hints = derive_next_tools(
        "vep_annotate_variant",
        lof_payload,
        available_namespaces=ns,
        pinned={"autopvs1_get_variant_pvs1_data"},
    )
    tools = [h["tool"] for h in hints]
    assert tools == ["autopvs1_get_variant_pvs1_data", "clingen_get_gene_dosage"]
    assert hints[0]["call"]["tool"] == "autopvs1_get_variant_pvs1_data"
    assert hints[1]["call"]["tool"] == "call_tool"

    vus_payload = {
        "success": True,
        "result": {
            "variant_id": "17-43094464-G-A",
            "gene_symbol": "BRCA1",
            "clinical_significance": "Uncertain significance",
        },
        "_meta": {"source": "clinvar"},
    }
    vus_hints = derive_next_tools("clinvar_get_variant", vus_payload, available_namespaces=ns)
    vus_tools = [h["tool"] for h in vus_hints]
    assert "spliceai_predict_splicing" in vus_tools
    assert "mavedb_search_score_sets" in vus_tools
    assert "litvar_get_variant_literature" in vus_tools
    assert len(vus_hints) <= 4

    # Only returns tools whose namespace is mounted.
    narrow = derive_next_tools("clinvar_get_variant", vus_payload, available_namespaces={"clinvar"})
    assert narrow == []


def test_offline_hybrid_concept_index_and_rrf() -> None:
    docs = [
        "hgnc resolve symbol map gene alias identifier ensembl uniprot ncbi xref",
        "spliceai predict splicing donor acceptor intron cryptic exon delta score",
        "clinpgx cpic dosing guidelines pharmacogenomics drug metabolism",
    ]
    idx = HybridConceptIndex(docs)
    assert idx.query("pharmacogenetic drug dosing", 3)[0] == 2
    assert idx.query("cryptic splice junction", 3)[0] == 1
    assert idx.query("", 3) == []

    fused = rrf_fuse([0, 1, 2], [2, 1, 0], limit=3, hybrid_weight=0.5)
    assert set(fused) == {0, 1, 2}


@pytest.mark.asyncio
async def test_batch_auto_coalescing_positional_keyed_dict_and_fallback() -> None:
    counts = {"clinvar_single": 0, "clinvar_bulk": 0, "vep_bulk": 0, "pvs1_bulk": 0}

    clinvar = FastMCP("clinvar-link")

    @clinvar.tool
    async def get_variant(identifier: str, response_mode: str = "compact") -> dict[str, Any]:
        counts["clinvar_single"] += 1
        return {"success": True, "result": {"identifier": identifier, "sig": "Pathogenic"}}

    @clinvar.tool
    async def get_variants(
        identifiers: list[str], response_mode: str = "compact"
    ) -> dict[str, Any]:
        counts["clinvar_bulk"] += 1
        return {
            "success": True,
            "results": [{"identifier": i, "found": True, "sig": "Pathogenic"} for i in identifiers],
            "_meta": {"source": "clinvar-link", "data_version": "2026-12"},
        }

    vep = FastMCP("vep-link")

    @vep.tool
    async def annotate_variant(variant: str, assembly: str = "GRCh38") -> dict[str, Any]:
        return {"success": True, "result": {"input": variant, "assembly": assembly}}

    @vep.tool
    async def annotate_variants_batch(
        variants: list[str], assembly: str = "GRCh38"
    ) -> dict[str, Any]:
        counts["vep_bulk"] += 1
        return {
            "success": True,
            "results": [
                {"input": variants[0], "most_severe_consequence": "missense_variant"},
                {"input": variants[0], "most_severe_consequence": "synonymous_variant"},
            ],
            "errors": [{"input": variants[1], "error_code": "not_found"}],
            "_meta": {"source": "vep-link"},
        }

    autopvs1 = FastMCP("autopvs1-link")

    @autopvs1.tool
    async def get_variant_pvs1_data(genome_build: str, variant_id: str) -> dict[str, Any]:
        return {"success": True, "result": {"variant_id": variant_id, "pvs1": "VeryStrong"}}

    @autopvs1.tool
    async def get_variants_pvs1_data_bulk(items: list[dict[str, str]]) -> dict[str, Any]:
        counts["pvs1_bulk"] += 1
        return {
            "success": True,
            "results": [
                {
                    "ok": True,
                    "input": it,
                    "data": {"variant_id": it["variant_id"], "pvs1": "VeryStrong"},
                }
                for it in items
            ],
            "_meta": {"source": "autopvs1-link"},
        }

    registry = [
        BackendDef(name="clinvar", url_env="X", namespace="clinvar"),
        BackendDef(name="vep", url_env="X", namespace="vep"),
        BackendDef(name="autopvs1", url_env="X", namespace="autopvs1"),
    ]
    server = build_server(
        RouterSettings(_env_file=None),
        registry,
        proxy_targets={"clinvar": clinvar, "vep": vep, "autopvs1": autopvs1},
    )

    async with Client(server) as client:
        res = await client.call_tool(
            "call_tools_batch",
            {
                "calls": [
                    {"name": "clinvar_get_variant", "arguments": {"identifier": "VCV0001"}},
                    {"name": "clinvar_get_variant", "arguments": {"identifier": "VCV0002"}},
                    {
                        "name": "vep_annotate_variant",
                        "arguments": {"variant": "1-10-A-G", "assembly": "GRCh38"},
                    },
                    {
                        "name": "vep_annotate_variant",
                        "arguments": {"variant": "1-99-A-T", "assembly": "GRCh38"},
                    },
                    {
                        "name": "autopvs1_get_variant_pvs1_data",
                        "arguments": {"genome_build": "hg38", "variant_id": "chr17:100:G:A"},
                    },
                    {
                        "name": "autopvs1_get_variant_pvs1_data",
                        "arguments": {"genome_build": "hg38", "variant_id": "17-200-C-T"},
                    },
                ]
            },
        )
    data = res.data
    assert counts["clinvar_single"] == 0
    assert counts["clinvar_bulk"] == 1
    assert counts["vep_bulk"] == 1
    assert counts["pvs1_bulk"] == 1
    assert data["_meta"]["coalesced_batches"] == 3
    assert data["results"][0]["ok"] is True
    assert data["results"][0]["response"]["result"]["identifier"] == "VCV0001"
    assert data["results"][1]["response"]["result"]["identifier"] == "VCV0002"
    # VEP multi-allelic preserved at index 2; VEP per-item error demuxed at index 3
    assert data["results"][2]["ok"] is True
    assert len(data["results"][2]["response"]["result"]) == 2
    assert data["results"][3]["ok"] is False
    # AutoPVS1 coerced chr17:100:G:A -> 17-100-G-A before coalescing
    assert data["results"][4]["response"]["result"]["data"]["variant_id"] == "17-100-G-A"
    assert data["results"][5]["response"]["result"]["data"]["variant_id"] == "17-200-C-T"


@pytest.mark.asyncio
async def test_composite_dossiers_discoverable_reconcile_and_flag_conflicts() -> None:
    vep = FastMCP("vep-link")

    @vep.tool
    async def annotate_variant(
        variant: str, assembly: str = "GRCh38", response_mode: str = "compact"
    ) -> dict[str, Any]:
        return {
            "success": True,
            "result": {
                "variant_id": variant,
                "gene_symbol": "BRCA1",
                "most_severe_consequence": "stop_gained",
                "transcript_consequences": [
                    {
                        "transcript_id": "ENST1",
                        "mane_select": "NM_007294.4",
                        "impact": "HIGH",
                        "consequence_terms": ["stop_gained"],
                    },
                    {
                        "transcript_id": "ENST2",
                        "impact": "MODIFIER",
                        "consequence_terms": ["intron_variant"],
                    },
                    {
                        "transcript_id": "ENST3",
                        "impact": "MODIFIER",
                        "consequence_terms": ["downstream_gene_variant"],
                    },
                ],
            },
            "_meta": {"source": "vep-link", "data_version": "vep-113"},
        }

    gnomad = FastMCP("gnomad-link")

    @gnomad.tool
    async def get_variant_frequencies(
        variant_id: str, response_mode: str = "compact"
    ) -> dict[str, Any]:
        return {
            "success": True,
            "result": {"variant_id": variant_id, "af": 0.045},
            "_meta": {"source": "gnomad-link", "data_version": "v4.1"},
        }

    clinvar = FastMCP("clinvar-link")

    @clinvar.tool
    async def get_variant(identifier: str, response_mode: str = "compact") -> dict[str, Any]:
        return {
            "success": True,
            "result": {"identifier": identifier, "clinical_significance": "Pathogenic"},
            "_meta": {"source": "clinvar-link", "data_version": "2026-12"},
        }

    hgnc = FastMCP("hgnc-link")

    @hgnc.tool
    async def resolve_symbol(query: str) -> dict[str, Any]:
        return {
            "success": True,
            "result": {
                "symbol": "BRCA1",
                "hgnc_id": "HGNC:1100",
                "ensembl_gene_id": "ENSG00000012048",
            },
        }

    clingen = FastMCP("clingen-link")

    @clingen.tool
    async def get_gene_validity(gene_symbol: str, response_mode: str = "compact") -> dict[str, Any]:
        return {
            "success": True,
            "result": {"gene_symbol": gene_symbol, "classification": "Definitive"},
        }

    gencc = FastMCP("gencc-link")

    @gencc.tool
    async def get_gene_curations(
        gene_symbol: str, response_mode: str = "compact"
    ) -> dict[str, Any]:
        return {
            "success": True,
            "result": {"gene_symbol": gene_symbol, "classification": "Disputed"},
        }

    mondo = FastMCP("mondo-link")

    @mondo.tool
    async def resolve_disease(query: str) -> dict[str, Any]:
        return {
            "success": True,
            "result": {"mondo_id": "MONDO:0007947", "xrefs": ["OMIM:154700", "ORPHA:558"]},
        }

    hpo = FastMCP("hpo-link")

    @hpo.tool
    async def get_genes_for_disease(
        disease_id: str, limit: int = 30, response_mode: str = "compact"
    ) -> dict[str, Any]:
        return {"success": True, "results": [{"gene_symbol": "FBN1"}]}

    orphanet = FastMCP("orphanet-link")

    @orphanet.tool
    async def get_disease_genes(term: str, response_mode: str = "compact") -> dict[str, Any]:
        return {"success": True, "results": [{"gene_symbol": "TGFBR2"}]}

    registry = [
        BackendDef(name=ns, url_env="X", namespace=ns)
        for ns in (
            "vep",
            "gnomad",
            "clinvar",
            "hgnc",
            "clingen",
            "gencc",
            "mondo",
            "hpo",
            "orphanet",
        )
    ]
    server = build_server(
        RouterSettings(_env_file=None),
        registry,
        proxy_targets={
            "vep": vep,
            "gnomad": gnomad,
            "clinvar": clinvar,
            "hgnc": hgnc,
            "clingen": clingen,
            "gencc": gencc,
            "mondo": mondo,
            "hpo": hpo,
            "orphanet": orphanet,
        },
    )

    async with Client(server) as client:
        listed_names = {t.name for t in await client.list_tools()}
        assert "gf_variant_dossier" not in listed_names  # zero tools/list token bloat

        hits = (
            await client.call_tool(
                "search_tools", {"query": "variant dossier comprehensive summary"}
            )
        ).data
        assert any(h["name"] == "gf_variant_dossier" for h in hits)

        # Variant dossier: conflict flagged (ClinVar Pathogenic + gnomAD AF 0.045), MANE pruned
        vd = (
            await client.call_tool(
                "call_tool",
                {
                    "name": "gf_variant_dossier",
                    "arguments": {"variant": "17-43094464-G-A", "detail": "summary"},
                },
            )
        ).data
        assert vd["success"] is True
        assert vd["_meta"]["omitted_transcripts"] == 2
        assert any(c["code"] == "clinvar_gnomad_frequency_discordance" for c in vd["conflicts"])
        assert "spliceai" in vd["missing_sources"]

        # Gene dossier: ClinGen Definitive vs GenCC Disputed conflict flagged
        gd = (
            await client.call_tool(
                "call_tool",
                {"name": "gf_gene_dossier", "arguments": {"gene": "BRCA1"}},
            )
        ).data
        assert gd["canonical"]["symbol"] == "BRCA1"
        assert any(c["code"] == "clingen_gencc_validity_discordance" for c in gd["conflicts"])

        # Empty dossier inputs fail fast with invalid_input without calling backends
        empty_v = (
            await client.call_tool(
                "call_tool",
                {"name": "gf_variant_dossier", "arguments": {"variant": "   "}},
            )
        ).data
        assert empty_v["success"] is False and empty_v["error_code"] == "invalid_input"

        # Disease dossier: HPO (FBN1) vs Orphanet (TGFBR2) disjoint gene set conflict flagged
        dd = (
            await client.call_tool(
                "call_tool",
                {"name": "gf_disease_dossier", "arguments": {"disease": "Marfan syndrome"}},
            )
        ).data
        assert dd["canonical"]["mondo_id"] == "MONDO:0007947"
        assert any(c["code"] == "disease_gene_set_disjoint" for c in dd["conflicts"])


@pytest.mark.asyncio
async def test_wal_swr_settings_and_data_version_header_propagation(tmp_path: Path) -> None:
    wal = tmp_path / "cache.sqlite3"
    settings = RouterSettings(
        _env_file=None,
        GF_CACHE_SQLITE_PATH=str(wal),
        GF_CACHE_STALE_TTL=3600,
    )
    server = build_server(settings, [])
    cache = server.tool_cache  # type: ignore[attr-defined]
    try:
        assert cache.stale_ttl == 3600
        assert cache._wal is not None
        assert wal.exists()

        # Verify HTTP response hook propagates X-GF-Data-Version directly into cache.set_backend_version
        transport = httpx2.MockTransport(
            lambda _req: httpx2.Response(
                200, json={"ok": True}, headers={"X-GF-Data-Version": "bundle-2026-12-03"}
            )
        )
        factory = _observe_http_errors(
            lambda **kw: httpx2.AsyncClient(transport=transport, **kw),
            "clinvar",
            on_data_version=cache.set_backend_version,
        )
        async with factory() as client:
            await client.get("http://clinvar.local/mcp")
        assert cache.get_backend_version("clinvar") == "bundle-2026-12-03"
    finally:
        cache.close()
