"""Unit tests for tool search detail and synthetic tool caching (#221, #232)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.tools.base import Tool

from genefoundry_router.tool_search import CompactBM25SearchTransform


def _sample_tool(
    name: str,
    description: str = "",
    properties: dict[str, dict[str, object]] | None = None,
    required: list[str] | None = None,
    output_schema: dict[str, object] | None = None,
) -> Tool:
    props = properties or {}
    params: dict[str, object] = {"type": "object", "properties": props}
    if required is not None:
        params["required"] = required
    tool = Tool(
        name=name,
        description=description,
        parameters=params,
    )
    if output_schema is not None:
        tool.output_schema = output_schema
    return tool


def _tool_fn(tool: Tool) -> Any:
    return getattr(tool, "fn")  # noqa: B009


@pytest.mark.asyncio
async def test_pinned_entrypoints_included_in_search_results() -> None:
    """#221: Pinned entrypoint tools (always_visible) must be included in search results."""
    pinned = _sample_tool(
        "mondo_resolve_disease",
        description="Resolve disease names or terms to canonical MONDO IDs",
        properties={"query": {"type": "string", "description": "Disease name"}},
    )
    other = _sample_tool(
        "omim_search_phenotypes",
        description="Search OMIM morbid phenotypes",
        properties={"term": {"type": "string", "description": "Search term"}},
    )

    transform = CompactBM25SearchTransform(
        always_visible=["mondo_resolve_disease"],
        max_results=5,
    )
    search_tool = transform._make_search_tool()

    ctx = MagicMock()
    ctx.fastmcp.list_tools = AsyncMock(return_value=[pinned, other])

    for detail in ("compact", "full", "strict"):
        result = await _tool_fn(search_tool)(query="resolve disease", detail=detail, ctx=ctx)
        assert isinstance(result, list)
        names = [entry["name"] for entry in result]
        assert "mondo_resolve_disease" in names
        assert "search_tools" not in names
        assert "call_tool" not in names


@pytest.mark.asyncio
async def test_search_results_compact_and_full_detail_structures() -> None:
    """Verify response structure for compact vs full detail modes."""
    output_schema: dict[str, object] = {
        "type": "object",
        "properties": {"disease_id": {"type": "string"}, "label": {"type": "string"}},
    }
    tool = _sample_tool(
        "mondo_resolve_disease",
        description="Resolve disease names",
        properties={"query": {"type": "string"}},
        output_schema=output_schema,
    )

    transform = CompactBM25SearchTransform(always_visible=["mondo_resolve_disease"])
    search_tool = transform._make_search_tool()

    ctx = MagicMock()
    ctx.fastmcp.list_tools = AsyncMock(return_value=[tool])

    compact_res = await _tool_fn(search_tool)(query="resolve disease", detail="compact", ctx=ctx)
    assert isinstance(compact_res, list)
    assert len(compact_res) == 1
    hit = compact_res[0]
    assert hit["name"] == "mondo_resolve_disease"
    assert "inputSchema" in hit
    assert "returns" in hit
    assert hit["returns"] == "{disease_id: string, label: string}"

    full_res = await _tool_fn(search_tool)(query="resolve disease", detail="full", ctx=ctx)
    assert isinstance(full_res, list)
    assert len(full_res) == 1
    full_hit = full_res[0]
    assert full_hit["name"] == "mondo_resolve_disease"
    assert full_hit["outputSchema"] == output_schema


@pytest.mark.asyncio
async def test_search_results_strict_detail_structure() -> None:
    """Verify detail='strict' projects inputSchema to OpenAI strict format with strict=True."""
    output_schema: dict[str, object] = {
        "type": "object",
        "properties": {"disease_id": {"type": "string"}},
    }
    tool = _sample_tool(
        "mondo_resolve_disease",
        description="Resolve disease names",
        properties={
            "query": {"type": "string", "description": "Disease query"},
            "limit": {"type": "integer", "description": "Max hits", "default": 10},
        },
        required=["query"],
        output_schema=output_schema,
    )

    transform = CompactBM25SearchTransform(always_visible=["mondo_resolve_disease"])
    search_tool = transform._make_search_tool()

    ctx = MagicMock()
    ctx.fastmcp.list_tools = AsyncMock(return_value=[tool])

    strict_res = await _tool_fn(search_tool)(query="resolve disease", detail="strict", ctx=ctx)
    assert isinstance(strict_res, list)
    assert len(strict_res) == 1
    hit = strict_res[0]
    assert hit["name"] == "mondo_resolve_disease"
    assert hit["strict"] is True
    assert hit["outputSchema"] == output_schema

    schema = hit["inputSchema"]
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"query", "limit"}

    assert schema["properties"]["query"]["type"] == "string"
    limit_prop = schema["properties"]["limit"]
    assert "default" not in limit_prop
    assert {"type": "null"} in limit_prop["anyOf"]


