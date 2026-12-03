"""Mechanical identifier auto-coercion middleware for federated MCP tool calls.

Normalizes unambiguous separator/casing formatting mismatches before forwarding
(e.g. ``MONDO_0007947`` -> ``MONDO:0007947``, ``HP_0001166`` -> ``HP:0001166``,
``chr17:43094464:G:A`` -> ``17-43094464-G-A``) and records ``_meta.resolved_from``
only when a parameter was actually rewritten.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

_SYNTHETIC = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})

_CURIE_PREFIXES = (
    "MONDO",
    "HP",
    "HGNC",
    "ORPHA",
    "OMIM",
    "DOID",
    "NCIT",
    "EFO",
    "CHEBI",
    "NCBIGene",
)
_CURIE_CANON = {p.upper(): p for p in _CURIE_PREFIXES}
_CURIE_RE = re.compile(
    r"^\s*(" + "|".join(_CURIE_PREFIXES) + r")[_:\s-]+(\d+)\s*$",
    re.IGNORECASE,
)
_COLON_VARIANT_RE = re.compile(
    r"^\s*(?:chr)?([1-9]|1[0-9]|2[0-2]|X|Y|M|MT)[:\s]+(\d+)[:\s]+([ACGTN]+)[:\s]+([ACGTN]+)\s*$",
    re.IGNORECASE,
)
_VARIANT_PARAM_HINTS = ("variant", "spdi", "locus", "hgvs", "vcf")


def coerce_identifier_value(param_name: str, value: Any) -> tuple[Any, dict[str, str] | None]:
    """Coerce a single string argument when it unambiguously matches a known CURIE or variant form."""
    if not isinstance(value, str):
        return value, None
    raw = value
    m = _CURIE_RE.match(raw)
    if m:
        prefix = _CURIE_CANON[m.group(1).upper()]
        normalized = f"{prefix}:{m.group(2)}"
        if normalized != raw:
            return normalized, {
                "parameter": param_name,
                "input": raw,
                "normalized_to": normalized,
                "rule": "curie_separator",
            }
        return raw, None

    lower_key = param_name.lower()
    if any(hint in lower_key for hint in _VARIANT_PARAM_HINTS):
        vm = _COLON_VARIANT_RE.match(raw)
        if vm:
            chrom = vm.group(1).upper()
            if chrom == "MT":
                chrom = "M"
            normalized = f"{chrom}-{vm.group(2)}-{vm.group(3).upper()}-{vm.group(4).upper()}"
            if normalized != raw:
                return normalized, {
                    "parameter": param_name,
                    "input": raw,
                    "normalized_to": normalized,
                    "rule": "colon_variant_to_dash",
                }

    return raw, None


def coerce_arguments(
    arguments: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    """Return ``(coerced_arguments, resolved_records)`` without mutating the caller's dict."""
    if not arguments:
        return arguments, []
    records: list[dict[str, str]] = []
    updated: dict[str, Any] | None = None
    for key, val in arguments.items():
        if isinstance(val, str):
            new_val, rec = coerce_identifier_value(key, val)
            if rec is not None:
                if updated is None:
                    updated = dict(arguments)
                updated[key] = new_val
                records.append(rec)
        elif isinstance(val, list) and val and all(isinstance(item, str) for item in val):
            new_list: list[str] | None = None
            for idx, item in enumerate(val):
                new_item, rec = coerce_identifier_value(key, item)
                if rec is not None:
                    if new_list is None:
                        new_list = list(val)
                    new_list[idx] = new_item
                    records.append(rec)
            if new_list is not None:
                if updated is None:
                    updated = dict(arguments)
                updated[key] = new_list
    return (updated if updated is not None else arguments), records


def _stamp_resolved_from(result: Any, records: list[dict[str, str]]) -> Any:
    if not records:
        return result
    if isinstance(result, ToolResult) and isinstance(result.structured_content, dict):
        sc = dict(result.structured_content)
        inner = dict(sc["_meta"]) if isinstance(sc.get("_meta"), dict) else None
        if inner is not None:
            inner.setdefault("resolved_from", records[0] if len(records) == 1 else records)
            sc["_meta"] = inner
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
                    parsed["_meta"].setdefault(
                        "resolved_from", records[0] if len(records) == 1 else records
                    )
                    blocks[0] = TextContent.model_construct(
                        type="text",
                        text=json.dumps(parsed, separators=(",", ":")),
                        annotations=blocks[0].annotations,
                        meta=blocks[0].meta,
                    )
            return result.model_copy(update={"structured_content": sc, "content": blocks})
    if isinstance(result, dict) and isinstance(result.get("_meta"), dict):
        out = dict(result)
        inner = dict(out["_meta"])
        inner.setdefault("resolved_from", records[0] if len(records) == 1 else records)
        out["_meta"] = inner
        return out
    return result


class IdCoercionMiddleware(Middleware):
    """Coerce mechanical CURIE/variant formatting before backend execution."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        name = getattr(context.message, "name", "") or ""
        if name in _SYNTHETIC:
            return await call_next(context)
        arguments = getattr(context.message, "arguments", None)
        if not isinstance(arguments, dict) or not arguments:
            return await call_next(context)
        coerced, records = coerce_arguments(arguments)
        if not records or coerced is None:
            return await call_next(context)
        context.message.arguments = coerced
        result = await call_next(context)
        return _stamp_resolved_from(result, records)
