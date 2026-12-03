"""Token-lean and strict serializers for ``search_tools`` discovery payloads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastmcp.server.transforms.search.base import serialize_tools_for_output_json
from fastmcp.tools.base import Tool

from genefoundry_router.schema_strict import to_openai_strict_schema

_MAX_RETURN_FIELDS = 12


def _type_label(schema: Any) -> str:
    """Terse one-token type label for a JSON-schema fragment (heuristic, for summaries)."""
    if not isinstance(schema, dict):
        return "any"
    t = schema.get("type")
    if isinstance(t, str) and t:
        if t == "array":
            return f"{_type_label(schema.get('items'))}[]"
        return t
    if "$ref" in schema or "allOf" in schema:
        return "object"
    for key in ("anyOf", "oneOf"):
        if key in schema:
            opts = [_type_label(s) for s in schema[key]]
            non_null = [o for o in dict.fromkeys(opts) if o != "null"]
            label = " | ".join(non_null) if non_null else "null"
            return f"{label}?" if "null" in opts and non_null else label
    return "object" if "properties" in schema else "any"


def summarize_returns(schema: dict[str, Any] | None) -> str:
    """One-line summary of an output schema's top-level shape (Finding 2)."""
    if not isinstance(schema, dict):
        return "any"
    props = schema.get("properties")
    if isinstance(props, dict) and props:
        items = list(props.items())
        body = ", ".join(f"{k}: {_type_label(v)}" for k, v in items[:_MAX_RETURN_FIELDS])
        if len(items) > _MAX_RETURN_FIELDS:
            body += ", …"
        return "{" + body + "}"
    return _type_label(schema)


def call_example(name: str, pinned: bool, strict: bool = False) -> dict[str, Any]:
    """Ready call for a hit (#299): unlisted tools go through ``call_tool``, pinned ones direct.

    The strict listing (#293) advertises ``call_tool.arguments`` as a JSON string, so a strict
    example shows that form; the call path decodes it back into an object."""
    if pinned:
        return {"tool": name, "arguments": {}}
    return {"tool": "call_tool", "arguments": {"name": name, "arguments": "{}" if strict else {}}}


def _compact_entry(
    tool: Tool, relevance: float | None = None, pinned: bool = False, strict: bool = False
) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": tool.name, "call": call_example(tool.name, pinned, strict)}
    if relevance is not None:
        entry["relevance"] = round(relevance, 3)
    if tool.description:
        entry["description"] = tool.description.strip()
    if tool.parameters:
        entry["inputSchema"] = tool.parameters
    if tool.output_schema is not None:
        entry["returns"] = summarize_returns(tool.output_schema)
    if tool.tags:
        entry["tags"] = sorted(tool.tags)
    return entry


def serialize_tools_compact(
    tools: list[Tool],
    relevance: Mapping[str, float] | None = None,
    pinned: frozenset[str] | set[str] = frozenset(),
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Lean discovery payload: full inputSchema, one-line returns, no outputSchema/_meta.
    ``relevance`` (reranker P(yes) per tool name) is added only when a reranker scored the hits.
    """
    scores = relevance or {}
    return [_compact_entry(t, scores.get(t.name), t.name in pinned, strict) for t in tools]


def serialize_tools_strict(tools: Sequence[Tool]) -> list[dict[str, Any]]:
    """Full tool definitions with inputSchema projected to OpenAI strict mode and strict: True."""
    serialized = serialize_tools_for_output_json(tools)
    for entry in serialized:
        entry["strict"] = True
        schema = entry.get("inputSchema")
        if isinstance(schema, dict):
            entry["inputSchema"] = to_openai_strict_schema(schema)
        else:
            entry["inputSchema"] = to_openai_strict_schema({"type": "object", "properties": {}})
    return serialized