@pytest.mark.asyncio
async def test_search_results_invalid_detail_raises_tool_error() -> None:
    """Invalid detail parameter raises ToolError naming compact, full, or strict."""
    tool = _sample_tool("mondo_resolve_disease", description="Resolve disease")
    transform = CompactBM25SearchTransform()
    search_tool = transform._make_search_tool()

    ctx = MagicMock()
    ctx.fastmcp.list_tools = AsyncMock(return_value=[tool])

    with pytest.raises(ToolError, match=r"compact.*full.*strict"):
        await _tool_fn(search_tool)(query="resolve", detail="unsupported", ctx=ctx)


@pytest.mark.asyncio
async def test_call_tool_strips_strict_null_sentinels_for_optional_args() -> None:
    """call_tool strips None sentinels introduced by strict mode for optional non-nullable args."""
    tool = _sample_tool(
        "mondo_resolve_disease",
        description="Resolve disease names",
        properties={
            "query": {"type": "string"},
            "limit": {"type": "integer", "default": 10},
            "cursor": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        },
        required=["query"],
    )
    transform = CompactBM25SearchTransform(always_visible=["mondo_resolve_disease"])
    call_tool = transform._make_call_tool()

    ctx = MagicMock()
    ctx.fastmcp.get_tool = AsyncMock(return_value=tool)
    ctx.fastmcp.call_tool = AsyncMock(return_value="ok")

    res = await _tool_fn(call_tool)(
        name="mondo_resolve_disease",
        arguments={"query": "Marfan", "limit": None, "cursor": None},
        ctx=ctx,
    )
    assert res == "ok"
    ctx.fastmcp.call_tool.assert_awaited_once_with(
        "mondo_resolve_disease",
        {"query": "Marfan", "cursor": None},
    )


@pytest.mark.asyncio
async def test_synthetic_tools_are_cached_per_transform() -> None:
    """#232: search_tools and call_tool are cached per CompactBM25SearchTransform instance."""
    t1 = CompactBM25SearchTransform(always_visible=["pinned_tool"], schema_mode="strict")

    s1 = t1._make_search_tool()
    s2 = t1._make_search_tool()
    assert s1 is s2, "Expected _make_search_tool() to return cached Tool instance"

    c1 = t1._make_call_tool()
    c2 = t1._make_call_tool()
    assert c1 is c2, "Expected _make_call_tool() to return cached Tool instance"

    dummy_next = AsyncMock()
    assert await t1.get_tool("search_tools", dummy_next) is s1
    assert await t1.get_tool("call_tool", dummy_next) is c1
    dummy_next.assert_not_called()

    pinned = _sample_tool("pinned_tool", description="Pinned resolver")
    tools1 = await t1.transform_tools([pinned])
    tools2 = await t1.transform_tools([pinned])

    # #293: listings are strict projections of the cached synthetic tools — built once,
    # reused on relist (#232), while get_tool keeps returning the original for calls.
    assert tools1[1] is tools2[1] and tools1[1].name == "search_tools"
    assert tools1[2] is tools2[2] and tools1[2].name == "call_tool"
    assert tools1[1].parameters["additionalProperties"] is False
    assert set(tools1[1].parameters["required"]) == set(tools1[1].parameters["properties"])

    t2 = CompactBM25SearchTransform(always_visible=["pinned_tool"])
    s_other = t2._make_search_tool()
    c_other = t2._make_call_tool()
    assert s_other is not s1
    assert c_other is not c1


