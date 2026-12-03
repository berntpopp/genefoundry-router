"""Payload distillation, MANE-first transcript pruning, and compact JSON serialization.

Two complementary token-efficiency optimizations at the gateway layer:
1. Minified JSON ``content[0].text`` serialization (``separators=(",", ":")``) on federated
   tool responses, trimming ~15-25% whitespace tokens and enabling ``cache_codec``'s
   zero-duplication fast frame.
2. Opt-in MANE-first transcript pruning (``detail="summary"`` via ``call_tool``, dossier
   tools, or ``X-GF-Detail: summary`` header): keeps MANE Select, MANE Plus Clinical,
   canonical, and worst-consequence transcript(s) and records ``omitted_transcripts``.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any, Literal

from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

DetailMode = Literal["summary", "full"]
DETAIL_HEADER = "x-gf-detail"
_SYNTHETIC = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})
_DOSSIER_TOOLS = frozenset({"gf_variant_dossier", "gf_gene_dossier", "gf_disease_dossier"})

_detail_override: ContextVar[DetailMode | None] = ContextVar("_detail_override", default=None)

_IMPACT_ORDER: dict[str, int] = {"HIGH": 4, "MODERATE": 3, "LOW": 2, "MODIFIER": 1}
_TRANSCRIPT_LIST_KEYS: tuple[str, ...] = ("transcript_consequences", "transcripts")


def set_detail_override(mode: DetailMode | None) -> Any:
    """Bind a per-call detail mode override (returns a ContextVar reset token)."""
    return _detail_override.set(mode)


def reset_detail_override(token: Any) -> None:
    """Reset the per-call detail mode override."""
    _detail_override.reset(token)


def request_detail_mode(default: DetailMode = "full") -> DetailMode:
    """Resolve effective detail mode from call override, ``X-GF-Detail`` header, or default."""
    override = _detail_override.get()
    if override in ("summary", "full"):
        return override
    try:
        headers = get_http_headers(include_all=True)
    except Exception:
        headers = {}
    raw = (headers.get(DETAIL_HEADER) or "").strip().lower()
    if raw == "summary":
        return "summary"
    if raw == "full":
        return "full"
    return default


def _is_mane_select(tx: dict[str, Any]) -> bool:
    return bool(tx.get("mane_select") or tx.get("mane_select_id") or tx.get("is_mane_select"))


def _is_mane_plus_clinical(tx: dict[str, Any]) -> bool:
    return bool(tx.get("mane_plus_clinical") or tx.get("is_mane_plus_clinical"))


def _is_canonical(tx: dict[str, Any]) -> bool:
    val = tx.get("canonical")
    return val in (1, True, "1", "YES", "yes") or bool(tx.get("is_canonical"))


def _impact_score(tx: dict[str, Any]) -> int:
    return _IMPACT_ORDER.get(str(tx.get("impact") or "").upper(), 0)


def _has_most_severe(tx: dict[str, Any], most_severe: str | None) -> bool:
    if not most_severe:
        return False
    terms = tx.get("consequence_terms")
    if isinstance(terms, list) and most_severe in terms:
        return True
    return tx.get("major_consequence") == most_severe or tx.get("consequence") == most_severe


def _tx_identity(tx: dict[str, Any], index: int) -> str:
    for key in ("transcript_id", "feature_id", "id", "hgvsc"):
        val = tx.get(key)
        if isinstance(val, str) and val:
            return f"{key}:{val}"
    return f"idx:{index}"


def prune_transcripts_mane_first(
    transcripts: list[Any],
    *,
    most_severe: str | None = None,
) -> tuple[list[Any], int]:
    """Keep MANE Select, MANE Plus Clinical, canonical, and worst-consequence transcripts.

    Preserves deterministic priority order, deduplicates by transcript identity, and returns
    ``(kept, omitted_count)``. Non-dict lists or lists of length <= 1 are returned unchanged.
    """
    if len(transcripts) <= 1 or not all(isinstance(t, dict) for t in transcripts):
        return transcripts, 0

    kept: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(idx: int, tx: dict[str, Any]) -> None:
        ident = _tx_identity(tx, idx)
        if ident not in seen:
            seen.add(ident)
            kept.append(tx)

    # 1. MANE Select
    for idx, tx in enumerate(transcripts):
        if _is_mane_select(tx):
            _add(idx, tx)
    # 2. MANE Plus Clinical
    for idx, tx in enumerate(transcripts):
        if _is_mane_plus_clinical(tx):
            _add(idx, tx)
    # 3. Canonical
    for idx, tx in enumerate(transcripts):
        if _is_canonical(tx):
            _add(idx, tx)
    # 4. Worst consequence (explicit most_severe match, else highest impact score)
    worst_idx: int | None = None
    if most_severe:
        for idx, tx in enumerate(transcripts):
            if _has_most_severe(tx, most_severe):
                worst_idx = idx
                break
    if worst_idx is None:
        best_score = max(_impact_score(tx) for tx in transcripts)
        if best_score > 0:
            for idx, tx in enumerate(transcripts):
                if _impact_score(tx) == best_score:
                    worst_idx = idx
                    break
    if worst_idx is not None:
        _add(worst_idx, transcripts[worst_idx])
    elif not kept:
        _add(0, transcripts[0])

    omitted = len(transcripts) - len(kept)
    return kept, omitted


def distill_payload(payload: Any, *, detail: DetailMode = "summary") -> tuple[Any, int]:
    """Recursively prune transcript arrays when ``detail == 'summary'``.

    Returns ``(distilled_copy, total_omitted_transcripts)``. Never mutates the input.
    """
    if detail != "summary":
        return payload, 0

    if isinstance(payload, list):
        total_omitted = 0
        out_list: list[Any] = []
        for item in payload:
            d_item, omitted = distill_payload(item, detail=detail)
            out_list.append(d_item)
            total_omitted += omitted
        return out_list, total_omitted

    if not isinstance(payload, dict):
        return payload, 0
    if payload.get("kind") == "untrusted_text":
        return payload, 0

    most_severe = payload.get("most_severe_consequence")
    most_severe_str = most_severe if isinstance(most_severe, str) else None
    out: dict[str, Any] = {}
    total_omitted = 0
    local_omitted = 0
    local_total = 0

    for key, value in payload.items():
        if key in _TRANSCRIPT_LIST_KEYS and isinstance(value, list):
            kept, omitted = prune_transcripts_mane_first(value, most_severe=most_severe_str)
            out[key] = kept
            if omitted > 0:
                local_omitted += omitted
                local_total += len(value)
                total_omitted += omitted
        else:
            d_val, omitted = distill_payload(value, detail=detail)
            out[key] = d_val
            total_omitted += omitted

    if local_omitted > 0:
        out["omitted_transcripts"] = local_omitted
        out.setdefault("total_transcripts", local_total)
    return out, total_omitted


def _minify_text_block(block: Any, replacement: Any = None) -> Any:
    if not isinstance(block, TextContent):
        return block
    if replacement is not None:
        return TextContent.model_construct(
            type="text",
            text=json.dumps(replacement, separators=(",", ":"), ensure_ascii=False),
            annotations=block.annotations,
            meta=block.meta,
        )
    text = block.text
    if not text or not text.lstrip().startswith(("{", "[")):
        return block
    try:
        parsed = json.loads(text)
    except ValueError:
        return block
    minified = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)
    if minified == text:
        return block
    return TextContent.model_construct(
        type="text",
        text=minified,
        annotations=block.annotations,
        meta=block.meta,
    )


def distill_tool_result(result: Any, *, detail: DetailMode) -> Any:
    """Apply optional MANE-first pruning and compact JSON text minification to ``result``."""
    if isinstance(result, ToolResult):
        sc = result.structured_content
        new_sc = sc
        omitted = 0
        if detail == "summary" and isinstance(sc, dict):
            new_sc, omitted = distill_payload(sc, detail="summary")
            if omitted > 0 and isinstance(new_sc.get("_meta"), dict):
                meta = dict(new_sc["_meta"])
                meta["detail"] = "summary"
                meta["omitted_transcripts"] = omitted
                new_sc["_meta"] = meta

        blocks = list(result.content)
        changed_blocks = False
        if len(blocks) == 1 and isinstance(blocks[0], TextContent):
            replacement: Any = new_sc if (omitted > 0 and isinstance(new_sc, dict)) else None
            if replacement is None and detail == "summary" and sc is None:
                text = blocks[0].text
                if text.lstrip().startswith(("{", "[")):
                    try:
                        parsed = json.loads(text)
                        distilled_parsed, parsed_omitted = distill_payload(parsed, detail="summary")
                        if parsed_omitted > 0 and isinstance(distilled_parsed, (dict, list)):
                            replacement = distilled_parsed
                    except ValueError:
                        pass
            updated = _minify_text_block(blocks[0], replacement=replacement)
            if updated is not blocks[0]:
                blocks[0] = updated
                changed_blocks = True
        if new_sc is sc and not changed_blocks:
            return result
        return result.model_copy(update={"structured_content": new_sc, "content": blocks})

    if isinstance(result, dict) and detail == "summary":
        distilled, omitted = distill_payload(result, detail="summary")
        if omitted > 0:
            return distilled
    return result


class PayloadDistillMiddleware(Middleware):
    """Minify JSON ``content[0].text`` and apply MANE-first pruning when ``detail='summary'``."""

    def __init__(self, default_detail: DetailMode = "full") -> None:
        self._default_detail = default_detail

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        name = getattr(context.message, "name", "") or ""
        if name in _SYNTHETIC:
            return await call_next(context)
        result = await call_next(context)
        # Dossier tools own their explicit `detail` parameter; minify without overriding it.
        effective_detail: DetailMode = (
            "full" if name in _DOSSIER_TOOLS else request_detail_mode(self._default_detail)
        )
        return distill_tool_result(result, detail=effective_detail)
