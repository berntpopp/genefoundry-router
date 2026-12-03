"""BM25 tool-search surface to control tool overload across the fleet.

The default FastMCP search serializer dumps each hit's full nested ``outputSchema``
plus its repeated ``_meta`` block — discovery, not use, became the dominant token
cost in Claude's usage reports (Finding 2). ``serialize_tools_compact`` keeps the
full ``inputSchema`` (the agent's argument contract) but collapses the output schema
to a one-line ``returns`` summary and drops ``_meta``. ``search_tools(query,
detail="full")`` restores the complete dump on demand.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import structlog
from fastmcp import FastMCP
from fastmcp.apps.config import is_model_visible
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.context import Context
from fastmcp.server.transforms.search.base import (
    _extract_searchable_text,
    serialize_tools_for_output_json,
)
from fastmcp.server.transforms.search.bm25 import (
    BM25SearchTransform,
    _BM25Index,
    _catalog_hash,
)
from fastmcp.tools.base import Tool
from pydantic import Field

from genefoundry_router.batch_tool import BATCH_TOOL_NAME, make_batch_tool
from genefoundry_router.community_search import CommunitySearch
from genefoundry_router.config import RouterSettings
from genefoundry_router.pinned_mode import (
    PinPolicy,
    SchemaMode,
    request_schema_mode,
    request_skills,
)
from genefoundry_router.registry import BackendDef, qualified_name
from genefoundry_router.schema_slim import slim_tool
from genefoundry_router.schema_strict import (
    needs_strict_cleanup,
    strip_strict_nulls,
    to_openai_strict_schema,
)
from genefoundry_router.search_expansion import (
    apply_namespace_diversity,
    expansion_texts,
    stem_text,
)
from genefoundry_router.search_rerank import Reranker, build_reranker
from genefoundry_router.skill_search import (
    SKILL_PREFIX,
    SKILL_TOOL,
    make_skill_tool,
    serve,
    skill_call_uri,
    skill_file_uris,
    skill_footer,
    skill_hit,
    skill_tools,
    skill_uri,
)

log = structlog.get_logger(__name__)

DetailLevel = Literal["compact", "full", "strict"]

# Pinned, always-listed essentials (namespaced gateway names). Spec §19 Q4 / Finding 7:
# the fleet's entry-point resolvers (symbol->ID, variant-ID normalization) that nearly
# every downstream call depends on — pinning them saves a search_tools round-trip on the
# most common first step. Every other tool is reachable via search_tools -> call_tool.
DEFAULT_ALWAYS_VISIBLE: list[str] = [
    "gnomad_resolve_variant_id",
    "gnomad_search_genes",
]

_MAX_RETURN_FIELDS = 12


# How many extra copies of the high-signal "field" tokens (tool name, un-namespaced
# leaf, and tags — which FastMCP's flat BM25 index ignores) to fold into the indexed
# document. Repetition raises those tokens' term-frequency so a query that matches a
# tool's OWN name/category ranks it above tools that merely mention the keyword in
# prose — the flat-index miss diagnosed in issue #3. Tuned via the discoverability
# benchmark (genefoundry_router/devtools/discoverability.py).
_FIELD_BOOST = 12

# A skill document (~60-90 tokens) is far shorter than a tool document (~300 without
# expansions), so BM25 length normalization would rank it above tools on any shared word.
# A neutral filler token pads it to this floor; tuned on the discoverability benchmark (#336).
_SKILL_DOC_TOKENS = 300  # ponytail: tuned for no-expansion docs (~300); with builtin expansions tools average ~546 tokens; derive from mean doc length if skills crowd tools

# call_tool's default FastMCP description ("Call a tool by name…") doesn't convey the
# namespaced name format or that a host's "Unknown tool" eviction is recoverable, so we
# override it (issue #3). Kept here as a constant so the override stays a one-liner.
_CALL_TOOL_DESCRIPTION = (
    "Invoke any federated tool by its full `<namespace>_<tool>` name "
    "(e.g. `spliceai_predict_splicing`), passing the tool's arguments as `arguments`. "
    "Get the exact name and inputSchema from a `search_tools` hit first if you don't "
    "already know them. You do NOT need to re-run any client/host-side tool search to "
    "call here: `search_tools` only returns data, and `call_tool` is always available "
    "on this server. If a call returns 'Unknown tool: <name>', your client dropped the "
    "definition from its loaded set — re-run `search_tools` to rediscover it and call "
    "again. That is recoverable, not a router failure."
)
# Param text is what schema-validating clients (inspect_ai) see before any call reaches us (#382).
_CALL_NAME_HELP = (
    'Exact tool name, e.g. "hgnc_resolve_symbol". '
    "Not a search: to find a tool, call search_tools(query=...) first."
)
_CALL_ARGS_HELP = 'The tool\'s own arguments as an object, e.g. {"query": "BRCA1"}.'


_PROJECTION_ATTRS = ("description", "tags", "meta", "annotations", "title", "icons", "execution")
_MAX_INDEX_CACHE = 4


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


class CompactBM25SearchTransform(BM25SearchTransform):
    """BM25 search whose ``search_tools`` defaults to a token-lean serialization.

    ``detail="full"`` returns the original full JSON dump (nested outputSchema + _meta)
    for the rare case an agent needs the complete output schema.

    Ranking has up to three stages: field-weighted, stemmed BM25 over each tool's text PLUS
    its offline ``expansions`` (index-only; see ``search_expansion``), then an optional
    ``reranker`` over the top ``rerank_pool`` BM25 hits (see ``search_rerank``), then the
    served cut to ``max_results`` — or the caller's ``limit``, capped at ``max_limit``
    (the larger of ``rerank_pool`` and ``max_results``, so a reranker scores every hit it
    serves). A reranker that fails or is skipped leaves the BM25 order.
    """

    def __init__(
        self,
        *,
        max_results: int = 5,
        always_visible: list[str] | None = None,
        expansions: Mapping[str, str] | None = None,
        reranker: Reranker | None = None,
        rerank_pool: int = 20,
        policy: PinPolicy | None = None,
        schema_mode: SchemaMode = "standard",
        skills: Sequence[Tool] = (),
        community: Sequence[BackendDef] = (),
    ) -> None:
        self.community = CommunitySearch(community)  # Federation v1 §7; empty on core
        self.policy = policy or PinPolicy(tuple(always_visible or ()))
        self.schema_mode = schema_mode
        depth = max(rerank_pool, max_results) if reranker is not None else max_results
        super().__init__(max_results=depth, always_visible=always_visible)
        self._projected: dict[tuple[str, str], tuple[Tool, Tool]] = {}
        self._index_cache: OrderedDict[str, tuple[_BM25Index, tuple[str, ...]]] = OrderedDict()
        self._index_names: tuple[str, ...] = ()
        self.served_results = max_results
        self.max_limit = max(rerank_pool, max_results)
        self.expansions = dict(expansions or {})
        self.reranker = reranker
        self._search_tool: Tool | None = None
        self._call_tool: Tool | None = None
        self._batch_tool: Tool | None = None
        self._skill_tool: Tool | None = None
        self.skills = list(skills)  # search-only pointer documents (#336)

    async def _ranked(
        self, tools: Sequence[Tool], query: str, limit: int | None = None
    ) -> tuple[list[Tool], dict[str, float] | None, bool]:
        """Served hits, reranker scores (``None`` when the BM25 order stands), and whether
        the hits are a low-confidence fallback because the floor dropped every candidate."""
        served = limit or self.served_results
        skills = self.skills if request_skills() else []  # X-GF-Skills: off (#368)
        names = {t.name for t in skills}
        depth = max(served * 3, self._max_results) + len(skills)  # room for diversity cap + skills
        if self.community:  # room for the community hits the cap drops
            depth += served
        shortlist = list(await self._search([*tools, *skills], query, depth=depth))
        if self.community:
            shortlist = self.community.cap(shortlist, served)
        if self.reranker is not None:
            ranked = await self.reranker.rerank(query, shortlist)
            if ranked is not None:
                scores = {t.name: score for t, score in ranked}
                above = [t for t, score in ranked if score >= self.reranker.min_score]
                kept = serve(above, served, names)
                if kept or not shortlist:
                    return kept, {t.name: scores[t.name] for t in kept}, False
                # Floor dropped all: serve the BM25 top ``served`` flagged ``low_confidence``,
                # not a bare [] that reads as "the fleet cannot do this" (#303).
                fallback = serve(shortlist, served, names)
                return fallback, {t.name: scores[t.name] for t in fallback}, True
        # Diversity cap activates on scaled/community catalogs (>400 tools) where Track D proved
        # +3.7 pp hit@5 under overlapping decoys while keeping core 344-tool rankings byte-stable.
        if self.community or len(tools) > 400:
            shortlist = apply_namespace_diversity(
                shortlist, query, served, skill_prefix=SKILL_PREFIX
            )
        return serve(shortlist, served, names), None, False

    def _make_search_tool(self) -> Tool:
        if self._search_tool is not None:
            return self._search_tool
        transform = self

        async def search_tools(
            query: Annotated[str, "Natural language query to search for tools"],
            detail: Annotated[
                DetailLevel,
                "compact (default): inputSchema + one-line returns; full: complete schemas; strict: OpenAI strict schemas",
            ] = "compact",
            limit: int = transform.served_results,  # bounds attached below
            ctx: Context = None,  # type: ignore[assignment]
        ) -> str | list[dict[str, Any]]:
            """Search the FEDERATED tool catalog and return matching tool definitions.

            genefoundry is a meta-router: this is the GATEWAY to its ~200 tools across
            the GeneFoundry fleet (genes, variants, diseases, phenotypes, expression,
            protein interactions, splicing prediction (spliceai), VEP consequence,
            ClinVar significance, literature, ontologies, …). Apart from ``call_tool``
            and a few pinned canonical resolvers, tools are not listed up front — so if
            a capability is not in your client's tool list, search for it HERE before
            concluding it is missing. Hits are ranked by relevance; each hit's
            ``name`` is the ``<namespace>_<tool>`` you then pass to ``call_tool``.
            Returns the top ``limit`` hits; lower ``limit`` to save context. Defaults to a
            compact form (full inputSchema + one-line ``returns``); pass
            ``detail="full"`` for the complete output schema or ``detail="strict"`` for
            OpenAI-compatible strict schemas with ``strict: True``. Hits marked
            ``low_confidence`` are only the closest candidates; an empty list means
            nothing matched. Either way, rephrase in domain terms before concluding a
            tool does not exist.
            """
            if detail not in ("compact", "full", "strict"):
                raise ToolError(
                    f"Invalid detail level '{detail}'. Expected one of: 'compact', 'full', 'strict'."
                )
            catalog = await transform.get_tool_catalog(ctx)
            results, relevance, low = await transform._ranked(catalog, query, limit)
            skills = {t.name for t in transform.skills}
            tools = [t for t in results if t.name not in skills]
            strict = request_schema_mode(transform.schema_mode) == "strict"
            if detail == "full":
                serialized = serialize_tools_for_output_json(tools)
            elif detail == "strict":
                serialized = serialize_tools_strict(tools)
            else:
                serialized = serialize_tools_compact(
                    tools, relevance, transform.policy.listed(), strict
                )
            rest = iter(serialized)  # skill hits keep their rank as resource pointers
            hits = [skill_hit(t, strict) if t.name in skills else next(rest) for t in results]
            for hit in hits if low else ():
                hit["low_confidence"] = True
            if transform.community:
                transform.community.label(hits, results)
            return hits

        # Bounds depend on this instance, and `from __future__ import annotations` defers
        # signature annotations to module scope — so attach the bounded type here.
        search_tools.__annotations__["limit"] = Annotated[
            int,
            Field(
                ge=1,
                le=self.max_limit,
                description="Max hits to return (each ~1-3 kB); lower it to save context",
            ),
        ]
        self._search_tool = Tool.from_function(fn=search_tools, name=self._search_tool_name)
        return self._search_tool

    async def transform_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        """Advertise the listed tools' standard schemas, OpenAI-strict ones (#293), or the
        pinned tools slimmed (``schema_slim``), per ``GF_SCHEMA_MODE`` / ``X-GF-Schema-Mode``.

        Only the listing changes: calls resolve the original tool, and
        :class:`StrictNullMiddleware` strips the ``null`` sentinels strict clients send.
        """
        listed = [
            *await super().transform_tools(tools),
            self._make_batch_tool(),
            *self._listed_skill_tool(),
        ]
        keep, pins = self.policy.listed(), self._always_visible  # #320: per-request pin mode
        shown = [t for t in listed if t.name not in pins or t.name in keep]
        mode = request_schema_mode(self.schema_mode)
        if mode == "strict":
            shown = [self._projection(mode, t) for t in shown]
        elif mode == "slim":  # byte-stable: name order, whatever order backends mounted in
            slim = [self._projection(mode, t) if t.name in keep else t for t in shown]
            shown = sorted(slim, key=lambda t: t.name)
        return shown

    def _listed_skill_tool(self) -> list[Tool]:
        """The ``skill`` meta-tool (#384), absent with no served skills or ``X-GF-Skills: off``."""
        if not self.skills or not request_skills():
            return []
        if self._skill_tool is None:
            self._skill_tool = make_skill_tool(self.skills, self._read_skill)
        return [self._skill_tool]

    def _make_batch_tool(self) -> Tool:
        if self._batch_tool is None:
            self._batch_tool = make_batch_tool(self._resolve_target)
        return self._batch_tool

    async def get_tool(self, name: str, call_next: Any, *, version: Any = None) -> Tool | None:
        if name == BATCH_TOOL_NAME:
            return self._make_batch_tool()
        if name == SKILL_TOOL:
            return next(iter(self._listed_skill_tool()), None)
        return await super().get_tool(name, call_next, version=version)

    async def _read_skill(self, uri: str | None, ctx: Context) -> Any:
        """A served skill file's text (SKILL.md + router footer), or ``None`` (#368, #370)."""
        skill = next((t for t in self.skills if uri in skill_file_uris(t)), None)
        if skill is None or uri is None:
            return None
        text = (await ctx.read_resource(uri)).contents[0].content
        if uri == skill_uri(skill.name) and isinstance(text, str):
            text += skill_footer(skill)
        return text

    def _projection(self, mode: SchemaMode, tool: Tool) -> Tool:
        """Strict or slim projection, cached across Namespace shallow copies (#232)."""
        cached = self._projected.get((mode, tool.name))
        if cached is not None:
            src, projected = cached
            if (
                src.parameters is tool.parameters
                and src.output_schema is tool.output_schema
                and all(getattr(src, a) == getattr(tool, a) for a in _PROJECTION_ATTRS)
            ):
                return projected
        if mode == "slim":
            projected = slim_tool(tool, self.policy.slim_keep.get(tool.name))
        else:
            params = to_openai_strict_schema(tool.parameters or {})
            projected = tool.model_copy(update={"parameters": params})
        self._projected[(mode, tool.name)] = (tool, projected)
        return projected

    async def _resolve_target(self, ctx: Context, name: str) -> Tool | None:
        target: Tool | None = await ctx.fastmcp.get_tool(name)
        return target if target is not None and is_model_visible(target) else None

    def _make_call_tool(self) -> Tool:
        """Direct single-tool dispatch with self-healing description and strict-null stripping."""
        if self._call_tool is None:
            transform = self

            async def call_tool(
                name: Annotated[str, _CALL_NAME_HELP],
                arguments: Annotated[dict[str, Any] | None, _CALL_ARGS_HELP] = None,
                ctx: Context = None,  # type: ignore[assignment]
            ) -> Any:
                text = await transform._read_skill(skill_call_uri(name, arguments), ctx)
                if text is not None:  # tools-only clients (#368, #370)
                    return text
                if name in {transform._call_tool_name, transform._search_tool_name}:
                    raise ValueError(
                        f"'{name}' is a synthetic search tool and cannot be called via the call_tool proxy"
                    )
                if name == SKILL_TOOL:
                    raise NotFoundError(f"Unknown tool: {name!r}")
                target = await transform._resolve_target(ctx, name)
                if target is None:
                    raise NotFoundError(f"Unknown tool: {name!r}")
                if isinstance(target.parameters, dict) and needs_strict_cleanup(arguments):
                    arguments = strip_strict_nulls(arguments, target.parameters)
                return await ctx.fastmcp.call_tool(name, arguments)

            self._call_tool = Tool.from_function(
                fn=call_tool, name=self._call_tool_name, description=_CALL_TOOL_DESCRIPTION
            )
        return self._call_tool

    def _searchable_text(self, tool: Tool) -> str:
        """Field-weighted, stemmed index document (name/leaf/tags boosted + offline expansion)."""
        if tool.name.startswith(SKILL_PREFIX):
            text = stem_text(f"{tool.name.replace('-', ' ')} {tool.description}")
            return text + " skillpad" * max(0, _SKILL_DOC_TOKENS - len(text.split()))
        leaf = tool.name.split("_", 1)[-1] if "_" in tool.name else tool.name
        if self.community and self.community.backend_of(tool):
            fields = " ".join([tool.name, leaf, leaf.replace("_", " ")])
            return self.community.document(tool, f" {fields}" * _FIELD_BOOST, stem_text)
        fields = stem_text(" ".join([tool.name, leaf, leaf.replace("_", " "), *sorted(tool.tags)]))
        expansion = stem_text(self.expansions.get(tool.name, ""))
        base = stem_text(_extract_searchable_text(tool))
        return f"{base}{f' {fields}' * _FIELD_BOOST} {expansion}".strip()

    async def _search(
        self, tools: Sequence[Tool], query: str, depth: int | None = None
    ) -> Sequence[Tool]:
        """Field-weighted, stemmed BM25 with bounded catalog-hash cache (no X-GF-Skills thrash)."""
        current_hash = _catalog_hash(tools)
        if current_hash != self._last_hash:
            cached = self._index_cache.get(current_hash)
            if cached is not None:
                self._index_cache.move_to_end(current_hash)
                self._index, self._index_names = cached
            else:
                documents = [self._searchable_text(t) for t in tools]
                new_index = (
                    self.community.index(self._index.k1, self._index.b, tools)
                    if self.community
                    else _BM25Index(self._index.k1, self._index.b)
                )
                new_index.build(documents)
                names = tuple(t.name for t in tools)
                self._index, self._index_names = new_index, names
                self._index_cache[current_hash] = (new_index, names)
                if len(self._index_cache) > _MAX_INDEX_CACHE:
                    self._index_cache.popitem(last=False)
            self._last_hash = current_hash
        indices = self._index.query(stem_text(query), depth or self._max_results)
        by_name = {t.name: t for t in tools}
        return [by_name[name] for i in indices if (name := self._index_names[i]) in by_name]


def resolve_entrypoints(registry: list[BackendDef]) -> list[str]:
    """Namespaced canonical-resolver tools to pin, from each enabled backend's
    ``entrypoints``. Pinned tools are listed directly (bypassing initial BM25 search
    to be immediately visible) and are also included in search results. Falls back
    to ``DEFAULT_ALWAYS_VISIBLE`` when no backend declares any.
    """
    pins = [
        qualified_name(b.namespace, leaf) for b in registry if b.enabled for leaf in b.entrypoints
    ]
    return pins or list(DEFAULT_ALWAYS_VISIBLE)


def slim_keep(registry: list[BackendDef]) -> dict[str, list[str]]:
    """Namespaced servers.yaml ``slim_keep`` allowlists of the enabled backends."""
    return {
        qualified_name(b.namespace, leaf): keep
        for b in registry
        if b.enabled
        for leaf, keep in b.slim_keep.items()
    }


def pin_policy(registry: list[BackendDef], settings: RouterSettings) -> PinPolicy:
    """The pinned names per mode for ``registry``, defaulting to ``GF_PINNED_MODE``."""
    return PinPolicy(
        tuple(resolve_entrypoints(registry)),
        tuple(settings.GF_PINNED_MINIMAL),
        settings.GF_PINNED_MODE,
        slim_keep(registry),
    )


def listed_pins(registry: list[BackendDef], settings: RouterSettings) -> frozenset[str]:
    """Pinned names the server-default ``GF_PINNED_MODE`` lists (the static instructions)."""
    return pin_policy(registry, settings).listed(settings.GF_PINNED_MODE)


def apply_tool_search(
    server: FastMCP,
    settings: RouterSettings,
    always_visible: list[str] | None = None,
    slim_keep: Mapping[str, Sequence[str]] | None = None,
    community: Sequence[BackendDef] = (),
) -> CompactBM25SearchTransform:
    """Replace the full tool listing with search_tools + call_tool + pinned tools.

    Which pins are listed follows ``GF_PINNED_MODE`` or the request's header (#320)."""
    pinned = always_visible if always_visible is not None else DEFAULT_ALWAYS_VISIBLE
    policy = PinPolicy(
        tuple(pinned), tuple(settings.GF_PINNED_MINIMAL), settings.GF_PINNED_MODE, slim_keep or {}
    )
    expansions = expansion_texts(settings.GF_SEARCH_EXPANSIONS)
    reranker = build_reranker(settings)
    transform = CompactBM25SearchTransform(
        max_results=settings.GF_SEARCH_MAX_RESULTS,
        always_visible=policy.all(),
        expansions=expansions,
        reranker=reranker,
        rerank_pool=settings.GF_SEARCH_RERANK_POOL,
        policy=policy,
        schema_mode=settings.GF_SCHEMA_MODE,
        skills=skill_tools(Path(settings.GF_SKILLS_DIR)),
        community=community,
    )
    server.add_transform(transform)
    log.info(
        "tool_search_enabled",
        max_results=settings.GF_SEARCH_MAX_RESULTS,
        pinned=pinned,
        pinned_mode=settings.GF_PINNED_MODE,
        schema_mode=settings.GF_SCHEMA_MODE,
        expanded_tools=len(expansions),
        rerank=settings.GF_SEARCH_RERANK,
        rerank_host=urlsplit(reranker.config.url).hostname if reranker else None,
    )
    return transform
