"""Deterministic composite Dossier tools for ``genefoundry-router``.

Provides three catalog-searchable router-native composite tools — ``gf_variant_dossier``,
``gf_gene_dossier``, and ``gf_disease_dossier`` — that resolve canonical IDs, fan out in
parallel across relevant federated backends over the pooled transport/cache pipeline,
apply MANE-first payload distillation when ``detail="summary"``, and return one
reconciled payload with explicit cross-source conflict flags and ``_meta.next_tools``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Annotated, Any, Literal

from fastmcp.server.context import Context
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import TextContent
from pydantic import Field

from genefoundry_router.build_drift import check_batch_drift
from genefoundry_router.next_tools import derive_next_tools
from genefoundry_router.payload_distill import DetailMode, distill_payload

DOSSIER_TOOL_NAMES: frozenset[str] = frozenset(
    {"gf_variant_dossier", "gf_gene_dossier", "gf_disease_dossier"}
)
DOSSIER_EXPANSIONS: dict[str, str] = {
    "gf_variant_dossier": (
        "variant dossier comprehensive variant summary reconcile VEP ClinVar gnomAD SpliceAI "
        "LitVar conflict check pathogenic frequency splicing annotation"
    ),
    "gf_gene_dossier": (
        "gene dossier comprehensive gene summary reconcile HGNC ClinGen GenCC gnomAD HPO GTEx "
        "gene validity dosage constraint phenotypes expression"
    ),
    "gf_disease_dossier": (
        "disease dossier comprehensive disease summary reconcile Mondo HPO Orphanet PanelApp "
        "ClinGen disease genes phenotypes cross-references"
    ),
}

_CANONICAL_VARIANT_RE = re.compile(
    r"^(?:chr)?([0-9]{1,2}|X|Y|M|MT)-([0-9]+)-([ACGT]+)-([ACGT]+)$", re.I
)
_SUBCALL_TIMEOUT_S = 35.0
_HIGH_AF_CONFLICT_THRESHOLD = 0.01  # ACMG BA1/BS1 stand-alone/strong benign frequency cue


def _unwrap(result: Any) -> tuple[bool, Any]:
    if isinstance(result, ToolResult):
        payload: Any = result.structured_content
        if (
            payload is None
            and len(result.content) == 1
            and isinstance(result.content[0], TextContent)
        ):
            try:
                payload = json.loads(result.content[0].text)
            except ValueError:
                payload = result.content[0].text
        is_err = bool(result.is_error) or (
            isinstance(payload, dict) and payload.get("success") is False
        )
        return (not is_err), payload
    is_err = isinstance(result, dict) and result.get("success") is False
    return (not is_err), result


def _as_dict(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        inner = val.get("result")
        if isinstance(inner, dict):
            return inner
        return val
    return {}


async def _call_if_present(
    ctx: Context,
    resolve_target: Any,
    name: str,
    arguments: dict[str, Any],
) -> tuple[str, bool, Any, str | None]:
    """Invoke ``name`` through the full router pipeline if mounted; return ``(name, ok, data, err)``."""
    try:
        target = await resolve_target(ctx, name)
        if target is None:
            return name, False, None, "tool_unavailable"
        res = await asyncio.wait_for(
            ctx.fastmcp.call_tool(name, arguments),
            timeout=_SUBCALL_TIMEOUT_S,
        )
        ok, payload = _unwrap(res)
        return name, ok, payload, None if ok else "backend_error"
    except TimeoutError:
        return name, False, None, "upstream_timeout"
    except Exception as exc:
        return name, False, None, type(exc).__name__


def _extract_gnomad_af(payload: Any) -> float | None:
    d = _as_dict(payload)
    for key in ("af", "allele_frequency", "popmax_af", "max_af"):
        val = d.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    for sub_key in ("joint", "exome", "genome", "frequencies", "overall"):
        sub = d.get(sub_key)
        if isinstance(sub, dict):
            for key in ("af", "allele_frequency"):
                val = sub.get(key)
                if isinstance(val, (int, float)):
                    return float(val)
    return None


def _extract_clinvar_sig(payload: Any) -> str:
    d = _as_dict(payload)
    for key in ("clinical_significance", "germline_classification", "classification"):
        val = d.get(key)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, dict):
            desc = val.get("description") or val.get("classification")
            if isinstance(desc, str) and desc:
                return desc
    return ""


def _variant_conflicts(
    sections: dict[str, Any],
    drift_warnings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = list(drift_warnings)
    clinsig = _extract_clinvar_sig(sections.get("clinvar"))
    clinsig_l = clinsig.lower()
    af = _extract_gnomad_af(sections.get("gnomad"))

    if "conflicting" in clinsig_l:
        conflicts.append(
            {
                "code": "clinvar_conflicting_interpretations",
                "severity": "warning",
                "message": f"ClinVar reports conflicting interpretations ({clinsig}).",
            }
        )
    if (
        ("pathogenic" in clinsig_l and "benign" not in clinsig_l and "conflicting" not in clinsig_l)
        and af is not None
        and af >= _HIGH_AF_CONFLICT_THRESHOLD
    ):
        conflicts.append(
            {
                "code": "clinvar_gnomad_frequency_discordance",
                "severity": "high",
                "message": (
                    f"ClinVar classification '{clinsig}' conflicts with elevated gnomAD "
                    f"allele frequency ({af:.4g} >= {_HIGH_AF_CONFLICT_THRESHOLD})."
                ),
            }
        )
    return conflicts


def _gene_conflicts(sections: dict[str, Any]) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    clingen_str = json.dumps(sections.get("clingen_validity") or {}, default=str).lower()
    gencc_str = json.dumps(sections.get("gencc") or {}, default=str).lower()
    if clingen_str != "{}" and gencc_str != "{}":
        clingen_strong = any(k in clingen_str for k in ("definitive", "strong"))
        gencc_weak = any(k in gencc_str for k in ("disputed", "refuted", "no known"))
        clingen_weak = any(k in clingen_str for k in ("disputed", "refuted"))
        gencc_strong = any(k in gencc_str for k in ("definitive", "strong"))
        if (clingen_strong and gencc_weak) or (clingen_weak and gencc_strong):
            conflicts.append(
                {
                    "code": "clingen_gencc_validity_discordance",
                    "severity": "warning",
                    "message": "ClinGen and GenCC contain discordant gene-disease validity tiers.",
                }
            )
    return conflicts


def _extract_gene_symbols(obj: Any) -> set[str]:
    found: set[str] = set()

    def _walk(node: Any, depth: int = 0) -> None:
        if depth > 5 or len(found) >= 200:
            return
        if isinstance(node, list):
            for item in node[:100]:
                _walk(item, depth + 1)
        elif isinstance(node, dict) and node.get("kind") != "untrusted_text":
            for key in ("gene_symbol", "symbol", "hgnc_symbol"):
                val = node.get(key)
                if isinstance(val, str) and 1 <= len(val) <= 24:
                    found.add(val.upper())
            for k, v in node.items():
                if k != "_meta" and isinstance(v, (dict, list)):
                    _walk(v, depth + 1)

    _walk(obj)
    return found


def _disease_conflicts(sections: dict[str, Any]) -> list[dict[str, Any]]:
    hpo_genes = _extract_gene_symbols(sections.get("hpo_genes"))
    orpha_genes = _extract_gene_symbols(sections.get("orphanet_genes"))
    if hpo_genes and orpha_genes:
        overlap = hpo_genes & orpha_genes
        if not overlap:
            return [
                {
                    "code": "disease_gene_set_disjoint",
                    "severity": "warning",
                    "message": (
                        f"HPO ({len(hpo_genes)} genes) and Orphanet ({len(orpha_genes)} genes) "
                        "returned disjoint gene sets; verify ontology xref alignment."
                    ),
                }
            ]
    return []


def _extract_canonical_variant(variant: str, resolved_payload: Any) -> str:
    m = _CANONICAL_VARIANT_RE.match(variant.strip())
    if m:
        chrom, pos, ref, alt = m.groups()
        return f"{chrom.upper()}-{pos}-{ref.upper()}-{alt.upper()}"
    d = _as_dict(resolved_payload)
    for key in ("variant_id", "canonical_variant_id"):
        val = d.get(key)
        if isinstance(val, str) and _CANONICAL_VARIANT_RE.match(val):
            return val
    results = d.get("results") or d.get("matches") or d.get("variants")
    if isinstance(results, list) and results and isinstance(results[0], dict):
        val = results[0].get("variant_id") or results[0].get("id")
        if isinstance(val, str) and _CANONICAL_VARIANT_RE.match(val):
            return val
    return variant.strip()


def _extract_gene_identity(gene: str, resolved_payload: Any) -> tuple[str, str | None, str | None]:
    d = _as_dict(resolved_payload)
    symbol = d.get("symbol") or d.get("approved_symbol") or gene.strip().upper()
    hgnc_id = d.get("hgnc_id")
    ensembl_id = d.get("ensembl_gene_id") or d.get("ensembl_id")
    if not isinstance(symbol, str) or not symbol:
        symbol = gene.strip().upper()
    return (
        symbol,
        hgnc_id if isinstance(hgnc_id, str) else None,
        ensembl_id if isinstance(ensembl_id, str) else None,
    )


def _extract_disease_identity(
    disease: str, resolved_payload: Any
) -> tuple[str | None, str | None, str | None]:
    d = _as_dict(resolved_payload)
    mondo_id = d.get("mondo_id") or d.get("id")
    if not isinstance(mondo_id, str):
        results = d.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            mondo_id = results[0].get("mondo_id") or results[0].get("id")
            d = results[0]
    omim_id = None
    orpha_id = None
    xrefs = d.get("xrefs") or d.get("cross_references") or []
    if isinstance(xrefs, list):
        for ref in xrefs:
            s = ref if isinstance(ref, str) else (ref.get("id") if isinstance(ref, dict) else "")
            if isinstance(s, str):
                if s.upper().startswith("OMIM:") and omim_id is None:
                    omim_id = s.upper()
                elif s.upper().startswith(("ORPHA:", "ORPHANET:")) and orpha_id is None:
                    orpha_id = s.upper()
    return (
        mondo_id if isinstance(mondo_id, str) else None,
        omim_id,
        orpha_id,
    )


def make_dossier_tools(
    resolve_target: Any,
    available_namespaces: Any,
    pinned_fn: Any,
) -> dict[str, Tool]:
    """Create the three deterministic composite dossier tools for the router catalog."""

    async def gf_variant_dossier(
        variant: Annotated[str, Field(description="Variant ID (chr-pos-ref-alt, HGVS, or rsID).")],
        assembly: Annotated[
            Literal["GRCh38", "GRCh37"], Field(description="Reference genome build.")
        ] = "GRCh38",
        detail: Annotated[
            DetailMode, Field(description="'summary' (MANE-first pruned) or 'full'.")
        ] = "summary",
        ctx: Context = None,  # type: ignore[assignment]
    ) -> dict[str, Any]:
        """Resolve a variant and fan out in parallel across VEP, gnomAD, ClinVar, SpliceAI, and LitVar with conflict checks."""
        started = time.perf_counter()
        raw = variant.strip()
        if not raw or len(raw) > 256:
            return {
                "success": False,
                "error_code": "invalid_input",
                "message": "variant must be a non-empty string (<= 256 characters).",
                "_meta": {"source": "genefoundry-router", "dossier": "variant"},
            }
        canonical = raw
        resolved_section: Any = None
        if not _CANONICAL_VARIANT_RE.match(raw):
            _, ok, res_payload, _ = await _call_if_present(
                ctx, resolve_target, "gnomad_resolve_variant_id", {"query": raw}
            )
            if ok and res_payload is not None:
                resolved_section = res_payload
                canonical = _extract_canonical_variant(raw, res_payload)

        mode_arg = "compact" if detail == "summary" else "full"
        calls: list[tuple[str, str, dict[str, Any]]] = [
            (
                "vep",
                "vep_annotate_variant",
                {"variant": canonical, "assembly": assembly, "response_mode": mode_arg},
            ),
            (
                "gnomad",
                "gnomad_get_variant_frequencies",
                {"variant_id": canonical, "response_mode": mode_arg},
            ),
            ("clinvar", "clinvar_get_variant", {"identifier": raw, "response_mode": mode_arg}),
            ("litvar", "litvar_get_variant_literature", {"variant_id": raw}),
        ]
        if _CANONICAL_VARIANT_RE.match(canonical):
            calls.append(
                (
                    "spliceai",
                    "spliceai_predict_splicing",
                    {"variant_id": canonical, "genome_build": assembly, "response_mode": mode_arg},
                )
            )

        outcomes = await asyncio.gather(
            *(_call_if_present(ctx, resolve_target, tool, args) for _, tool, args in calls)
        )
        sections: dict[str, Any] = {}
        missing: dict[str, str] = {}
        drift_inputs: list[tuple[str, dict[str, Any] | None, Any]] = []
        total_omitted = 0
        for (slot, tool, args), (_, ok, payload, err) in zip(calls, outcomes, strict=True):
            if ok and payload is not None:
                distilled, omitted = distill_payload(payload, detail=detail)
                sections[slot] = distilled
                total_omitted += omitted
                drift_inputs.append((tool, args, distilled))
            else:
                missing[slot] = err or "unavailable"

        drift = check_batch_drift(drift_inputs)
        conflicts = _variant_conflicts(sections, drift)
        ns = available_namespaces() if callable(available_namespaces) else available_namespaces
        pinned = pinned_fn() if callable(pinned_fn) else pinned_fn
        envelope: dict[str, Any] = {
            "success": bool(sections),
            "query": raw,
            "canonical_variant_id": canonical,
            "assembly": assembly,
            "detail": detail,
            "resolved": resolved_section,
            "sections": sections,
            "conflicts": conflicts,
            "missing_sources": missing,
            "_meta": {
                "source": "genefoundry-router",
                "dossier": "variant",
                "evidence_state": "found" if sections else "upstream_degraded",
                "omitted_transcripts": total_omitted,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        }
        next_hints = derive_next_tools(
            "gf_variant_dossier", envelope, available_namespaces=ns, pinned=pinned
        )
        if next_hints:
            envelope["_meta"]["next_tools"] = next_hints
        return envelope

    async def gf_gene_dossier(
        gene: Annotated[str, Field(description="Gene symbol, alias, HGNC ID, or Ensembl ID.")],
        detail: Annotated[
            DetailMode, Field(description="'summary' (compact) or 'full'.")
        ] = "summary",
        ctx: Context = None,  # type: ignore[assignment]
    ) -> dict[str, Any]:
        """Resolve a gene via HGNC and fan out in parallel across ClinGen, GenCC, gnomAD, HPO, and GTEx."""
        started = time.perf_counter()
        raw = gene.strip()
        if not raw or len(raw) > 128:
            return {
                "success": False,
                "error_code": "invalid_input",
                "message": "gene must be a non-empty string (<= 128 characters).",
                "_meta": {"source": "genefoundry-router", "dossier": "gene"},
            }
        _, ok_hgnc, hgnc_payload, err_hgnc = await _call_if_present(
            ctx, resolve_target, "hgnc_resolve_symbol", {"query": raw}
        )
        symbol, hgnc_id, ensembl_id = _extract_gene_identity(raw, hgnc_payload if ok_hgnc else None)
        mode_arg = "compact" if detail == "summary" else "full"

        calls: list[tuple[str, str, dict[str, Any]]] = [
            (
                "clingen_validity",
                "clingen_get_gene_validity",
                {"gene_symbol": symbol, "response_mode": mode_arg},
            ),
            (
                "clingen_dosage",
                "clingen_get_gene_dosage",
                {"gene_symbol": symbol, "response_mode": mode_arg},
            ),
            (
                "gencc",
                "gencc_get_gene_curations",
                {"gene_symbol": symbol, "response_mode": mode_arg},
            ),
            ("gnomad", "gnomad_get_gene_details", {"gene_symbol": symbol}),
            (
                "hpo",
                "hpo_get_phenotypes_for_gene",
                {"gene": symbol, "limit": 20, "response_mode": mode_arg},
            ),
        ]
        if ensembl_id:
            calls.append(
                (
                    "gtex",
                    "gtex_get_median_expression_levels",
                    {"gencode_id": [ensembl_id], "top_n": 10, "response_mode": mode_arg},
                )
            )

        outcomes = await asyncio.gather(
            *(_call_if_present(ctx, resolve_target, tool, args) for _, tool, args in calls)
        )
        sections: dict[str, Any] = {}
        missing: dict[str, str] = {}
        if ok_hgnc and hgnc_payload is not None:
            sections["hgnc"] = hgnc_payload
        else:
            missing["hgnc"] = err_hgnc or "unavailable"

        for (slot, _, _), (_, ok, payload, err) in zip(calls, outcomes, strict=True):
            if ok and payload is not None:
                distilled, _ = distill_payload(payload, detail=detail)
                sections[slot] = distilled
            else:
                missing[slot] = err or "unavailable"

        conflicts = _gene_conflicts(sections)
        ns = available_namespaces() if callable(available_namespaces) else available_namespaces
        pinned = pinned_fn() if callable(pinned_fn) else pinned_fn
        envelope: dict[str, Any] = {
            "success": bool(sections),
            "query": raw,
            "canonical": {"symbol": symbol, "hgnc_id": hgnc_id, "ensembl_gene_id": ensembl_id},
            "detail": detail,
            "sections": sections,
            "conflicts": conflicts,
            "missing_sources": missing,
            "_meta": {
                "source": "genefoundry-router",
                "dossier": "gene",
                "evidence_state": "found" if sections else "upstream_degraded",
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        }
        next_hints = derive_next_tools(
            "gf_gene_dossier", envelope, available_namespaces=ns, pinned=pinned
        )
        if next_hints:
            envelope["_meta"]["next_tools"] = next_hints
        return envelope

    async def gf_disease_dossier(
        disease: Annotated[str, Field(description="Disease name or CURIE (MONDO/OMIM/ORPHA).")],
        detail: Annotated[
            DetailMode, Field(description="'summary' (compact) or 'full'.")
        ] = "summary",
        ctx: Context = None,  # type: ignore[assignment]
    ) -> dict[str, Any]:
        """Resolve a disease via Mondo and fan out in parallel across HPO, Orphanet, ClinGen, and PanelApp."""
        started = time.perf_counter()
        raw = disease.strip()
        if not raw or len(raw) > 256:
            return {
                "success": False,
                "error_code": "invalid_input",
                "message": "disease must be a non-empty string (<= 256 characters).",
                "_meta": {"source": "genefoundry-router", "dossier": "disease"},
            }
        _, ok_m, mondo_payload, err_m = await _call_if_present(
            ctx, resolve_target, "mondo_resolve_disease", {"query": raw}
        )
        if not ok_m:
            _, ok_m, mondo_payload, err_m = await _call_if_present(
                ctx, resolve_target, "mondo_search_diseases", {"query": raw, "limit": 3}
            )
        mondo_id, omim_id, orpha_id = _extract_disease_identity(
            raw, mondo_payload if ok_m else None
        )
        mode_arg = "compact" if detail == "summary" else "full"
        hpo_target = omim_id or orpha_id or mondo_id or raw
        orpha_target = orpha_id or raw

        calls: list[tuple[str, str, dict[str, Any]]] = [
            (
                "hpo_genes",
                "hpo_get_genes_for_disease",
                {"disease_id": hpo_target, "limit": 30, "response_mode": mode_arg},
            ),
            (
                "orphanet_genes",
                "orphanet_get_disease_genes",
                {"term": orpha_target, "response_mode": mode_arg},
            ),
            (
                "orphanet_search",
                "orphanet_search_diseases",
                {"query": raw, "limit": 5, "response_mode": mode_arg},
            ),
            ("panelapp", "panelapp_search_panels", {"query": raw}),
        ]
        outcomes = await asyncio.gather(
            *(_call_if_present(ctx, resolve_target, tool, args) for _, tool, args in calls)
        )
        sections: dict[str, Any] = {}
        missing: dict[str, str] = {}
        if ok_m and mondo_payload is not None:
            sections["mondo"] = mondo_payload
        else:
            missing["mondo"] = err_m or "unavailable"

        for (slot, _, _), (_, ok, payload, err) in zip(calls, outcomes, strict=True):
            if ok and payload is not None:
                distilled, _ = distill_payload(payload, detail=detail)
                sections[slot] = distilled
            else:
                missing[slot] = err or "unavailable"

        conflicts = _disease_conflicts(sections)
        return {
            "success": bool(sections),
            "query": raw,
            "canonical": {"mondo_id": mondo_id, "omim_id": omim_id, "orpha_id": orpha_id},
            "detail": detail,
            "sections": sections,
            "conflicts": conflicts,
            "missing_sources": missing,
            "_meta": {
                "source": "genefoundry-router",
                "dossier": "disease",
                "evidence_state": "found" if sections else "upstream_degraded",
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        }

    return {
        "gf_variant_dossier": Tool.from_function(
            fn=gf_variant_dossier, name="gf_variant_dossier", output_schema=None
        ),
        "gf_gene_dossier": Tool.from_function(
            fn=gf_gene_dossier, name="gf_gene_dossier", output_schema=None
        ),
        "gf_disease_dossier": Tool.from_function(
            fn=gf_disease_dossier, name="gf_disease_dossier", output_schema=None
        ),
    }
