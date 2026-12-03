"""Response-Envelope v1.3 ``_meta.evidence_state`` classifier middleware.

Distinguishes ``found``, ``absent_confirmed``, ``incomplete_truncated``, and
``upstream_degraded`` on federated tool responses so LLM callers do not mistake
truncated slices or 503/timeout failures for biological absence.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

EvidenceState = Literal[
    "found",
    "absent_confirmed",
    "incomplete_truncated",
    "upstream_degraded",
]

_SYNTHETIC = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})
_DEGRADED_ERROR_CODES = frozenset(
    {
        "upstream_unavailable",
        "upstream_timeout",
        "upstream_error",
        "rate_limited",
        "service_unavailable",
        "timeout",
        "circuit_open",
        "data_unavailable",
        "unavailable",
    }
)
_ABSENT_ERROR_CODES = frozenset({"not_found"})
_NON_EVIDENCE_ERROR_CODES = frozenset(
    {"invalid_input", "validation_error", "bad_request", "unauthorized", "forbidden"}
)
_LIST_KEYS = ("results", "items", "records", "hits", "variants", "diseases", "terms", "genes")


def classify_evidence_state(
    payload: dict[str, Any], *, is_error: bool = False
) -> tuple[EvidenceState | None, str | None]:
    """Classify a GeneFoundry response envelope into an explicit ``evidence_state``."""
    error_code = payload.get("error_code")
    if error_code is None and isinstance(payload.get("error"), dict):
        error_code = payload["error"].get("code") or payload["error"].get("error_code")
    if isinstance(error_code, str):
        code = error_code.strip().lower()
        if code in _NON_EVIDENCE_ERROR_CODES:
            return None, None
        if code in _DEGRADED_ERROR_CODES or payload.get("retryable") is True:
            return (
                "upstream_degraded",
                "Backend failed or timed out; do not interpret this error as biological absence.",
            )
        if code in _ABSENT_ERROR_CODES:
            return "absent_confirmed", None
        return None, None

    if is_error or payload.get("success") is False or payload.get("isError") is True:
        return (
            "upstream_degraded",
            "Backend returned an error response; do not interpret this as biological absence.",
        )

    raw_meta = payload.get("_meta")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_pag = meta.get("pagination")
    pagination: dict[str, Any] = raw_pag if isinstance(raw_pag, dict) else {}
    raw_inner = payload.get("result")
    inner: dict[str, Any] | None = raw_inner if isinstance(raw_inner, dict) else None

    truncated = bool(
        payload.get("truncated") is True
        or pagination.get("has_more") is True
        or (inner is not None and inner.get("truncated") is True)
    )
    total = payload.get("total")
    if total is None:
        total = pagination.get("total_count")
    if total is None and inner is not None:
        total = inner.get("total")

    if truncated:
        note = (
            f"Partial slice returned (total={total}). Absence from this slice does not prove absence from the source."
            if total is not None
            else "Partial slice returned. Absence from this slice does not prove absence from the source."
        )
        return "incomplete_truncated", note

    if isinstance(total, int) and total == 0:
        return "absent_confirmed", None

    # Check explicit list containers when total is omitted
    containers = [payload] + ([inner] if inner is not None else [])
    for container in containers:
        for key in _LIST_KEYS:
            val = container.get(key)
            if isinstance(val, list):
                if len(val) == 0:
                    return "absent_confirmed", None
                return "found", None

    if "result" in payload and payload["result"] is None:
        return "absent_confirmed", None

    if "result" in payload or "results" in payload:
        return "found", None

    return None, None


def stamp_evidence_state(result: Any) -> Any:
    """Stamp ``_meta.evidence_state`` (and optional ``_meta.evidence_note``) onto ``result``."""
    if isinstance(result, ToolResult) and isinstance(result.structured_content, dict):
        sc = result.structured_content
        if not isinstance(sc.get("_meta"), dict):
            return result
        if "evidence_state" in sc["_meta"]:
            return result
        state, note = classify_evidence_state(sc, is_error=bool(result.is_error))
        if state is None:
            return result
        sc_copy = dict(sc)
        inner_meta = dict(sc_copy["_meta"])
        inner_meta["evidence_state"] = state
        if note:
            inner_meta.setdefault("evidence_note", note)
        sc_copy["_meta"] = inner_meta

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
                parsed["_meta"]["evidence_state"] = state
                if note:
                    parsed["_meta"].setdefault("evidence_note", note)
                blocks[0] = TextContent.model_construct(
                    type="text",
                    text=json.dumps(parsed, separators=(",", ":")),
                    annotations=blocks[0].annotations,
                    meta=blocks[0].meta,
                )
        return result.model_copy(update={"structured_content": sc_copy, "content": blocks})

    if isinstance(result, dict) and isinstance(result.get("_meta"), dict):
        if "evidence_state" in result["_meta"]:
            return result
        state, note = classify_evidence_state(result)
        if state is None:
            return result
        out = dict(result)
        inner_meta = dict(out["_meta"])
        inner_meta["evidence_state"] = state
        if note:
            inner_meta.setdefault("evidence_note", note)
        out["_meta"] = inner_meta
        return out

    return result


class EvidenceStateMiddleware(Middleware):
    """Attach canonical ``_meta.evidence_state`` to federated tool envelopes."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        name = getattr(context.message, "name", "") or ""
        if name in _SYNTHETIC:
            return await call_next(context)
        result = await call_next(context)
        return stamp_evidence_state(result)
