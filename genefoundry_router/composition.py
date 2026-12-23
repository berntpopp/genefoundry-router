"""Build per-backend proxies and mount them with a namespace."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from typing import Any
from weakref import WeakKeyDictionary, WeakSet

import httpx2
import structlog
from fastmcp import FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import (
    ClientFactoryT,
    ProxyClient,
    ProxyProvider,
)
from fastmcp.tools import Tool

from genefoundry_router import community_breaker, community_guard
from genefoundry_router.cache_codec import clone_exception
from genefoundry_router.egress import check_community_url, community_httpx_client_factory
from genefoundry_router.observability import set_backend_up
from genefoundry_router.registry import BackendDef

log = structlog.get_logger(__name__)

DEFAULT_CACHE_TTL = 300
# Generous default so legitimately slow backends (e.g. spliceai cold ~60s) are not cut
# off, while still bounding an indefinite hang. Overridable via GF_BACKEND_TIMEOUT.
DEFAULT_BACKEND_TIMEOUT = 120.0
# Federation v1 §4: a community harvest is bounded so an unreachable backend cannot hold
# up startup or a poll.
COMMUNITY_HARVEST_TIMEOUT = 5.0

force_tool_refresh: ContextVar[bool] = ContextVar("force_tool_refresh", default=False)
# True while the startup harvest is still retrying (#325): a backend booting alongside the
# router is expected to be down, so its list failure is a warning, not an ERROR.
harvest_settling: ContextVar[bool] = ContextVar("harvest_settling", default=False)
_request_tool_cache: ContextVar[dict[str, Tool | None] | None] = ContextVar(
    "_request_tool_cache", default=None
)


class RequestToolCacheMiddleware(Middleware):
    """Memoize ``server.get_tool()`` across middlewares within a single ``tools/call``."""

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        if _request_tool_cache.get() is not None:
            return await call_next(context)
        token = _request_tool_cache.set({})
        try:
            return await call_next(context)
        finally:
            _request_tool_cache.reset(token)


class RouterFastMCP(FastMCP):
    """FastMCP server with per-request ``get_tool()`` memoization to avoid 30-provider fan-outs."""

    async def get_tool(self, name: str, version: Any = None) -> Tool | None:
        cache = _request_tool_cache.get()
        if cache is not None and version is None and name in cache:
            return cache[name]
        if (
            version is None
            and self._get_injected_tool(name) is None
            and await super(FastMCP, self).get_tool(name) is None
        ):
            # Avoid FastMCP.get_tool()'s 30-provider list_tools() fallback on unknown tools.
            # shortcut: assumes proxied tools have no multi-version fallback
            tool: Tool | None = None
        else:
            tool = await super().get_tool(name, version)
        if cache is not None and version is None:
            cache[name] = tool
        return tool

    async def get_tool_by_hash(
        self, tool_hash: str, tool_name: str, version: Any = None
    ) -> Tool | None:
        # Hashed lookup resolves through get_tool() with an active identity filter; bypass cache.
        token = _request_tool_cache.set(None)
        try:
            return await super().get_tool_by_hash(tool_hash, tool_name, version)
        finally:
            _request_tool_cache.reset(token)


_loop_transports: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx2.AsyncHTTPTransport] = (
    WeakKeyDictionary()
)
_shared_upstream_transport: httpx2.AsyncHTTPTransport | None = None
_client_pools: WeakSet[_UpstreamClientPool] = WeakSet()
_closing: set[asyncio.Task[None]] = set()
_MAX_POOLED_CLIENTS = 4
_POOLED_CLIENT_IDLE_TTL = 120.0


class _PooledProxyClient(ProxyClient):
    """Exclusive-ownership ProxyClient that keeps its initialized HTTP session in an idle pool."""

    def __init__(self, *args: Any, _pool: _UpstreamClientPool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pool = _pool
        self._base_held = False

    async def __aenter__(self) -> _PooledProxyClient:
        if not self._base_held:
            # First use: acquire a base hold so exiting the caller's `async with` leaves
            # refcount == 1 (initialized HTTP MCP session stays alive in the idle pool).
            await super().__aenter__()
            self._base_held = True
        await super().__aenter__()
        return self

    async def release_base_hold(self) -> None:
        if self._base_held:
            self._base_held = False
            with contextlib.suppress(Exception):
                await self.close()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await super().__aexit__(exc_type, exc_val, exc_tb)
        if exc_type is None and self._base_held and self.is_connected():
            if not self._pool.release(self):
                await self.release_base_hold()
        else:
            await self.release_base_hold()


class _UpstreamClientPool:
    """Per-backend synchronous idle pool of initialized HTTP ProxyClients (exclusive per caller)."""

    def __init__(self, factory: Any, *, max_idle: int = _MAX_POOLED_CLIENTS) -> None:
        self._factory = factory
        self._max_idle = max_idle
        self._idle: deque[tuple[float, _PooledProxyClient]] = deque()
        _client_pools.add(self)

    def acquire(self) -> ProxyClient:
        now = time.monotonic()
        stale: list[_PooledProxyClient] = []
        while self._idle:
            ts, client = self._idle.pop()
            if now - ts <= _POOLED_CLIENT_IDLE_TTL and client.is_connected():
                for s in stale:
                    self._schedule_close(s)
                return client
            stale.append(client)
        for s in stale:
            self._schedule_close(s)
        fresh: ProxyClient = self._factory(self)
        return fresh

    @staticmethod
    def _schedule_close(client: _PooledProxyClient) -> None:
        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(client.release_base_hold())
            _closing.add(task)  # the loop holds only a weak reference to a task
            task.add_done_callback(_closing.discard)

    def release(self, client: _PooledProxyClient) -> bool:
        if len(self._idle) >= self._max_idle:
            return False
        self._idle.append((time.monotonic(), client))
        return True

    async def aclose(self) -> None:
        while self._idle:
            _, client = self._idle.pop()
            await client.release_base_hold()


def _new_upstream_transport() -> httpx2.AsyncHTTPTransport:
    return httpx2.AsyncHTTPTransport(
        limits=httpx2.Limits(max_connections=100, max_keepalive_connections=25),
    )


def get_shared_upstream_transport() -> httpx2.AsyncHTTPTransport:
    """Return or initialize the shared upstream HTTP connection pool for the current loop."""
    global _shared_upstream_transport
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        if _shared_upstream_transport is None:
            _shared_upstream_transport = _new_upstream_transport()
        return _shared_upstream_transport
    pool = _loop_transports.get(loop)
    if pool is None:
        pool = _new_upstream_transport()
        _loop_transports[loop] = pool
    _shared_upstream_transport = pool
    return pool


async def close_shared_upstream_transport() -> None:
    """Async helper for server shutdown to close pooled upstream clients and transport pool."""
    global _shared_upstream_transport
    for client_pool in list(_client_pools):
        await client_pool.aclose()
    loop = asyncio.get_running_loop()
    pool = _loop_transports.pop(loop, None)
    if pool is not None:
        await pool.aclose()
    if _shared_upstream_transport is not None and _shared_upstream_transport is not pool:
        await _shared_upstream_transport.aclose()
    _shared_upstream_transport = None


class _BorrowedTransport(httpx2.AsyncBaseTransport):
    """Non-closing wrapper around a shared httpx2.AsyncHTTPTransport pool.

    Prevents per-call AsyncClient.aclose() from terminating the connection pool.
    """

    def __init__(self, pool: httpx2.AsyncHTTPTransport) -> None:
        self.pool = pool

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await self.pool.handle_async_request(request)

    async def aclose(self) -> None:
        # No-op: the server lifespan owns and closes the pool via close_shared_upstream_transport.
        pass


def default_httpx_client_factory(
    pool: httpx2.AsyncHTTPTransport | None = None,
) -> Any:
    """Build an httpx client factory borrowing from a shared transport pool."""

    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        transport_pool = pool if pool is not None else get_shared_upstream_transport()
        kwargs["follow_redirects"] = False
        kwargs.setdefault("trust_env", False)
        kwargs.setdefault("timeout", httpx2.Timeout(30.0, read=300.0))
        return httpx2.AsyncClient(
            transport=_BorrowedTransport(transport_pool),
            **kwargs,
        )

    return factory


class CachedProxyProvider(ProxyProvider):
    """ProxyProvider that caches tools/list results and protects against thundering herds."""

    def __init__(
        self,
        client_factory: ClientFactoryT,
        cache_ttl: float | None = None,
        backend: BackendDef | None = None,
    ) -> None:
        super().__init__(client_factory, cache_ttl=cache_ttl)
        self._refresh_lock = asyncio.Lock()
        self._last_failure: tuple[float, Exception] | None = None  # (finished at, error)
        self._backend = backend

    def _fresh_cached_tools(self) -> list[Tool] | None:
        entry = self._tools_cache
        if entry is not None and entry.is_fresh(self._cache_ttl):
            # Shallow copy isolates top-level fields without deep-copying read-only schemas.
            return [t.model_copy() for t in entry.items]
        return None

    async def _list_tools(self) -> Sequence[Tool]:
        if not force_tool_refresh.get() and (cached := self._fresh_cached_tools()) is not None:
            return cached
        arrived = time.monotonic()
        async with self._refresh_lock:
            if not force_tool_refresh.get() and (cached := self._fresh_cached_tools()) is not None:
                return cached
            if self._last_failure is not None and self._last_failure[0] >= arrived:
                # Queued behind a refresh that just failed: share its answer. Retrying one by
                # one makes N waiters on a hung backend wait N upstream timeouts.
                raise clone_exception(self._last_failure[1])
            community = self._backend is not None and self._backend.trust == "community"
            try:
                if community:
                    tools = await asyncio.wait_for(super()._list_tools(), COMMUNITY_HARVEST_TIMEOUT)
                else:
                    tools = await super()._list_tools()
            except Exception as exc:
                # Cleared only now: a valid listing keeps serving while a refresh is in flight.
                self._tools_cache = None
                self._last_failure = (time.monotonic(), exc)
                # Issue #266: a mid-life list failure silently dropped the backend's tools and
                # call_tool said not_found; record it so the guard can say unavailable.
                if self._backend is not None:
                    set_backend_up(self._backend, up=False, tools=0)
                    (log.warning if harvest_settling.get() else log.error)(
                        "backend_list_failed",
                        namespace=self._backend.namespace,
                        error_type=type(exc).__name__,
                    )
                raise
            if self._backend is not None and self._backend.trust == "community":
                try:
                    tools = community_guard.harden_tools(
                        tools, self._backend.namespace, self._backend
                    )
                except Exception:
                    set_backend_up(self._backend, up=False, tools=0)
                    self._tools_cache = None
                    raise
            if self._backend is not None:
                set_backend_up(self._backend, up=bool(tools), tools=len(tools))
            if community:
                from genefoundry_router.runtime_drift import check_community_harvest

                # Before any tool is served: raw upstream definitions vs the reviewed pin.
                check_community_harvest(self._backend.namespace, tools)  # type: ignore[union-attr]
            return [t.model_copy() for t in tools]


def _observe_http_errors(
    factory: Any,
    namespace: str,
    on_data_version: Callable[[str, str], None] | None = None,
) -> Any:
    """Log non-2xx HTTP statuses (#325) and propagate ``X-GF-Data-Version`` to cache."""

    async def hook(response: httpx2.Response) -> None:
        if response.status_code >= 400:
            log.warning("backend_http_error", namespace=namespace, status=response.status_code)
        if on_data_version is not None:
            ver = (response.headers.get("x-gf-data-version") or "").strip()
            if ver:
                on_data_version(namespace, ver)

    def observed(**kwargs: Any) -> httpx2.AsyncClient:
        client: httpx2.AsyncClient = factory(**kwargs)
        client.event_hooks["response"].append(hook)
        return client

    return observed


def make_proxy_client(
    target: Any,
    timeout: float | None = None,
    service_token: str | None = None,
    httpx_client_factory: Any | None = None,
    namespace: str | None = None,
    _pool: _UpstreamClientPool | None = None,
    on_data_version: Callable[[str, str], None] | None = None,
) -> ProxyClient:
    """Build the router's upstream proxy client with caller-token forwarding DISABLED.

    R1.6 — confused-deputy / token-passthrough invariant. fastmcp's ``ProxyClient``
    defaults ``forward_incoming_headers=True``, and its HTTP transport
    explicitly re-includes ``authorization`` (which ``get_http_headers`` would otherwise
    strip) — i.e. the caller's bearer token would be forwarded to every backend. The
    router connects to backends on its OWN connection and forwards NOTHING from the
    caller; if a backend ever needs auth, give the proxy its own service credential.

    Also applies an outbound ``timeout`` so a hung/slow backend cannot stall the router.
    Safe for in-process targets too: non-HTTP transports lack the flag and are left as-is.
    """
    transport_target = target
    if isinstance(target, str):
        factory = (
            httpx_client_factory
            if httpx_client_factory is not None
            else default_httpx_client_factory()
        )
        if namespace is not None:
            factory = _observe_http_errors(factory, namespace, on_data_version=on_data_version)
        transport_target = StreamableHttpTransport(
            target,
            headers={"Authorization": f"Bearer {service_token}"} if service_token else None,
            httpx_client_factory=factory,
        )
    # fastmcp 4 moved the flag from the transport to the client's TransportOptions;
    # pass it at construction so no attribute probe can silently no-op.
    cls: type[ProxyClient] = _PooledProxyClient if _pool is not None else ProxyClient
    extra: dict[str, Any] = {"_pool": _pool} if _pool is not None else {}
    if timeout is None:
        return cls(transport_target, forward_incoming_headers=False, **extra)
    return cls(transport_target, timeout=timeout, forward_incoming_headers=False, **extra)


def _register_via_provider(
    server: FastMCP,
    backend: BackendDef,
    target: Any | None,
    timeout: float | None,
    httpx_client_factory: Any | None = None,
    on_data_version: Callable[[str, str], None] | None = None,
) -> None:
    """Register a CachedProxyProvider honoring backend.cache_ttl / cache_ttl_s."""
    proxy_target = target if target is not None else backend.url
    if proxy_target is None:
        raise ValueError(f"backend {backend.name!r} has no URL to proxy")
    ttl = getattr(backend, "cache_ttl_s", None)
    if ttl is None:
        ttl = getattr(backend, "cache_ttl", DEFAULT_CACHE_TTL)
    if ttl is None:
        ttl = DEFAULT_CACHE_TTL
    if httpx_client_factory is None and backend.trust == "community":
        httpx_client_factory = community_httpx_client_factory()
    if backend.trust == "community":
        community_breaker.get(backend.namespace, backend.timeout or community_breaker.TOTAL_TIMEOUT)
        httpx_client_factory = community_guard.cap_responses(
            httpx_client_factory, backend.namespace
        )
    if isinstance(proxy_target, str) and backend.trust != "community":
        pool = _UpstreamClientPool(
            lambda p: make_proxy_client(
                proxy_target,
                timeout,
                service_token=backend.service_token,
                httpx_client_factory=httpx_client_factory,
                namespace=backend.namespace,
                _pool=p,
                on_data_version=on_data_version,
            )
        )
        client_factory: ClientFactoryT = pool.acquire
    else:
        client_factory = lambda: make_proxy_client(  # noqa: E731
            proxy_target,
            timeout,
            service_token=backend.service_token,
            httpx_client_factory=httpx_client_factory,
            namespace=backend.namespace,
            on_data_version=on_data_version,
        )
    provider = CachedProxyProvider(
        client_factory=client_factory,
        cache_ttl=float(ttl),
        backend=backend,
    )
    server.add_provider(provider, namespace=backend.namespace)


def register_backend(
    server: FastMCP,
    backend: BackendDef,
    proxy_target: Any | None = None,
    timeout: float | None = None,
    httpx_client_factory: Any | None = None,
    on_data_version: Callable[[str, str], None] | None = None,
) -> None:
    """Mount a backend under its namespace using CachedProxyProvider.

    Tools surface as ``<namespace>_<tool>``. ``timeout`` bounds upstream calls (R1.6 the
    proxy client also disables caller-token forwarding). Normalization transforms extend
    this; the async normalization pass runs from the lifespan.
    """
    if backend.trust == "community" and proxy_target is None and backend.url is not None:
        try:
            check_community_url(backend.url)  # load-time check; connect time is what holds
        except ValueError as exc:
            log.warning("backend_skipped", backend=backend.name, reason=str(exc))
            return
    extra: dict[str, Any] = {}
    if httpx_client_factory is not None:
        extra["httpx_client_factory"] = httpx_client_factory
    if on_data_version is not None:
        extra["on_data_version"] = on_data_version
    _register_via_provider(server, backend, proxy_target, timeout, **extra)
    ttl = getattr(backend, "cache_ttl_s", None) or getattr(backend, "cache_ttl", DEFAULT_CACHE_TTL)
    log.info(
        "backend_mounted",
        backend=backend.name,
        namespace=backend.namespace,
        cache_ttl=ttl,
    )
