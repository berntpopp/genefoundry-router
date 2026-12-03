"""Unit tests for MCP Transport Standard v1 conformance probe."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from genefoundry_router.conformance import (
    FOREIGN_ORIGIN,
    Report,
    _parse_body,
    check_sse_rejected,
    run_probe,
)


def test_conformance_files_are_byte_identical() -> None:
    root = Path(__file__).resolve().parents[2]
    router_probe = (root / "genefoundry_router" / "conformance.py").read_bytes()
    docs_probe = (root / "docs" / "conformance" / "conformance.py").read_bytes()
    assert router_probe == docs_probe, (
        "genefoundry_router/conformance.py and docs/conformance/conformance.py drifted"
    )


def test_parse_body_valid_json() -> None:
    resp = httpx.Response(200, json={"result": {"serverInfo": {"name": "test"}}})
    assert _parse_body(resp) == {"result": {"serverInfo": {"name": "test"}}}


def test_parse_body_malformed_json() -> None:
    resp = httpx.Response(200, text="not-json{", headers={"content-type": "application/json"})
    assert _parse_body(resp) == {}


def test_parse_body_non_dict_json() -> None:
    resp = httpx.Response(200, text="[1, 2, 3]", headers={"content-type": "application/json"})
    assert _parse_body(resp) == {}

    resp2 = httpx.Response(200, text='"hello"', headers={"content-type": "application/json"})
    assert _parse_body(resp2) == {}

    resp3 = httpx.Response(200, text="null", headers={"content-type": "application/json"})
    assert _parse_body(resp3) == {}


def test_parse_body_sse_stream() -> None:
    sse_text = 'event: message\ndata: {"result": {"ok": true}}\n\n'
    resp = httpx.Response(200, text=sse_text, headers={"content-type": "text/event-stream"})
    assert _parse_body(resp) == {"result": {"ok": True}}


def test_parse_body_sse_malformed() -> None:
    sse_text = "event: message\ndata: not-json\n\n"
    resp = httpx.Response(200, text=sse_text, headers={"content-type": "text/event-stream"})
    assert _parse_body(resp) == {}


def test_parse_body_sse_empty() -> None:
    resp = httpx.Response(200, text="", headers={"content-type": "text/event-stream"})
    assert _parse_body(resp) == {}


def test_check_sse_rejected_streaming_and_token() -> None:
    seen_headers: dict[str, str] = {}
    stream_closed = False

    class NeverReadStream(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            raise AssertionError("SSE stream body must not be read")

        def close(self) -> None:
            nonlocal stream_closed
            stream_closed = True

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({k.lower(): v for k, v in request.headers.items()})
        assert request.method == "GET"
        assert request.url.path == "/mcp"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=NeverReadStream(),
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        rep = Report("http://test", "test-server", "stateless")
        ok = check_sse_rejected(client, "http://test", rep, token="secret-token")  # noqa: S106
        assert ok is True
        assert rep.conformant is True
        assert stream_closed is True
        assert seen_headers.get("accept") == "text/event-stream"
        assert seen_headers.get("authorization") == "Bearer secret-token"


def test_check_sse_rejected_fails_on_307() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "http://redirected"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        rep = Report("http://test", "test-server", "stateless")
        ok = check_sse_rejected(client, "http://test", rep)
        assert ok is False
        assert not rep.conformant
        assert any("GET /mcp does not 307" in f for f in rep.failed)


def test_run_probe_with_service_token() -> None:
    auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_headers.append(request.headers.get("authorization"))
        if request.headers.get("origin") == FOREIGN_ORIGIN:
            return httpx.Response(403)
        if request.url.path == "/mcp":
            if request.method == "POST":
                body = json.loads(request.read())
                if body.get("method") == "initialize":
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "result": {"serverInfo": {"name": "srv"}},
                        },
                        headers={"content-type": "application/json"},
                    )
                if body.get("method") == "tools/list":
                    if request.headers.get("mcp-protocol-version") == "1999-01-01":
                        return httpx.Response(400)
                    return httpx.Response(
                        200,
                        json={"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "t1"}]}},
                        headers={"content-type": "application/json"},
                    )
            return httpx.Response(200)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "version": "1.0", "transport": "http"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with patch("httpx.Client", return_value=httpx.Client(transport=transport)):
        rep = run_probe(
            "http://test",
            expected_name="srv",
            tier="stateless",
            service_token="my-token",  # noqa: S106
        )
        assert rep.conformant is True
        assert all(h == "Bearer my-token" for h in auth_headers if h is not None)


def test_run_probe_require_auth_remains_anonymous() -> None:
    auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_headers.append(request.headers.get("authorization"))
        return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="mcp"'})

    transport = httpx.MockTransport(handler)
    with patch("httpx.Client", return_value=httpx.Client(transport=transport)):
        rep = run_probe(
            "http://test",
            expected_name="srv",
            tier="stateless",
            require_auth=True,
            service_token="secret",  # noqa: S106
        )
        assert rep.conformant is True
        assert all(h is None for h in auth_headers)


def test_run_probe_null_result_tolerated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mcp":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": None},
                headers={"content-type": "application/json"},
            )
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "version": "1.0", "transport": "http"})
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    with patch("httpx.Client", return_value=httpx.Client(transport=transport)):
        rep = run_probe("http://test", expected_name="srv", tier="stateless")
        # Should not crash with AttributeError, but fail on checks
        assert not rep.conformant


def _origin_server(allowed: set[str], *, validate: bool = True) -> httpx.MockTransport:
    """A fake backend that is conformant except for how it treats the Origin header."""

    def handler(request: httpx.Request) -> httpx.Response:
        origin = request.headers.get("origin")
        if validate and origin is not None and origin not in allowed:
            return httpx.Response(403, json={"error": "forbidden origin"})
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "version": "1.0", "transport": "http"})
        if request.method == "GET":
            return httpx.Response(405)
        if request.headers.get("mcp-protocol-version") == "1999-01-01":
            return httpx.Response(400)
        result: dict[str, Any] = {"serverInfo": {"name": "srv"}, "tools": [{"name": "t1"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    return httpx.MockTransport(handler)


def _probe_origin(transport: httpx.MockTransport, allowed_origin: str | None) -> Report:
    with patch("httpx.Client", return_value=httpx.Client(transport=transport)):
        return run_probe(
            "http://test", expected_name="srv", tier="stateless", allowed_origin=allowed_origin
        )


def test_origin_validating_server_is_conformant() -> None:
    rep = _probe_origin(_origin_server({"https://srv.example"}), "https://srv.example")
    assert rep.conformant, rep.failed
    for label in (
        "POST /mcp without Origin → 200",
        "foreign Origin → 403",
        "OPTIONS /mcp foreign Origin → 403 (no ACAO)",
        "allowed Origin 'https://srv.example' → 200",
    ):
        assert label in rep.passed


def test_server_ignoring_origin_fails_the_foreign_origin_check() -> None:
    rep = _probe_origin(_origin_server(set(), validate=False), None)
    assert rep.failed == [
        "foreign Origin → 403 — got 200",
        "OPTIONS /mcp foreign Origin → 403 (no ACAO) — got 200",
    ]


def test_cors_outside_origin_guard_fails_options_preflight_check() -> None:
    """Catches CORSMiddleware placed outside HostOriginGuardMiddleware (OPTIONS 200/400 or ACAO)."""

    def _preflight_server(
        status: int, headers: dict[str, str] | None = None
    ) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            origin = request.headers.get("origin")
            if request.method == "OPTIONS" and origin == FOREIGN_ORIGIN:
                return httpx.Response(status, headers=headers or {})
            if origin == FOREIGN_ORIGIN:
                return httpx.Response(403, json={"error": "forbidden origin"})
            if request.url.path == "/health":
                return httpx.Response(
                    200, json={"status": "ok", "version": "1.0", "transport": "http"}
                )
            if request.method == "GET":
                return httpx.Response(405)
            if request.headers.get("mcp-protocol-version") == "1999-01-01":
                return httpx.Response(400)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"serverInfo": {"name": "srv"}, "tools": [{"name": "t1"}]},
                },
            )

        return httpx.MockTransport(handler)

    # Case 1: CORSMiddleware intercepts OPTIONS preflight with 400 (instead of guard's 403)
    rep_400 = _probe_origin(_preflight_server(400), None)
    assert not rep_400.conformant
    assert rep_400.failed == ["OPTIONS /mcp foreign Origin → 403 (no ACAO) — got 400"]

    # Case 2: OPTIONS returns 403 but leaks Access-Control-Allow-Origin
    rep_acao = _probe_origin(
        _preflight_server(403, {"Access-Control-Allow-Origin": FOREIGN_ORIGIN}), None
    )
    assert not rep_acao.conformant
    assert any(
        "OPTIONS /mcp foreign Origin → 403 (no ACAO)" in f and "Access-Control-Allow-Origin" in f
        for f in rep_acao.failed
    )


def test_server_refusing_its_allowed_origin_fails() -> None:
    rep = _probe_origin(_origin_server(set()), "https://srv.example")
    assert rep.failed == ["allowed Origin 'https://srv.example' → 200 — got 403"]


def test_edge_refusing_every_request_earns_no_origin_pass() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(403, text="<html>"))
    rep = _probe_origin(transport, "https://srv.example")
    assert not rep.conformant
    assert not any("Origin →" in label for label in rep.passed)
