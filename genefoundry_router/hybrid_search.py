"""Zero-network offline hybrid semantic/concept + character n-gram TF-IDF index with RRF.

Complements exact-stem BM25 in ``CompactBM25SearchTransform`` with a second offline dense-like
vector channel built from character 3-4-grams and general biomedical concept clusters, fused
via Reciprocal Rank Fusion (RRF). Runs in <1 ms per query on a 1-CPU container with zero
third-party dependencies and zero external network calls.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence

_WORD_RE = re.compile(r"[a-z0-9]+")

# General biomedical concept clusters (domain vocabulary only, never backend brand names).
_CONCEPTS: dict[str, frozenset[str]] = {
    "c_freq": frozenset(
        {
            "frequency",
            "allele",
            "af",
            "population",
            "carrier",
            "rare",
            "common",
            "healthy",
            "cohort",
            "prevalence",
            "maf",
        }
    ),
    "c_splice": frozenset(
        {
            "splice",
            "splicing",
            "intron",
            "exon",
            "donor",
            "acceptor",
            "cryptic",
            "branchpoint",
            "junction",
        }
    ),
    "c_clinvar": frozenset(
        {
            "pathogenic",
            "benign",
            "vus",
            "significance",
            "classification",
            "interpretation",
            "assertion",
            "acmg",
            "vcv",
            "rcv",
        }
    ),
    "c_pvs1": frozenset(
        {"pvs1", "lof", "plof", "truncating", "nonsense", "frameshift", "nmd", "loss", "function"}
    ),
    "c_vep": frozenset(
        {
            "consequence",
            "ensembl",
            "annotate",
            "annotation",
            "cadd",
            "revel",
            "alphamissense",
            "sift",
            "polyphen",
            "mane",
            "hgvs",
            "recode",
            "liftover",
        }
    ),
    "c_nomen": frozenset(
        {
            "symbol",
            "alias",
            "nomenclature",
            "ensembl",
            "ncbi",
            "entrez",
            "xref",
            "cross",
            "reference",
            "identifier",
            "id",
            "map",
        }
    ),
    "c_disease": frozenset(
        {"disease", "omim", "orpha", "syndrome", "disorder", "ontology", "icd", "curie", "rare"}
    ),
    "c_pheno": frozenset(
        {
            "phenotype",
            "symptom",
            "feature",
            "clinical",
            "sign",
            "manifestation",
            "prioritize",
            "rank",
        }
    ),
    "c_curate": frozenset(
        {
            "validity",
            "curate",
            "curation",
            "actionability",
            "actionable",
            "dosage",
            "haploinsufficiency",
            "triplosensitivity",
            "panel",
        }
    ),
    "c_expr": frozenset({"expression", "tissue", "tpm", "rna", "transcriptome", "organ", "median"}),
    "c_protein": frozenset(
        {
            "protein",
            "domain",
            "motif",
            "active",
            "site",
            "structure",
            "isoform",
            "sequence",
            "tolerance",
            "missense",
        }
    ),
    "c_ppi": frozenset({"interaction", "partner", "network", "ppi", "pathway", "complex"}),
    "c_lit": frozenset(
        {
            "literature",
            "pubmed",
            "pmid",
            "paper",
            "article",
            "citation",
            "ground",
            "evidence",
            "publication",
        }
    ),
    "c_cancer": frozenset(
        {
            "cancer",
            "somatic",
            "tumor",
            "tumour",
            "oncogenic",
            "hotspot",
            "therapy",
            "fda",
            "biomarker",
            "driver",
        }
    ),
    "c_pgx": frozenset(
        {
            "pharmacogenomics",
            "pgx",
            "cpic",
            "pharmgkb",
            "drug",
            "dosing",
            "guideline",
            "metabolism",
            "diplotype",
            "star",
        }
    ),
    "c_mouse": frozenset({"mouse", "knockout", "model", "ortholog", "mammalian"}),
    "c_mtdna": frozenset({"mitochondrial", "mtdna", "heteroplasmy", "haplogroup", "rcrs"}),
    "c_prs": frozenset({"polygenic", "prs", "pgs", "gwas", "risk", "score", "trait"}),
    "c_assay": frozenset({"mave", "functional", "assay", "dms", "mutagenesis", "saturation"}),
    "c_str": frozenset({"repeat", "tandem", "str", "expansion", "motif", "locus"}),
    "c_target": frozenset({"target", "tractability", "druggability", "drug", "indication"}),
    "c_dossier": frozenset(
        {"dossier", "summary", "profile", "reconcile", "composite", "comprehensive", "overview"}
    ),
}

# Precomputed inverted word -> concept tuple for O(1) per-token lookup.
_WORD_TO_CONCEPTS: dict[str, tuple[str, ...]] = {}
for _cname, _vocab in _CONCEPTS.items():
    for _w in _vocab:
        _WORD_TO_CONCEPTS[_w] = (*_WORD_TO_CONCEPTS.get(_w, ()), _cname)


def _featurize(text: str) -> Counter[str]:
    counts: Counter[str] = Counter()
    for word in _WORD_RE.findall(text.lower()):
        if len(word) >= 3:
            counts[f"w:{word}"] += 1
            padded = f"<{word}>"
            for n in (3, 4):
                for i in range(len(padded) - n + 1):
                    counts[padded[i : i + n]] += 1
        concepts = _WORD_TO_CONCEPTS.get(word)
        if concepts:
            for concept in concepts:
                counts[concept] += 2
    return counts


class HybridConceptIndex:
    """Offline TF-IDF cosine retriever over character 3-4-grams and biomedical concepts."""

    def __init__(self, documents: Sequence[str]) -> None:
        n = len(documents)
        df: Counter[str] = Counter()
        tfs = [_featurize(doc) for doc in documents]
        for tf in tfs:
            for term in tf:
                df[term] += 1
        self._idf: dict[str, float] = {
            term: math.log((n + 1) / (freq + 1)) + 1.0 for term, freq in df.items()
        }
        self._vecs: list[dict[str, float]] = []
        self._norms: list[float] = []
        for tf in tfs:
            vec = {term: (1.0 + math.log(cnt)) * self._idf[term] for term, cnt in tf.items()}
            norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
            self._vecs.append(vec)
            self._norms.append(norm)

    def query(self, text: str, limit: int) -> list[int]:
        if not self._vecs or limit <= 0:
            return []
        qtf = _featurize(text)
        qvec = {
            term: (1.0 + math.log(cnt)) * self._idf[term]
            for term, cnt in qtf.items()
            if term in self._idf
        }
        if not qvec:
            return []
        qnorm = math.sqrt(sum(v * v for v in qvec.values())) or 1.0
        scored: list[tuple[float, int]] = []
        for idx, (dvec, dnorm) in enumerate(zip(self._vecs, self._norms, strict=True)):
            dot = sum(qv * dvec[term] for term, qv in qvec.items() if term in dvec)
            if dot > 0.0:
                scored.append((dot / (qnorm * dnorm), idx))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [idx for _, idx in scored[:limit]]


def rrf_fuse(
    bm25_indices: Sequence[int],
    hybrid_indices: Sequence[int],
    limit: int,
    *,
    hybrid_weight: float = 0.4,
    k: float = 60.0,
) -> list[int]:
    """Reciprocal Rank Fusion over BM25 and offline concept/ngram rankings."""
    if not hybrid_indices or hybrid_weight <= 0.0:
        return list(bm25_indices[:limit])
    scores: dict[int, float] = {}
    for rank, idx in enumerate(bm25_indices, 1):
        scores[idx] = scores.get(idx, 0.0) + 1.0 / (k + rank)
    for rank, idx in enumerate(hybrid_indices, 1):
        scores[idx] = scores.get(idx, 0.0) + hybrid_weight / (k + rank)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return [idx for idx, _ in ranked[:limit]]
