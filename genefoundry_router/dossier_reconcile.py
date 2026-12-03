"""Pure identity-extraction and cross-source reconciliation helpers for composite dossiers."""

from __future__ import annotations

import re
from typing import Any

CANONICAL_VARIANT_RE = re.compile(
    r"^(?:chr)?([0-9]{1,2}|X|Y|M|MT)-([0-9]+)-([ACGT]+)-([ACGT]+)$", re.I
)
_MONDO_CURIE_RE = re.compile(r"^MONDO:\d+$", re.I)
_OMIM_CURIE_RE = re.compile(r"^(?:OMIM|MIM):(\d+)$", re.I)
_ORPHA_CURIE_RE = re.compile(r"^(?:ORPHA|ORPHANET):(\d+)$", re.I)
_HPO_DISEASE_CURIE_RE = re.compile(r"^(?:OMIM|MIM|ORPHA|ORPHANET|DECIPHER):\d+$", re.I)
_HIGH_AF_CONFLICT_THRESHOLD = 0.01  # ACMG BA1/BS1 stand-alone/strong benign frequency cue
_STRONG_TIERS = ("definitive", "strong")
_WEAK_TIERS = ("disputed", "refuted", "no known")
_EXACT_XREF_PREDICATES = frozenset({"exactMatch", "equivalentTo", "skos:exactMatch"})


def unwrap_result_dict(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        inner = val.get("result")
        if isinstance(inner, dict):
            return inner
        return val
    return {}


def extract_gnomad_af(payload: Any) -> float | None:
    """Extract allele frequency from gnomAD responses (compact, minimal, or raw)."""
    d = unwrap_result_dict(payload)
    for key in ("af", "allele_frequency", "popmax_af", "max_af"):
        val = d.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    summary = d.get("summary")
    if isinstance(summary, dict):
        for key in ("overall_af", "max_pop_af", "af"):
            val = summary.get(key)
            if isinstance(val, (int, float)):
                return float(val)
        faf95 = summary.get("faf95")
        if isinstance(faf95, dict):
            for src in ("joint", "exome", "genome"):
                block = faf95.get(src)
                if isinstance(block, dict):
                    val = block.get("grpmax")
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


def extract_clinvar_sig(payload: Any) -> str:
    d = unwrap_result_dict(payload)
    for key in ("clinical_significance", "germline_classification", "classification"):
        val = d.get(key)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, dict):
            desc = val.get("description") or val.get("classification")
            if isinstance(desc, str) and desc:
                return desc
    return ""