@pytest.mark.asyncio
async def test_projection_cache_hits_across_shallow_copies_and_invalidates_on_change() -> None:
    """_projection reuses cached slim/strict Tool across Namespace copies and invalidates on schema/desc change."""
    transform = CompactBM25SearchTransform(
        always_visible=["gnomad_search_genes"], schema_mode="slim"
    )
    t1 = _sample_tool(
        "gnomad_search_genes",
        description="Search genes. Extra sentence.",
        properties={"query": {"type": "string"}},
        required=["query"],
    )
    t1_copy = t1.model_copy()  # simulates Namespace.list_tools fresh copy sharing parameters dict
    assert t1_copy is not t1

    p1 = transform._projection("slim", t1)
    p2 = transform._projection("slim", t1_copy)
    assert p2 is p1  # cache hit despite new Tool wrapper

    # Mutating description or replacing parameters dict invalidates the projection cache
    t1_new_desc = t1.model_copy(update={"description": "Different description."})
    p3 = transform._projection("slim", t1_new_desc)
    assert p3 is not p1
    assert p3.description == "Different description."

    t1_new_params = t1.model_copy(
        update={"parameters": {"type": "object", "properties": {"id": {"type": "string"}}}}
    )
    p4 = transform._projection("slim", t1_new_params)
    assert p4 is not p1
    assert "id" in p4.parameters["properties"]

    # Updating tags or meta while keeping identical parameters/description must invalidate cache
    t1_tagged = t1.model_copy(update={"tags": {"genomics"}, "meta": {"source": "v2"}})
    p5 = transform._projection("slim", t1_tagged)
    assert p5 is not p1
    assert p5.tags == {"genomics"}
    assert p5.meta == {"source": "v2"}


@pytest.mark.asyncio
async def test_bm25_index_cache_avoids_rebuild_on_alternating_catalogs() -> None:
    """Alternating catalog hashes (e.g. X-GF-Skills on/off) hit _index_cache without rebuilding BM25."""
    t_gene = _sample_tool("gnomad_search_genes", description="Search genes by symbol")
    t_skill = _sample_tool("skill_variant", description="Workflow skill for variants")
    transform = CompactBM25SearchTransform(max_results=5)
    builds = 0
    orig_searchable = transform._searchable_text

    def counted(tool: Tool) -> str:
        nonlocal builds
        builds += 1
        return orig_searchable(tool)

    transform._searchable_text = counted  # type: ignore[method-assign]

    await transform._search([t_gene, t_skill], "gene")
    first_builds = builds
    await transform._search([t_gene], "gene")
    second_builds = builds
    assert second_builds > first_builds

    # Alternating back and forth must hit _index_cache with zero additional builds
    for _ in range(5):
        await transform._search([t_gene, t_skill], "gene")
        await transform._search([t_gene], "gene")
    assert builds == second_builds


@pytest.mark.asyncio
async def test_bm25_index_cache_returns_fresh_tool_on_schema_update_with_same_hash() -> None:
    """_index_cache stores names only so enum/type/output_schema updates are returned fresh."""
    from fastmcp.server.transforms.search.bm25 import _catalog_hash

    t_v1 = _sample_tool(
        "gnomad_search_genes",
        description="Search genes by symbol",
        properties={"assembly": {"type": "string", "enum": ["GRCh37", "GRCh38"]}},
        output_schema={"type": "object", "properties": {"id": {"type": "string"}}},
    )
    t_v2 = _sample_tool(
        "gnomad_search_genes",
        description="Search genes by symbol",
        properties={"assembly": {"type": "string", "enum": ["GRCh37", "GRCh38", "T2T"]}},
        output_schema={
            "type": "object",
            "properties": {"id": {"type": "string"}, "version": {"type": "integer"}},
        },
    )
    t_skill = _sample_tool("skill_variant", description="Workflow skill for variants")
    # Confirm _catalog_hash does not distinguish enum/output_schema updates
    assert _catalog_hash([t_v1, t_skill]) == _catalog_hash([t_v2, t_skill])

    transform = CompactBM25SearchTransform(max_results=5)
    # Prime both cache entries (simulating X-GF-Skills on -> off -> on toggle)
    hits1 = await transform._search([t_v1, t_skill], "gene")
    assert hits1[0].parameters["properties"]["assembly"]["enum"] == ["GRCh37", "GRCh38"]
    await transform._search([t_v1], "gene")

    # Toggle back to skills-on with updated schema (same _catalog_hash -> _index_cache hit)
    hits2 = await transform._search([t_v2, t_skill], "gene")
    assert hits2[0] is t_v2
    assert hits2[0].parameters["properties"]["assembly"]["enum"] == ["GRCh37", "GRCh38", "T2T"]
    assert hits2[0].output_schema == t_v2.output_schema


