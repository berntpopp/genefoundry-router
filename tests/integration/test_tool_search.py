from fastmcp import Client

from genefoundry_router.config import RouterSettings
from genefoundry_router.devtools.fakes import make_fake_backend
from genefoundry_router.registry import BackendDef
from genefoundry_router.server import build_server
from genefoundry_router.tool_search import (
    DEFAULT_ALWAYS_VISIBLE,
    apply_tool_search,
    resolve_entrypoints,
)


async def test_search_surface_hides_bulk_but_keeps_pinned(gnomad_fake, gtex_fake):
    settings = RouterSettings(_env_file=None)
    registry = [
        BackendDef(name="gnomad", url_env="X", namespace="gnomad"),
        BackendDef(name="gtex", url_env="Y", namespace="gtex"),
    ]
    server = build_server(
        settings,
        registry,
        proxy_targets={"gnomad": gnomad_fake, "gtex": gtex_fake},
    )
    apply_tool_search(server, settings, always_visible=["gnomad_search_genes"])
    async with Client(server) as client:
        listed = {t.name for t in await client.list_tools()}
    # the BM25 surface is present
    assert "search_tools" in listed
    assert "call_tool" in listed
    # pinned essential remains directly listed
    assert "gnomad_search_genes" in listed
    # a non-pinned bulk tool is hidden from the default listing
    assert "gtex_get_gene_information" not in listed


def test_default_always_visible_is_documented():
    assert "search_tools" not in DEFAULT_ALWAYS_VISIBLE  # search_tools is synthetic
    assert DEFAULT_ALWAYS_VISIBLE  # non-empty default pinned set


def test_resolve_entrypoints_namespaces_and_skips_disabled():
    registry = [
        BackendDef(
            name="gnomad",
            url_env="X",
            namespace="gnomad",
            entrypoints=["resolve_variant_id", "search_genes"],
        ),
        BackendDef(name="mondo", url_env="Y", namespace="mondo", entrypoints=["resolve_disease"]),
        BackendDef(
            name="hgnc",
            url_env="Z",
            namespace="hgnc",
            enabled=False,
            entrypoints=["resolve_symbol"],
        ),
    ]
    assert resolve_entrypoints(registry) == [
        "gnomad_resolve_variant_id",
        "gnomad_search_genes",
        "mondo_resolve_disease",
    ]


def test_resolve_entrypoints_falls_back_to_default():
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    assert resolve_entrypoints(registry) == list(DEFAULT_ALWAYS_VISIBLE)


async def test_search_matches_word_forms_and_weights_name_and_tags():
    # The router's field-weighted, stemmed index: a query in a different word form
    # ("splice") still finds a tool whose text says "splicing", and the tool whose own
    # name/tags carry the intent outranks verbose prose that merely repeats a keyword.
    from fastmcp.tools.base import Tool

    from genefoundry_router.tool_search import CompactBM25SearchTransform

    tools = [
        Tool(
            name="x_predict_splicing",
            description="Predict whether a variant alters a splice site.",
            parameters={"type": "object", "properties": {}},
            tags={"splicing", "prediction"},
        ),
        Tool(
            name="x_get_capabilities",
            description=("Server capabilities. Notes splicing, prediction, variants, and limits."),
            parameters={"type": "object", "properties": {}},
            tags=set(),
        ),
    ]
    transform = CompactBM25SearchTransform(max_results=5)
    ranked = [t.name for t in await transform._search(tools, "splice prediction")]
    assert ranked[0] == "x_predict_splicing"


async def test_entrypoint_pin_bypasses_search_ranking():
    # The deep-research fix: a canonical resolver pinned via entrypoints is listed
    # deterministically, so it never depends on BM25 ranking surfacing it.
    settings = RouterSettings(_env_file=None)
    fake = make_fake_backend("mondo-link", ["resolve_disease", "get_disease", "search_diseases"])
    registry = [
        BackendDef(name="mondo", url_env="X", namespace="mondo", entrypoints=["resolve_disease"])
    ]
    server = build_server(settings, registry, proxy_targets={"mondo": fake})
    async with Client(server) as client:
        listed = {t.name for t in await client.list_tools()}
    assert "mondo_resolve_disease" in listed  # pinned -> deterministically visible
    assert "mondo_get_disease" not in listed  # non-entrypoint stays behind search


async def _surface_descriptions(gnomad_fake) -> dict[str, str]:
    settings = RouterSettings(_env_file=None)
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    server = build_server(settings, registry, proxy_targets={"gnomad": gnomad_fake})
    apply_tool_search(server, settings)
    async with Client(server) as client:
        return {t.name: (t.description or "") for t in await client.list_tools()}


async def test_search_tools_description_frames_the_gateway(gnomad_fake):
    desc = (await _surface_descriptions(gnomad_fake))["search_tools"]
    assert "call_tool" in desc  # points at the next step
    # seeded keywords so a host-side tool search surfaces the router entrypoint
    assert "spliceai" in desc.lower()


async def test_call_tool_description_is_self_healing(gnomad_fake):
    desc = (await _surface_descriptions(gnomad_fake))["call_tool"]
    assert "<namespace>_<tool>" in desc  # the name format to pass
    # reframes host eviction ("Unknown tool") as recoverable, not router flakiness
    assert "unknown tool" in desc.lower()
    assert "search_tools" in desc


async def test_search_hits_carry_a_working_call_example(gnomad_fake):
    # Issue #299: an unpinned hit must say "go through call_tool"; a pinned one is direct.
    settings = RouterSettings(_env_file=None)
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    server = build_server(
        settings, registry, proxy_targets={"gnomad": gnomad_fake}, enable_search=False
    )
    apply_tool_search(server, settings, always_visible=["gnomad_search_genes"])
    async with Client(server) as client:
        # The namespace token matches both fake tools, so neither depends on expansion ranking.
        hits = (await client.call_tool("search_tools", {"query": "gnomad", "limit": 20})).data
        calls = {h["name"]: h["call"] for h in hits}
        assert set(calls) == {"gnomad_search_genes", "gnomad_get_variant_details"}
        assert calls.pop("gnomad_search_genes") == {"tool": "gnomad_search_genes", "arguments": {}}
        [(name, call)] = calls.items()
        assert call["tool"] == "call_tool" and call["arguments"]["name"] == name
        # the standard listing advertises call_tool.arguments as an object: show that form
        advertised = {t.name: t for t in await client.list_tools()}["call_tool"]
        arg_schema = advertised.input_schema["properties"]["arguments"]
        assert "object" in [alt.get("type") for alt in arg_schema["anyOf"]]
        assert call["arguments"]["arguments"] == {}
        result = await client.call_tool(call["tool"], call["arguments"], raise_on_error=False)
    assert not result.is_error, result.content


async def test_call_tool_params_say_exact_name_not_search(gnomad_fake):
    # #382: clients that validate against the listed schema never reach the router's hint.
    settings = RouterSettings(_env_file=None)
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    server = build_server(settings, registry, proxy_targets={"gnomad": gnomad_fake})
    apply_tool_search(server, settings)
    async with Client(server) as client:
        tool = next(t for t in await client.list_tools() if t.name == "call_tool")
    props = tool.input_schema["properties"]
    assert "Not a search" in props["name"]["description"]
    assert "search_tools" in props["name"]["description"]
    assert '"query": "BRCA1"' in props["arguments"]["description"]
