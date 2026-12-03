"""Parallel bounded ``call_tools_batch`` meta-tool with automatic native bulk coalescing.

Routes sub-calls through the full gateway dispatcher (``ctx.fastmcp.call_tool``) so auth,
cache, coercion, evidence-state, and drift middlewares all apply uniformly. When ``N >= 2``
items invoke the same single-item tool with identical shared options and a verified native
upstream bulk endpoint exists in the live catalog, folds them into one bulk call and
demuxes results back to each original call index (falling back transparently on mismatch).
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Annotated, Any

import structlog
from fastmcp.exceptions import NotFoundError
from fastmcp.server.context import Context
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import TextContent
from pydantic import Field

from genefoundry_router.build_drift import check_batch_drift
from genefoundry_router.id_coercion import coerce_arguments
from genefoundry_router.schema_strict import needs_strict_cleanup, strip_strict_nulls

BATCH_TOOL_NAME = "call_tools_batch"
MAX_BATCH_CALLS = 12
DEFAULT_MAX_CONCURRENCY = 6
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 120.0
_BLOCKED_TARGETS = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})
log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class _CoalesceSpec:
    bulk_tool: str
    item_key: str | None  # single arg key lifted into bulk_list_key (None = dict-item spec)
    bulk_list_key: str
    item_keys: tuple[str, ...] = ()  # for dict-item bulk specs (e.g. autopvs1)
    shared_keys: frozenset[str] = frozenset()
    result_list_key: str = "results"
    keyed_match_field: str | None = None  # match bulk rows by echoed input key (e.g. VEP)
    max_items: int | None = None  # upstream bulk maxItems cap (chunk if exceeded)


_COALESCE_SPECS: dict[str, _CoalesceSpec] = {
    "vep_annotate_variant": _CoalesceSpec(
        bulk_tool="vep_annotate_variants_batch",
        item_key="variant",
        bulk_list_key="variants",
        shared_keys=frozenset({"assembly", "response_mode", "transcripts", "vep_options"}),
        result_list_key="results",
        keyed_match_field="input",
    ),
    "clinvar_get_variant": _CoalesceSpec(
        bulk_tool="clinvar_get_variants",
        item_key="identifier",
        bulk_list_key="identifiers",
        shared_keys=frozenset({"id_type", "response_mode"}),
        result_list_key="results",
    ),
    "mondo_resolve_disease": _CoalesceSpec(
        bulk_tool="mondo_resolve_disease_batch",
        item_key="query",
        bulk_list_key="queries",
        shared_keys=frozenset({"response_mode"}),
        result_list_key="results",
    ),
    "spliceai_predict_splicing": _CoalesceSpec(
        bulk_tool="spliceai_predict_splicing_batch",
        item_key="variant_id",
        bulk_list_key="variant_ids",
        shared_keys=frozenset(
            {
                "genome_build",
                "max_distance",
                "mask",
                "gene_set",
                "transcripts",
                "response_mode",
                "cross_build_check",
            }
        ),
        result_list_key="results",
    ),
    "autopvs1_get_variant_pvs1_data": _CoalesceSpec(
        bulk_tool="autopvs1_get_variants_pvs1_data_bulk",
        item_key=None,
        bulk_list_key="items",
        item_keys=("genome_build", "variant_id"),
        shared_keys=frozenset({"response_mode", "meta_mode", "include_unmet"}),
        result_list_key="results",
        max_items=10,
    ),
    "hgnc_resolve_symbol": _CoalesceSpec(
        bulk_tool="hgnc_resolve_symbols_batch",
        item_key="query",
        bulk_list_key="queries",
        shared_keys=frozenset({"response_mode"}),
        result_list_key="results",
    ),
}


def _extract_payload(result: Any) -> Any:
    if isinstance(result, ToolResult):
        if result.structured_content is not None:
            return result.structured_content
        if len(result.content) == 1 and isinstance(result.content[0], TextContent):
            text = result.content[0].text
            try:
                return json.loads(text)
            except ValueError:
                return text
        return [
            b.text if isinstance(b, TextContent) else b.model_dump(mode="json")
            for b in result.content
        ]
    return result


def _parse_batch_item(raw: Any) -> tuple[str, dict[str, Any] | str | None] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if isinstance(raw, dict):
        name = raw.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip(), raw.get("arguments")
    return None


def _extract_coalesce_parts(
    spec: _CoalesceSpec, args: dict[str, Any]
) -> tuple[Any, dict[str, Any]] | None:
    """Split single-call ``args`` into ``(item_value, shared_options)`` or ``None`` if ineligible."""
    allowed = set(spec.shared_keys)
    if spec.item_key is not None:
        allowed.add(spec.item_key)
    else:
        allowed.update(spec.item_keys)
    if any(k not in allowed and v is not None for k, v in args.items()):
        return None
    shared = {k: v for k, v in args.items() if k in spec.shared_keys and v is not None}
    if spec.item_key is not None:
        val = args.get(spec.item_key)
        if not isinstance(val, str) or not val.strip():
            return None
        return val, shared
    item_dict: dict[str, Any] = {}
    for k in spec.item_keys:
        v = args.get(k)
        if not isinstance(v, str) or not v.strip():
            return None
        item_dict[k] = v
    return item_dict, shared


def _row_is_ok(row: Any) -> bool:
    """True when a positional bulk item row represents a resolved, non-error outcome."""
    if not isinstance(row, dict):
        return True
    if (
        row.get("success") is False
        or row.get("ok") is False
        or row.get("found") is False
        or row.get("unresolved") is True
        or row.get("ambiguous") is True
        or bool(row.get("error"))
        or bool(row.get("error_code"))
    ):
        return False
    # HGNC marks withdrawn entries with obsolete=True & hgnc_id=None (distinct from Mondo's ok=True).
    return not (
        row.get("obsolete") is True and row.get("ok") is not True and not row.get("hgnc_id")
    )


def _demux_bulk_payload(
    spec: _CoalesceSpec,
    payload: Any,
    item_values: list[Any],
) -> list[tuple[bool, Any]] | None:
    """Demux a bulk response into per-call ``(ok, sub_payload)`` entries, or ``None`` on mismatch."""
    if not isinstance(payload, dict) or payload.get("success") is False:
        return None
    raw_inner = payload.get("result")
    container: dict[str, Any] = raw_inner if isinstance(raw_inner, dict) else payload
    rows = container.get(spec.result_list_key)
    if not isinstance(rows, list):
        return None
    raw_meta = payload.get("_meta")
    base_meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}

    def _wrap(row: Any, *, ok: bool = True) -> tuple[bool, dict[str, Any]]:
        meta = {**base_meta, "coalesced_via": spec.bulk_tool}
        return ok, {"success": ok, "result": row, "_meta": meta}

    if spec.keyed_match_field is not None:
        by_key: dict[str, list[Any]] = {}
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get(spec.keyed_match_field), str):
                by_key.setdefault(row[spec.keyed_match_field], []).append(row)
        err_by_key: dict[str, Any] = {}
        raw_errors = container.get("errors")
        if isinstance(raw_errors, list):
            for err in raw_errors:
                if isinstance(err, dict) and isinstance(err.get(spec.keyed_match_field), str):
                    err_by_key[err[spec.keyed_match_field]] = err
        out: list[tuple[bool, Any]] = []
        for val in item_values:
            key = str(val)
            if key in by_key:
                matched = by_key[key]
                out.append(_wrap(matched[0] if len(matched) == 1 else matched, ok=True))
            elif key in err_by_key:
                out.append(_wrap(err_by_key[key], ok=False))
            else:
                return None
        return out

    if len(rows) != len(item_values):
        return None
    return [_wrap(row, ok=_row_is_ok(row)) for row in rows]


def make_batch_tool(
    resolve_target: Any,
    *,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Tool:
    """Create the ``call_tools_batch`` meta-tool bound to ``resolve_target(ctx, name)``."""

    async def call_tools_batch(
        calls: Annotated[
            list[dict[str, Any]],
            Field(
                min_length=1,
                max_length=MAX_BATCH_CALLS,
                description="Up to 12 `{name, arguments}` tool calls.",
            ),
        ],
        ctx: Context = None,  # type: ignore[assignment]
    ) -> dict[str, Any]:
        """Run up to 12 federated tools in parallel."""
        started = time.perf_counter()
        sem = asyncio.Semaphore(max_concurrency)

        parsed_calls: list[
            tuple[int, str | None, dict[str, Any] | None, dict[str, Any] | None]
        ] = []
        for idx, raw_item in enumerate(calls):
            t0 = time.perf_counter()
            parsed = _parse_batch_item(raw_item)
            if parsed is None:
                parsed_calls.append(
                    (
                        idx,
                        None,
                        None,
                        {
                            "index": idx,
                            "name": "",
                            "ok": False,
                            "error": {
                                "code": "invalid_input",
                                "message": "Each call item requires a non-empty string 'name'.",
                            },
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                    )
                )
                continue
            name, raw_args = parsed
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    parsed_calls.append(
                        (
                            idx,
                            name,
                            None,
                            {
                                "index": idx,
                                "name": name,
                                "ok": False,
                                "error": {
                                    "code": "invalid_input",
                                    "message": "arguments JSON string could not be parsed.",
                                },
                                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                            },
                        )
                    )
                    continue
            args: dict[str, Any] | None = raw_args if isinstance(raw_args, dict) else None
            if name in _BLOCKED_TARGETS:
                parsed_calls.append(
                    (
                        idx,
                        name,
                        None,
                        {
                            "index": idx,
                            "name": name,
                            "ok": False,
                            "error": {
                                "code": "invalid_input",
                                "message": f"'{name}' cannot be invoked inside call_tools_batch.",
                            },
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                    )
                )
                continue
            parsed_calls.append((idx, name, args, None))

        # Group eligible N >= 2 same-tool calls sharing identical option kwargs for bulk coalescing.
        groups: dict[
            tuple[str, str], list[tuple[int, str, dict[str, Any], Any, dict[str, Any]]]
        ] = {}
        for idx, p_name, p_args, err_entry in parsed_calls:
            if err_entry is not None or p_name is None or p_args is None:
                continue
            spec = _COALESCE_SPECS.get(p_name)
            if spec is None:
                continue
            coerced, _ = coerce_arguments(p_args)
            if coerced is None:
                continue
            parts = _extract_coalesce_parts(spec, coerced)
            if parts is None:
                continue
            item_val, shared = parts
            sig = json.dumps(shared, sort_keys=True, separators=(",", ":"), default=str)
            groups.setdefault((p_name, sig), []).append((idx, p_name, coerced, item_val, shared))

        coalesced_indices: set[int] = set()
        coalesce_plans: list[
            tuple[_CoalesceSpec, list[tuple[int, str, dict[str, Any], Any, dict[str, Any]]]]
        ] = []
        for (single_name, _), members in groups.items():
            if len(members) < 2:
                continue
            spec = _COALESCE_SPECS[single_name]
            if await resolve_target(ctx, spec.bulk_tool) is None:
                continue
            chunk_size = spec.max_items or len(members)
            for start in range(0, len(members), chunk_size):
                chunk = members[start : start + chunk_size]
                if len(chunk) >= 2:
                    coalesce_plans.append((spec, chunk))
                    coalesced_indices.update(m[0] for m in chunk)

        async def _run_one(
            index: int, name: str, args: dict[str, Any] | None
        ) -> tuple[dict[str, Any], Any]:
            t0 = time.perf_counter()
            async with sem:
                try:
                    target = await resolve_target(ctx, name)
                    if target is None:
                        raise NotFoundError(f"Unknown tool: {name!r}")
                    if isinstance(target.parameters, dict) and needs_strict_cleanup(args):
                        args = strip_strict_nulls(args, target.parameters)
                    res = await asyncio.wait_for(
                        ctx.fastmcp.call_tool(name, args),
                        timeout=timeout_s,
                    )
                    payload = _extract_payload(res)
                    is_err = bool(getattr(res, "is_error", False)) or (
                        isinstance(payload, dict) and payload.get("success") is False
                    )
                    return (
                        {
                            "index": index,
                            "name": name,
                            "ok": not is_err,
                            "response": payload,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                        (name, args, payload),
                    )
                except TimeoutError:
                    return (
                        {
                            "index": index,
                            "name": name,
                            "ok": False,
                            "error": {
                                "code": "upstream_timeout",
                                "message": f"Sub-call exceeded timeout_s={timeout_s}.",
                                "retryable": True,
                            },
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                        None,
                    )
                except NotFoundError:
                    return (
                        {
                            "index": index,
                            "name": name,
                            "ok": False,
                            "error": {
                                "code": "not_found",
                                "message": "Unknown tool; call search_tools first.",
                            },
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                        None,
                    )
                except Exception as exc:
                    return (
                        {
                            "index": index,
                            "name": name,
                            "ok": False,
                            "error": {
                                "code": "upstream_error",
                                "message": type(exc).__name__,
                            },
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                        None,
                    )

        async def _run_coalesced(
            spec: _CoalesceSpec,
            members: list[tuple[int, str, dict[str, Any], Any, dict[str, Any]]],
        ) -> tuple[bool, list[tuple[int, dict[str, Any], Any]]]:
            t0 = time.perf_counter()
            item_values = [m[3] for m in members]
            shared = members[0][4]
            # Keyed bulk endpoints (e.g. VEP) emit rows per submitted duplicate; send unique inputs
            # once so demuxing never duplicates rows for repeated variants.
            send_values = (
                list(dict.fromkeys(item_values))
                if spec.keyed_match_field is not None
                else item_values
            )
            bulk_args = {**shared, spec.bulk_list_key: send_values}
            try:
                async with sem:
                    res = await asyncio.wait_for(
                        ctx.fastmcp.call_tool(spec.bulk_tool, bulk_args),
                        timeout=timeout_s,
                    )
                payload = _extract_payload(res)
                demuxed = _demux_bulk_payload(spec, payload, item_values)
                if demuxed is not None:
                    elapsed = round((time.perf_counter() - t0) * 1000, 2)
                    out_items: list[tuple[int, dict[str, Any], Any]] = []
                    for (idx, single_name, single_args, _, _), (ok, sub_payload) in zip(
                        members, demuxed, strict=True
                    ):
                        entry = {
                            "index": idx,
                            "name": single_name,
                            "ok": ok,
                            "response": sub_payload,
                            "elapsed_ms": elapsed,
                        }
                        out_items.append((idx, entry, (single_name, single_args, sub_payload)))
                    return True, out_items
            except Exception as exc:
                log.debug(
                    "batch_coalesce_fallback",
                    bulk_tool=spec.bulk_tool,
                    error_type=type(exc).__name__,
                )
            # Transparent fallback: run individual single calls if bulk failed or mismatched.
            fallback = await asyncio.gather(
                *(
                    _run_one(idx, single_name, single_args)
                    for idx, single_name, single_args, _, _ in members
                )
            )
            return False, [
                (m[0], entry, drift) for m, (entry, drift) in zip(members, fallback, strict=True)
            ]

        single_tasks = [
            _run_one(idx, p_name, p_args)
            for idx, p_name, p_args, err_entry in parsed_calls
            if err_entry is None and p_name is not None and idx not in coalesced_indices
        ]
        single_indices = [
            idx
            for idx, p_name, _args, err_entry in parsed_calls
            if err_entry is None and p_name is not None and idx not in coalesced_indices
        ]
        coal_tasks = [_run_coalesced(spec, members) for spec, members in coalesce_plans]

        single_outcomes, coal_outcomes = await asyncio.gather(
            asyncio.gather(*single_tasks),
            asyncio.gather(*coal_tasks),
        )

        by_index: dict[int, dict[str, Any]] = {}
        drift_inputs: list[Any] = []
        for idx, _name, _args, err_entry in parsed_calls:
            if err_entry is not None:
                by_index[idx] = err_entry
        for idx, (entry, drift) in zip(single_indices, single_outcomes, strict=True):
            by_index[idx] = entry
            if drift is not None:
                drift_inputs.append(drift)
        coalesced_batches = 0
        for did_coalesce, items in coal_outcomes:
            if did_coalesce:
                coalesced_batches += 1
            for idx, entry, drift in items:
                by_index[idx] = entry
                if drift is not None:
                    drift_inputs.append(drift)

        results = [by_index[i] for i in range(len(calls))]
        warnings = check_batch_drift(drift_inputs)
        meta: dict[str, Any] = {
            "source": "genefoundry-router",
            "batch_count": len(results),
            "succeeded": sum(1 for r in results if r["ok"]),
            "failed": sum(1 for r in results if not r["ok"]),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        if coalesced_batches:
            meta["coalesced_batches"] = coalesced_batches
        if warnings:
            meta["warnings"] = warnings
        return {"results": results, "_meta": meta}

    return Tool.from_function(fn=call_tools_batch, name=BATCH_TOOL_NAME, output_schema=None)
