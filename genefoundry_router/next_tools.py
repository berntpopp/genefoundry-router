"""Deterministic context-driven next-step affordances (``_meta.next_tools``).

Inspects federated tool responses with zero LLM/network overhead and attaches up to four
high-signal follow-up tool suggestions under ``_meta.next_tools`` (e.g. splice prediction
on intronic/splice-region/VUS hits, AutoPVS1 + ClinGen dosage on pLoF variants, MetaDome +
MaveDB on missense variants, GenCC/PanelApp when ClinGen has no curation).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

_SYNTHETIC = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})
_MAX_NEXT_TOOLS = 4

_LOF_TERMS = frozenset(
    {
        "stop_gained",
        "frameshift_variant",
        "splice_donor_variant",
        "splice_acceptor_variant",
        "start_lost",
        "transcript_ablation",
    }
)
_SPLICE_TERMS = frozenset(
    {
        "splice_region_variant",
        "splice_donor_variant",
        "splice_acceptor_variant",
        "splice_donor_5th_base_variant",
        "splice_donor_region_variant",
        "splice_polypyrimidine_tract_variant",
        "intron_variant",
        "synonymous_variant",
    }
)
_MISSENSE_TERMS = frozenset({"missense_variant", "inframe_insertion", "inframe_deletion"})
_VUS_MARKERS = ("uncertain", "vus", "conflicting")
_BUILD_KEYS = ("genome_build", "assembly", "reference_genome", "dataset")
_GRCH37 = frozenset({"grch37", "hg19", "gnomad_r2_1"})


def _builds(node: Mapping[str, Any]) -> set[str]:
    """Genome builds a dict states: ``GRCh37`` or anything else as ``GRCh38``."""
    values = [v.lower() for k in _BUILD_KEYS if isinstance(v := node.get(k), str) and v]
    return {"GRCh37" if v in _GRCH37 else "GRCh38" for v in values}


def _extract_signals(payload: Any) -> dict[str, Any]:
    """Walk a structured payload (skipping ``untrusted_text``) for variant/gene/clinical cues."""
    signals: dict[str, Any] = {
        "consequences": set(),
        "clinsig": [],
        "gene": None,
        "variant_id": None,
        "somatic": False,
        "builds": set(),
    }

    def _walk(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, list):
            for item in node[:20]:
                _walk(item, depth + 1)
            return
        if not isinstance(node, dict) or node.get("kind") == "untrusted_text":
            return

        signals["builds"] |= _builds(node)
        for k in ("most_severe_consequence", "major_consequence", "consequence"):
            v = node.get(k)
            if isinstance(v, str) and v:
                signals["consequences"].add(v.lower())
        terms = node.get("consequence_terms")
        if isinstance(terms, list):
            for t in terms:
                if isinstance(t, str) and t:
                    signals["consequences"].add(t.lower())

        for k in ("clinical_significance", "germline_classification", "classification", "clinsig"):
            v = node.get(k)
            if isinstance(v, str) and v:
                signals["clinsig"].append(v.lower())
            elif isinstance(v, dict):
                desc = v.get("description") or v.get("classification")
                if isinstance(desc, str) and desc:
                    signals["clinsig"].append(desc.lower())

        if signals["gene"] is None:
            for k in ("gene_symbol", "symbol", "gene"):
                v = node.get(k)
                if isinstance(v, str) and 1 <= len(v) <= 24 and v.isascii():
                    signals["gene"] = v
                    break

        if signals["variant_id"] is None:
            for k in ("variant_id", "canonical_variant_id"):
                v = node.get(k)
                if isinstance(v, str) and "-" in v and len(v) <= 80:
                    signals["variant_id"] = v
                    break

        if node.get("somatic_clinical_impact") or node.get("oncogenicity"):
            signals["somatic"] = True

        for k, v in node.items():
            if k != "_meta" and isinstance(v, (dict, list)):
                _walk(v, depth + 1)

    _walk(payload)
    return signals


def _format_step(
    tool: str,
    why: str,
    arguments: dict[str, Any],
    pinned: Collection[str],
) -> dict[str, Any]:
    call = (
        {"tool": tool, "arguments": arguments}
        if tool in pinned
        else {"tool": "call_tool", "arguments": {"name": tool, "arguments": arguments}}
    )
    return {"tool": tool, "why": why, "call": call}


def derive_next_tools(
    tool_name: str,
    payload: dict[str, Any],
    *,
    available_namespaces: Collection[str],
    pinned: Collection[str] = (),
    arguments: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Derive up to 4 deterministic follow-up tool hints from ``payload``.

    A hint keeps the genome build of the call (its ``arguments``, else the payload):
    GRCh37 coordinates evaluated as GRCh38 are a different variant."""
    ns_set = set(available_namespaces)
    current_ns = tool_name.split("_", 1)[0]
    sig = _extract_signals(payload)
    consequences: set[str] = sig["consequences"]
    clinsig_text = " ".join(sig["clinsig"])
    gene: str | None = sig["gene"]
    variant_id: str | None = sig["variant_id"]

    is_grch37 = (_builds(arguments or {}) or sig["builds"]) == {"GRCh37"}

    is_vus = any(m in clinsig_text for m in _VUS_MARKERS)
    is_lof = bool(consequences & _LOF_TERMS)
    is_splice = bool(consequences & _SPLICE_TERMS)
    is_missense = bool(consequences & _MISSENSE_TERMS)

    suggestions: list[dict[str, Any]] = []
    seen: set[str] = {tool_name}

    def _add(tool: str, why: str, arguments: dict[str, Any]) -> None:
        if len(suggestions) >= _MAX_NEXT_TOOLS or tool in seen:
            return
        target_ns = tool.split("_", 1)[0]
        if target_ns not in ns_set:
            return
        seen.add(tool)
        suggestions.append(_format_step(tool, why, arguments, pinned))

    if is_lof:
        if variant_id:
            _add(
                "autopvs1_get_variant_pvs1_data",
                "Loss-of-function consequence detected; evaluate ACMG PVS1 strength.",
                {"genome_build": "hg19" if is_grch37 else "hg38", "variant_id": variant_id},
            )
        if gene:
            _add(
                "clingen_get_gene_dosage",
                "Check ClinGen haploinsufficiency / dosage sensitivity for LoF mechanism.",
                {"gene_symbol": gene},
            )

    if (is_splice or is_vus) and variant_id and current_ns != "spliceai":
        _add(
            "spliceai_predict_splicing",
            "Check cryptic or canonical splicing impact (SpliceAI delta scores).",
            {"variant_id": variant_id, **({"genome_build": "GRCh37"} if is_grch37 else {})},
        )

    if (is_missense or is_vus) and gene:
        _add(
            "mavedb_search_score_sets",
            "Search MaveDB multiplexed functional assays (ACMG PS3/BS3 evidence).",
            {"targets": [gene]},
        )
        _add(
            "metadome_resolve_transcript",
            "Locate transcript for MetaDome regional missense tolerance (PM1).",
            {"query": gene},
        )

    if is_vus and variant_id and current_ns != "litvar":
        _add(
            "litvar_get_variant_literature",
            "Search LitVar2 for published case/functional reports on this VUS.",
            {"variant_id": variant_id},
        )

    if sig["somatic"] and gene:
        _add(
            "civic_get_gene",
            "Somatic annotation present; query CIViC AMP/ASCO/CAP clinical evidence.",
            {"gene": gene},
        )

    # Empty ClinGen gene validity -> check sibling curations (GenCC / PanelApp)
    raw_meta = payload.get("_meta")
    evidence_state = raw_meta.get("evidence_state") if isinstance(raw_meta, dict) else None
    if current_ns == "clingen" and evidence_state == "absent_confirmed" and gene:
        _add(
            "gencc_get_gene_curations",
            "No ClinGen curation found; check GenCC multi-submitter gene-disease validity.",
            {"gene_symbol": gene},
        )
        _add(
            "panelapp_search_panels",
            "Check Genomics England / Australia PanelApp diagnostic gene panels.",
            {"query": gene},
        )

    return suggestions


