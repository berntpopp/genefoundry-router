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
import time
from typing import Annotated, Any, Literal

from fastmcp.server.context import Context
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field

from genefoundry_router.build_drift import check_batch_drift
from genefoundry_router.dossier_reconcile import (
    CANONICAL_VARIANT_RE,
    disease_conflicts,
    extract_canonical_variant,
    extract_disease_identity,
    extract_gene_identity,
    gene_conflicts,
    is_hpo_disease_curie,
    variant_conflicts,
)
from genefoundry_router.next_tools import derive_next_tools
from genefoundry_router.payload_distill import (
    DetailMode,
    distill_payload,
    reset_detail_override,
    set_detail_override,
)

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

_SUBCALL_TIMEOUT_S = 35.0
_DOSSIER_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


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
        # Subcalls run un-pruned so the dossier owns distillation and omitted_transcripts accounting
        # even when the caller also sent ``X-GF-Detail: summary``.
        detail_token = set_detail_override("full")
        try:
            canonical = extract_canonical_variant(raw, None)
            resolved_section: Any = None
            gnomad_build_args: dict[str, Any] = (
                {"dataset": "gnomad_r2_1"} if assembly == "GRCh37" else {}
            )
            if not CANONICAL_VARIANT_RE.match(raw):
                _, ok, res_payload, _ = await _call_if_present(
                    ctx,
                    resolve_target,
                    "gnomad_resolve_variant_id",
                    {"query": raw, **gnomad_build_args},
                )
                if ok and res_payload is not None:
                    resolved_section = res_payload
                    canonical = extract_canonical_variant(raw, res_payload)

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
                    {"variant_id": canonical, "response_mode": mode_arg, **gnomad_build_args},
                ),
                ("clinvar", "clinvar_get_variant", {"identifier": raw, "response_mode": mode_arg}),
                ("litvar", "litvar_get_variant_literature", {"variant_id": raw}),
            ]
            if CANONICAL_VARIANT_RE.match(canonical):
                calls.append(
                    (
                        "spliceai",
                        "spliceai_predict_splicing",
                        {
                            "variant_id": canonical,
                            "genome_build": assembly,
                            "response_mode": mode_arg,
                        },
                    )
                )

            outcomes = await asyncio.gather(
                *(_call_if_present(ctx, resolve_target, tool, args) for _, tool, args in calls)
            )
        finally:
            reset_detail_override(detail_token)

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
        conflicts = variant_conflicts(sections, drift)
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
            "gf_variant_dossier",
            envelope,
            available_namespaces=ns,
            pinned=pinned,
            arguments={"assembly": assembly},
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
        mode_arg = "compact" if detail == "summary" else "full"
        detail_token = set_detail_override("full")
        try:
            # Prefer hgnc_get_gene (returns ensembl_gene_id alongside symbol/hgnc_id);
            # fall back to hgnc_resolve_symbol when only the resolver is mounted.
            _, ok_hgnc, hgnc_payload, err_hgnc = await _call_if_present(
                ctx, resolve_target, "hgnc_get_gene", {"query": raw, "response_mode": mode_arg}
            )
            if not ok_hgnc:
                _, ok_hgnc, hgnc_payload, err_hgnc = await _call_if_present(
                    ctx, resolve_target, "hgnc_resolve_symbol", {"query": raw}
                )
            symbol, hgnc_id, ensembl_id = extract_gene_identity(
                raw, hgnc_payload if ok_hgnc else None
            )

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
                (
                    "gnomad",
                    "gnomad_get_gene_details",
                    {"gene": symbol, "response_mode": mode_arg},
                ),
                (
                    "hpo",
                    "hpo_get_phenotypes_for_gene",
                    {"gene": symbol, "limit": 20, "response_mode": mode_arg},
                ),
                (
                    "gtex",
                    "gtex_get_median_expression_levels",
                    {"gencode_id": [ensembl_id or symbol], "top_n": 10, "response_mode": mode_arg},
                ),
            ]
            outcomes = await asyncio.gather(
                *(_call_if_present(ctx, resolve_target, tool, args) for _, tool, args in calls)
            )
        finally:
            reset_detail_override(detail_token)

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

        conflicts = gene_conflicts(sections)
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
        mode_arg = "compact" if detail == "summary" else "full"
        detail_token = set_detail_override("full")
        try:
            # Prefer mondo_get_disease (returns grouped OMIM/ORPHA xrefs + causal_genes);
            # fall back to mondo_resolve_disease / mondo_search_diseases when unavailable.
            _, ok_m, mondo_payload, err_m = await _call_if_present(
                ctx, resolve_target, "mondo_get_disease", {"term": raw, "response_mode": mode_arg}
            )
            used_get_disease = ok_m
            if not ok_m:
                _, ok_m, mondo_payload, err_m = await _call_if_present(
                    ctx, resolve_target, "mondo_resolve_disease", {"query": raw}
                )
            if not ok_m:
                _, ok_m, mondo_payload, err_m = await _call_if_present(
                    ctx, resolve_target, "mondo_search_diseases", {"query": raw, "limit": 3}
                )
            mondo_id, omim_id, orpha_id = extract_disease_identity(
                raw, mondo_payload if ok_m else None
            )
            # If resolve/search returned a MONDO ID without xrefs, fetch the full record once.
            if ok_m and not used_get_disease and mondo_id and omim_id is None and orpha_id is None:
                _, ok_full, full_payload, _ = await _call_if_present(
                    ctx,
                    resolve_target,
                    "mondo_get_disease",
                    {"term": mondo_id, "response_mode": mode_arg},
                )
                if ok_full and full_payload is not None:
                    mondo_payload = full_payload
                    mondo_id, omim_id, orpha_id = extract_disease_identity(raw, full_payload)

            hpo_target = omim_id or orpha_id or (raw if is_hpo_disease_curie(raw) else None)
            orpha_target = orpha_id or raw
            clingen_args: dict[str, Any] = (
                {"mondo": mondo_id, "response_mode": mode_arg}
                if mondo_id
                else {"disease": raw, "response_mode": mode_arg}
            )

            calls: list[tuple[str, str, dict[str, Any]]] = []
            missing: dict[str, str] = {}
            if hpo_target is not None:
                calls.append(
                    (
                        "hpo_genes",
                        "hpo_get_genes_for_disease",
                        {"disease_id": hpo_target, "limit": 30, "response_mode": mode_arg},
                    )
                )
            else:
                missing["hpo_genes"] = "no_hpo_disease_curie"
            calls.extend(
                [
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
                    ("clingen_validity", "clingen_search_validity", clingen_args),
                    ("panelapp", "panelapp_search_panels", {"query": raw}),
                ]
            )
            outcomes = await asyncio.gather(
                *(_call_if_present(ctx, resolve_target, tool, args) for _, tool, args in calls)
            )
        finally:
            reset_detail_override(detail_token)

        sections: dict[str, Any] = {}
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

        conflicts = disease_conflicts(sections)
        ns = available_namespaces() if callable(available_namespaces) else available_namespaces
        pinned = pinned_fn() if callable(pinned_fn) else pinned_fn
        envelope: dict[str, Any] = {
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
        next_hints = derive_next_tools(
            "gf_disease_dossier", envelope, available_namespaces=ns, pinned=pinned
        )
        if next_hints:
            envelope["_meta"]["next_tools"] = next_hints
        return envelope

    return {
        "gf_variant_dossier": Tool.from_function(
            fn=gf_variant_dossier,
            name="gf_variant_dossier",
            output_schema=None,
            annotations=_DOSSIER_ANNOTATIONS,
        ),
        "gf_gene_dossier": Tool.from_function(
            fn=gf_gene_dossier,
            name="gf_gene_dossier",
            output_schema=None,
            annotations=_DOSSIER_ANNOTATIONS,
        ),
        "gf_disease_dossier": Tool.from_function(
            fn=gf_disease_dossier,
            name="gf_disease_dossier",
            output_schema=None,
            annotations=_DOSSIER_ANNOTATIONS,
        ),
    }
