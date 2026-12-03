"""Parallel bounded ``call_tools_batch`` meta-tool for the GeneFoundry router.

Routes each sub-call through the full gateway dispatcher (``ctx.fastmcp.call_tool``)
so federated backends, pinned tools, auth, cache, coercion, and evidence-state
middlewares all apply uniformly, with per-call isolation and intra-batch build-drift
warnings.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Annotated, Any

from fastmcp.exceptions import NotFoundError
from fastmcp.server.context import Context
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import TextContent
from pydantic import Field

from genefoundry_router.build_drift import check_batch_drift
from genefoundry_router.schema_strict import needs_strict_cleanup, strip_strict_nulls

BATCH_TOOL_NAME = "call_tools_batch"
MAX_BATCH_CALLS = 12
DEFAULT_MAX_CONCURRENCY = 6
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 120.0
_BLOCKED_TARGETS = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})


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

        async def _run_one(index: int, raw_item: dict[str, Any]) -> tuple[dict[str, Any], Any]:
            t0 = time.perf_counter()
            parsed = _parse_batch_item(raw_item)
            if parsed is None:
                return (
                    {
                        "index": index,
                        "name": "",
                        "ok": False,
                        "error": {
                            "code": "invalid_input",
                            "message": "Each call item requires a non-empty string 'name'.",
                        },
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                    },
                    None,
                )
            name, raw_args = parsed
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    return (
                        {
                            "index": index,
                            "name": name,
                            "ok": False,
                            "error": {
                                "code": "invalid_input",
                                "message": "arguments JSON string could not be parsed.",
                            },
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                        None,
                    )
            args: dict[str, Any] | None = raw_args if isinstance(raw_args, dict) else None

            if name in _BLOCKED_TARGETS:
                return (
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "error": {
                            "code": "invalid_input",
                            "message": f"'{name}' cannot be invoked inside call_tools_batch.",
                        },
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                    },
                    None,
                )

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

        outcomes = await asyncio.gather(*(_run_one(i, item) for i, item in enumerate(calls)))
        results = [entry for entry, _ in outcomes]
        drift_inputs = [d for _, d in outcomes if d is not None]
        warnings = check_batch_drift(drift_inputs)

        meta: dict[str, Any] = {
            "source": "genefoundry-router",
            "batch_count": len(results),
            "succeeded": sum(1 for r in results if r["ok"]),
            "failed": sum(1 for r in results if not r["ok"]),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        if warnings:
            meta["warnings"] = warnings
        return {"results": results, "_meta": meta}

    return Tool.from_function(fn=call_tools_batch, name=BATCH_TOOL_NAME, output_schema=None)