def stamp_next_tools(
    result: Any,
    tool_name: str,
    *,
    available_namespaces: Collection[str],
    pinned: Collection[str] = (),
    arguments: Mapping[str, Any] | None = None,
) -> Any:
    """Attach ``_meta.next_tools`` to ``result`` when deterministic rules fire."""
    if isinstance(result, ToolResult) and isinstance(result.structured_content, dict):
        sc = result.structured_content
        if not isinstance(sc.get("_meta"), dict) or "next_tools" in sc["_meta"]:
            return result
        hints = derive_next_tools(
            tool_name,
            sc,
            available_namespaces=available_namespaces,
            pinned=pinned,
            arguments=arguments,
        )
        if not hints:
            return result
        sc_copy = dict(sc)
        sc_copy["_meta"] = {**sc_copy["_meta"], "next_tools": hints}
        blocks = list(result.content)
        if (
            len(blocks) == 1
            and isinstance(blocks[0], TextContent)
            and blocks[0].text.lstrip().startswith("{")
        ):
            try:
                parsed = json.loads(blocks[0].text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("_meta"), dict):
                parsed["_meta"]["next_tools"] = hints
                blocks[0] = TextContent.model_construct(
                    type="text",
                    text=json.dumps(parsed, separators=(",", ":"), ensure_ascii=False),
                    annotations=blocks[0].annotations,
                    meta=blocks[0].meta,
                )
        return result.model_copy(update={"structured_content": sc_copy, "content": blocks})
    return result


class NextToolsMiddleware(Middleware):
    """Attach deterministic ``_meta.next_tools`` affordances to federated tool responses."""

    def __init__(
        self,
        namespaces: Collection[str],
        pinned: Collection[str] | Callable[[], Collection[str]] = (),
    ) -> None:
        self._namespaces = frozenset(namespaces)
        self._pinned = pinned if callable(pinned) else frozenset(pinned)

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        name = getattr(context.message, "name", "") or ""
        result = await call_next(context)
        if name in _SYNTHETIC:
            return result
        pinned = self._pinned() if callable(self._pinned) else self._pinned
        arguments = getattr(context.message, "arguments", None)
        return stamp_next_tools(
            result,
            name,
            available_namespaces=self._namespaces,
            pinned=pinned,
            arguments=arguments if isinstance(arguments, Mapping) else None,
        )