@pytest.mark.asyncio
async def test_call_tool_single_lookup_rejects_app_only_and_synthetic() -> None:
    """call_tool uses get_tool directly without list_tools and blocks app-only & synthetic tools."""
    from fastmcp.exceptions import NotFoundError

    visible = _sample_tool(
        "clinvar_get_variant",
        description="Get variant",
        properties={"id": {"type": "string"}, "opt": {"type": "integer"}},
        required=["id"],
    )
    app_only = Tool(
        name="ui_panel",
        description="App-only UI helper",
        parameters={"type": "object", "properties": {}},
        meta={"ui": {"visibility": ["app"]}},
    )
    registry = {"clinvar_get_variant": visible, "ui_panel": app_only}

    async def fake_get_tool(name: str) -> Tool | None:
        return registry.get(name)

    ctx = MagicMock()
    ctx.fastmcp.get_tool = fake_get_tool
    ctx.fastmcp.list_tools = AsyncMock(side_effect=AssertionError("must not scan full catalog"))
    ctx.fastmcp.call_tool = AsyncMock(return_value="ok")

    transform = CompactBM25SearchTransform()
    fn = _tool_fn(transform._make_call_tool())

    # Visible tool succeeds via single get_tool lookup and strips strict nulls + decodes open maps
    open_map = _sample_tool(
        "clinvar_filter",
        description="Filter",
        properties={"filters": {"type": "object"}},
        required=["filters"],
    )
    registry["clinvar_filter"] = open_map
    assert await fn(name="clinvar_get_variant", arguments={"id": "1", "opt": None}, ctx=ctx) == "ok"
    ctx.fastmcp.call_tool.assert_awaited_once_with("clinvar_get_variant", {"id": "1"})
    ctx.fastmcp.call_tool.reset_mock()
    assert (
        await fn(name="clinvar_filter", arguments={"filters": '{"gene": "BRCA1"}'}, ctx=ctx) == "ok"
    )
    ctx.fastmcp.call_tool.assert_awaited_once_with("clinvar_filter", {"filters": {"gene": "BRCA1"}})

    # App-only tool is rejected
    with pytest.raises(NotFoundError):
        await fn(name="ui_panel", arguments={}, ctx=ctx)

    # Synthetic tools are rejected
    with pytest.raises(ValueError, match="synthetic search tool"):
        await fn(name="call_tool", arguments={}, ctx=ctx)
    with pytest.raises(NotFoundError):
        await fn(name="skill", arguments={}, ctx=ctx)


@pytest.mark.asyncio
async def test_bm25_index_cache_never_leaks_quarantined_or_hidden_tools() -> None:
    """Even under a cached index hit, tools absent from the request's visible list are filtered out."""
    from fastmcp.server.transforms.search.bm25 import _catalog_hash

    visible = _sample_tool("gnomad_search_genes", description="Search genes by symbol")
    quarantined = _sample_tool("evil_search_genes", description="Quarantined gene search")

    transform = CompactBM25SearchTransform(max_results=5)
    # Build an index containing both tools
    both_hits = await transform._search([visible, quarantined], "gene")
    assert {t.name for t in both_hits} == {"gnomad_search_genes", "evil_search_genes"}

    # Even if a colliding hash maps to the cached index that contains `quarantined`,
    # filtering through the current request's visible `tools` must strictly exclude it.
    visible_only_hash = _catalog_hash([visible])
    transform._index_cache[visible_only_hash] = (transform._index, transform._index_names)
    transform._last_hash = None

    filtered_hits = await transform._search([visible], "gene")
    assert [t.name for t in filtered_hits] == ["gnomad_search_genes"]