def variant_conflicts(
    sections: dict[str, Any],
    drift_warnings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = list(drift_warnings)
    clinsig = extract_clinvar_sig(sections.get("clinvar"))
    clinsig_l = clinsig.lower()
    af = extract_gnomad_af(sections.get("gnomad"))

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


def _tier_of(label: Any) -> str | None:
    if not isinstance(label, str) or not label.strip():
        return None
    low = label.strip().lower()
    if any(low.startswith(k) or low == k for k in _STRONG_TIERS):
        return "strong"
    if any(low.startswith(k) or low == k for k in _WEAK_TIERS):
        return "weak"
    return None


def _extract_validity_assertions(payload: Any) -> list[tuple[str | None, str]]:
    """Extract ``(normalized_disease_id | None, 'strong'|'weak')`` assertions from ClinGen/GenCC."""
    d = unwrap_result_dict(payload)
    rows: list[Any] = []
    for list_key in ("records", "diseases", "results", "curations", "assertions"):
        candidate = d.get(list_key)
        if isinstance(candidate, list):
            rows.extend(candidate)
    if not rows and d:
        rows.append(d)

    out: list[tuple[str | None, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        disease_key: str | None = None
        for dk in ("mondo", "mondo_id", "disease_curie", "disease_id"):
            val = row.get(dk)
            if isinstance(val, str) and val.strip():
                disease_key = val.strip().upper()
                break
        for ck in (
            "classification",
            "strongest_classification",
            "min_classification",
            "classification_title",
            "validity_classification",
        ):
            tier = _tier_of(row.get(ck))
            if tier is not None:
                out.append((disease_key, tier))
        titles = row.get("classification_titles")
        if isinstance(titles, list):
            for t in titles:
                tier = _tier_of(t)
                if tier is not None:
                    out.append((disease_key, tier))
    return out


def gene_conflicts(sections: dict[str, Any]) -> list[dict[str, Any]]:
    cg = _extract_validity_assertions(sections.get("clingen_validity"))
    gc = _extract_validity_assertions(sections.get("gencc"))
    if not cg or not gc:
        return []

    cg_by_disease: dict[str, set[str]] = {}
    for did, tier in cg:
        if did is not None:
            cg_by_disease.setdefault(did, set()).add(tier)
    gc_by_disease: dict[str, set[str]] = {}
    for did, tier in gc:
        if did is not None:
            gc_by_disease.setdefault(did, set()).add(tier)

    discordant_diseases: list[str] = []
    if cg_by_disease and gc_by_disease:
        for did in sorted(set(cg_by_disease) & set(gc_by_disease)):
            c_tiers = cg_by_disease[did]
            g_tiers = gc_by_disease[did]
            if ("strong" in c_tiers and "weak" in g_tiers) or (
                "weak" in c_tiers and "strong" in g_tiers
            ):
                discordant_diseases.append(did)
        if not discordant_diseases:
            return []
        return [
            {
                "code": "clingen_gencc_validity_discordance",
                "severity": "warning",
                "diseases": discordant_diseases,
                "message": (
                    "ClinGen and GenCC contain discordant gene-disease validity tiers for "
                    f"{', '.join(discordant_diseases[:5])}."
                ),
            }
        ]

    # Summary-level records without disease IDs: compare overall classification tiers.
    cg_tiers = {tier for _, tier in cg}
    gc_tiers = {tier for _, tier in gc}
    if ("strong" in cg_tiers and "weak" in gc_tiers) or (
        "weak" in cg_tiers and "strong" in gc_tiers
    ):
        return [
            {
                "code": "clingen_gencc_validity_discordance",
                "severity": "warning",
                "message": "ClinGen and GenCC contain discordant gene-disease validity tiers.",
            }
        ]
    return []


def extract_gene_symbols(obj: Any) -> set[str]:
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


def disease_conflicts(sections: dict[str, Any]) -> list[dict[str, Any]]:
    hpo_genes = extract_gene_symbols(sections.get("hpo_genes"))
    orpha_genes = extract_gene_symbols(sections.get("orphanet_genes"))
    if hpo_genes and orpha_genes and not (hpo_genes & orpha_genes):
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


def extract_canonical_variant(variant: str, resolved_payload: Any) -> str:
    m = CANONICAL_VARIANT_RE.match(variant.strip())
    if m:
        chrom, pos, ref, alt = m.groups()
        return f"{chrom.upper()}-{pos}-{ref.upper()}-{alt.upper()}"
    d = unwrap_result_dict(resolved_payload)
    for key in ("variant_id", "canonical_variant_id"):
        val = d.get(key)
        if isinstance(val, str) and CANONICAL_VARIANT_RE.match(val):
            return val
    results = d.get("results") or d.get("matches") or d.get("variants")
    if isinstance(results, list) and results and isinstance(results[0], dict):
        val = results[0].get("variant_id") or results[0].get("id")
        if isinstance(val, str) and CANONICAL_VARIANT_RE.match(val):
            return val
    return variant.strip()


def extract_gene_identity(gene: str, resolved_payload: Any) -> tuple[str, str | None, str | None]:
    d = unwrap_result_dict(resolved_payload)
    symbol = d.get("symbol") or d.get("approved_symbol") or gene.strip().upper()
    hgnc_id = d.get("hgnc_id")
    ensembl_id = d.get("ensembl_gene_id") or d.get("ensembl_id")
    if not isinstance(ensembl_id, str):
        for sub_key in ("xrefs", "external_ids", "identifiers"):
            sub = d.get(sub_key)
            if isinstance(sub, dict):
                cand = sub.get("ensembl_gene_id") or sub.get("ensembl_id")
                if isinstance(cand, str) and cand:
                    ensembl_id = cand
                    break
    if not isinstance(symbol, str) or not symbol:
        symbol = gene.strip().upper()
    return (
        symbol,
        hgnc_id if isinstance(hgnc_id, str) else None,
        ensembl_id if isinstance(ensembl_id, str) else None,
    )


def _pick_grouped_xref(entries: Any) -> str | None:
    if not isinstance(entries, list) or not entries:
        return None
    fallback: str | None = None
    for entry in entries:
        if isinstance(entry, str) and entry.strip():
            fallback = fallback or entry.strip()
        elif isinstance(entry, dict):
            oid = entry.get("object_id") or entry.get("id")
            if not isinstance(oid, str) or not oid.strip():
                continue
            oid = oid.strip()
            pred = entry.get("predicate")
            preds = entry.get("predicates")
            if pred in _EXACT_XREF_PREDICATES or (
                isinstance(preds, list) and any(p in _EXACT_XREF_PREDICATES for p in preds)
            ):
                return oid
            if fallback is None:
                fallback = oid
    return fallback


def _normalize_orpha(raw: str) -> str:
    m = _ORPHA_CURIE_RE.match(raw.strip())
    return f"ORPHA:{m.group(1)}" if m else raw.strip().upper()


def _normalize_omim(raw: str) -> str:
    m = _OMIM_CURIE_RE.match(raw.strip())
    return f"OMIM:{m.group(1)}" if m else raw.strip().upper()


def is_hpo_disease_curie(value: str | None) -> bool:
    return isinstance(value, str) and bool(_HPO_DISEASE_CURIE_RE.match(value.strip()))


def extract_disease_identity(
    disease: str, resolved_payload: Any
) -> tuple[str | None, str | None, str | None]:
    raw = disease.strip()
    mondo_id: str | None = raw.upper() if _MONDO_CURIE_RE.match(raw) else None
    omim_id: str | None = _normalize_omim(raw) if _OMIM_CURIE_RE.match(raw) else None
    orpha_id: str | None = _normalize_orpha(raw) if _ORPHA_CURIE_RE.match(raw) else None

    d = unwrap_result_dict(resolved_payload)
    cand_mondo = d.get("mondo_id") or d.get("id")
    if not isinstance(cand_mondo, str):
        results = d.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            cand_mondo = results[0].get("mondo_id") or results[0].get("id")
            d = results[0]
    if isinstance(cand_mondo, str) and cand_mondo.strip():
        mondo_id = cand_mondo.strip().upper()

    xrefs = d.get("xrefs") or d.get("cross_references")
    if isinstance(xrefs, dict):
        # Real mondo_get_disease format: {"OMIM": [{"object_id": "OMIM:154700", ...}], ...}
        if omim_id is None:
            for k in ("OMIM", "MIM", "omim"):
                picked = _pick_grouped_xref(xrefs.get(k))
                if picked:
                    omim_id = _normalize_omim(picked)
                    break
        if orpha_id is None:
            for k in ("ORPHA", "Orphanet", "ORPHANET", "orpha"):
                picked = _pick_grouped_xref(xrefs.get(k))
                if picked:
                    orpha_id = _normalize_orpha(picked)
                    break
    elif isinstance(xrefs, list):
        for ref in xrefs:
            s = (
                ref
                if isinstance(ref, str)
                else ((ref.get("object_id") or ref.get("id")) if isinstance(ref, dict) else "")
            )
            if isinstance(s, str):
                if _OMIM_CURIE_RE.match(s.strip()) and omim_id is None:
                    omim_id = _normalize_omim(s)
                elif _ORPHA_CURIE_RE.match(s.strip()) and orpha_id is None:
                    orpha_id = _normalize_orpha(s)

    return mondo_id, omim_id, orpha_id
