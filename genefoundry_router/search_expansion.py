"""Offline document expansion for the BM25 tool index.

BM25 only matches words a tool's own text already contains, so a lay request ("is this
change seen in healthy people?"), a paraphrase, or a non-English query misses the right
tool even when its description is accurate. Document expansion closes that gap offline: an
LLM writes realistic user requests and search keywords per tool ONCE
(``scripts/gen_tool_expansions.py``), and the router folds that text into each tool's index
document. Nothing runs at query time, so the 1-CPU container keeps its sub-millisecond
search. On the held-out discoverability set it lifts hit@5 from 0.68 to 0.94.

The expansion text is index-only: it is never serialized into a ``search_tools`` hit, so a
generated phrase can never reach a model as tool documentation.

File format (``genefoundry_router/data/tool-expansions.json``)::

    {"version": 1,
     "generator": {...provenance...},
     "tools": {"<namespace>_<tool>": {"source_sha256": "<catalog_entry_sha256>",
                                     "queries": [...], "keywords": [...],
                                     "manual_keywords": [...]}}}  # optional

``source_sha256`` fingerprints the catalog entry the expansion was generated from, so a
guard test can flag entries that went stale after a backend rewrote its tool.

``manual_keywords`` is the hand-curated overlay: the generator never writes it but carries it
over when it regenerates a stale entry, and the loader puts it ahead of the generated keywords
(so the per-field cap never drops it). Use it for general domain vocabulary only — never for
benchmark question wording.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any

from fastmcp.tools.base import Tool

BUILTIN = "builtin"
BUILTIN_RESOURCE = "tool-expansions.json"
FORMAT_VERSION = 1
# Bounds keep one tool's expansion from swamping BM25 length normalisation (and bound the
# index size if a regenerated file is ever malformed or adversarial).
MAX_ITEMS_PER_FIELD = 40
MAX_ITEM_CHARS = 200
_FIELDS = ("queries", "keywords")
MANUAL_FIELD = "manual_keywords"
_SPACE_RE = re.compile(r"\s+")


def catalog_entry_sha256(name: str, description: str, params: Mapping[str, str]) -> str:
    """Stable fingerprint of the catalog fields an expansion was generated from."""
    canon = json.dumps(
        {"name": name, "description": description, "params": dict(sorted(params.items()))},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _clean(item: str) -> str:
    """Replace control/format code points (NUL, bidi overrides, …) with spaces."""
    if item.isascii() and item.isprintable():
        return _SPACE_RE.sub(" ", item).strip()[:MAX_ITEM_CHARS]
    chars = (" " if unicodedata.category(ch)[0] == "C" else ch for ch in item)
    return _SPACE_RE.sub(" ", "".join(chars)).strip()[:MAX_ITEM_CHARS]


def _validate(raw: Any, origin: str) -> dict[str, dict[str, list[str]]]:
    if not isinstance(raw, dict) or raw.get("version") != FORMAT_VERSION:
        raise ValueError(f"{origin}: expected an object with version {FORMAT_VERSION}")
    tools = raw.get("tools")
    if not isinstance(tools, dict):
        raise ValueError(f"{origin}: 'tools' must be an object keyed by tool name")
    out: dict[str, dict[str, list[str]]] = {}
    for name, entry in tools.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise ValueError(f"{origin}: entry {name!r} must be an object")
        fields: dict[str, list[str]] = {}
        for field in (*_FIELDS, MANUAL_FIELD):
            items = entry.get(field, [])
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                raise ValueError(f"{origin}: {name}.{field} must be a list of strings")
            fields[field] = items
        fields["keywords"] = fields.pop(MANUAL_FIELD) + fields["keywords"]
        out[name] = fields
    return out


def load_expansion_file(path: Path) -> dict[str, dict[str, list[str]]]:
    """Parse and validate an expansion file; raise ``ValueError`` when it is unusable."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"expansion file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"expansion file is not valid JSON: {path}") from exc
    return _validate(raw, str(path))


def _load_builtin() -> dict[str, dict[str, list[str]]]:
    resource = files("genefoundry_router.data").joinpath(BUILTIN_RESOURCE)
    return _validate(json.loads(resource.read_text(encoding="utf-8")), BUILTIN_RESOURCE)


def expansion_texts(source: str, only: tuple[str, ...] = _FIELDS, sep: str = " ") -> dict[str, str]:
    """Tool name -> flattened expansion text for ``source``.

    ``source`` is ``"builtin"`` (the packaged file), ``"off"``/blank (no expansion), or a
    path to a file in the same format (e.g. one regenerated for a private fleet).
    ``only``/``sep`` select and join the items (the reranker reads keywords only).
    """
    choice = source.strip()
    if not choice or choice.lower() == "off":
        return {}
    entries = _load_builtin() if choice.lower() == BUILTIN else load_expansion_file(Path(choice))
    texts: dict[str, str] = {}
    for name, fields in entries.items():
        parts = [
            cleaned
            for field in only
            for item in fields[field][:MAX_ITEMS_PER_FIELD]
            if (cleaned := _clean(item))
        ]
        if parts:
            texts[name] = sep.join(parts)
    return texts


# FastMCP's BM25 tokenizer does not stem, so "actionable" never matches a tool whose
# text says "actionability", "expressed" misses "expression", etc. Conservative,
# dependency-free suffix stripping (longest suffix first, only when >=4 chars remain);
# over-stemming is caught by the discoverability benchmark.
_STEM_SUFFIXES: tuple[str, ...] = (
    "ization",
    "isation",
    "ational",
    "ousness",
    "iveness",
    "fulness",
    "ability",
    "ibility",
    "ation",
    "ition",
    "ement",
    "ance",
    "ence",
    "able",
    "ible",
    "ical",
    "ment",
    "ness",
    "tion",
    "sion",
    "ize",
    "ise",
    "ous",
    "ive",
    "ful",
    "ant",
    "ent",
    "ity",
    "ial",
    "ing",
    "ion",
    "ed",
    "es",
    "ly",
    "s",
    "e",
)
_WORD_RE = re.compile(r"[a-z0-9]+")


@lru_cache(maxsize=8192)
def _stem(token: str) -> str:
    """Conservative suffix-stripping stem so search matches across word forms."""
    if len(token) <= 4:
        return token
    if token.endswith("ies"):
        return token[:-3] + "y"  # frequencies -> frequency, studies -> study
    for suffix in _STEM_SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return token


def stem_text(text: str) -> str:
    """Stem every alphanumeric token in ``text`` (applied to docs AND the query)."""
    return " ".join(_stem(tok) for tok in _WORD_RE.findall(text.lower()))


def apply_namespace_diversity(
    candidates: Sequence[Tool],
    query: str,
    limit: int,
    *,
    skill_prefix: str = "skill_",
    max_per_ns: int = 2,
) -> list[Tool]:
    """Cap hits per namespace to ``max_per_ns`` unless the query explicitly names that namespace."""
    q_tokens = set(query.lower().replace("-", "_").split())
    counts: dict[str, int] = {}
    selected: list[Tool] = []
    overflow: list[Tool] = []
    for tool in candidates:
        if tool.name.startswith(skill_prefix) or "_" not in tool.name:
            selected.append(tool)
            continue
        ns = tool.name.split("_", 1)[0].lower()
        if ns in q_tokens or counts.get(ns, 0) < max_per_ns:
            counts[ns] = counts.get(ns, 0) + 1
            selected.append(tool)
        else:
            overflow.append(tool)
    if len(selected) < limit:
        selected.extend(overflow[: limit - len(selected)])
    return selected
