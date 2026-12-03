"""MCP Transport & Session Standard v1 — conformance probe.

Self-contained (httpx only). Vendored into every -link repo's tests/conformance/
and used by the router. Run against a live server:

    python -m genefoundry_router.conformance http://127.0.0.1:8005 --name gtex-link --tier stateless

Exit code: 0 conformant, 1 non-conformant, 2 transport/probe error.

Note: the probe omits the post-initialize ``notifications/initialized`` notification and
issues ``tools/list`` directly; this works against FastMCP and is documented for transparency.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from typing import Any

import httpx

SUPPORTED_PROTOCOL = "2025-06-18"
UNSUPPORTED_PROTOCOL = "1999-01-01"
FOREIGN_ORIGIN = "https://origin-probe.invalid"  # RFC 2606: can never be an allowed origin

_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": SUPPORTED_PROTOCOL,
        "capabilities": {},
        "clientInfo": {"name": "mcp-conformance-probe", "version": "1.0.0"},
    },
}
_TOOLS_LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@dataclass
class Report:
    base_url: str
    name: str
    tier: str
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def check(self, label: str, ok: bool, detail: str = "") -> bool:
        self.passed.append(label) if ok else self.failed.append(f"{label} — {detail}")
        return ok

    @property
    def conformant(self) -> bool:
        return not self.failed


def _parse_body(resp: httpx.Response) -> dict[str, Any]:
    """Return the JSON-RPC payload, tolerating an SSE-framed body."""
    try:
        if "text/event-stream" in resp.headers.get("content-type", ""):
            raw = next(
                (line[5:].strip() for line in resp.text.splitlines() if line.startswith("data:")),
                "{}",
            )
            parsed = json.loads(raw)
        else:
            parsed = resp.json()
    except ValueError:  # json.JSONDecodeError is a ValueError subclass
        return {}
    return parsed if isinstance(parsed, dict) else {}


_jsonrpc = _parse_body


def check_sse_rejected(
    client: httpx.Client,
    base: str,
    rep: Report,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
) -> bool:
    """Verify GET /mcp does not 307 using streaming to avoid hanging on persistent SSE."""
    req_headers = dict(headers or {})
    req_headers["Accept"] = "text/event-stream"
    if token and "Authorization" not in req_headers:
        req_headers["Authorization"] = f"Bearer {token}"
    with client.stream("GET", f"{base}/mcp", headers=req_headers) as get:
        return rep.check("GET /mcp does not 307", get.status_code != 307, f"got {get.status_code}")


def check_origin(
    client: httpx.Client,
    base: str,
    rep: Report,
    *,
    headers: dict[str, str],
    allowed_origin: str | None = None,
) -> None:
    """Origin validation (Transport Standard §2.5): a foreign Origin is refused with 403
    (both POST and CORS preflight OPTIONS, without ACAO); an allowed one, when the caller
    names it, is served."""
    foreign = client.post(f"{base}/mcp", json=_INIT, headers={**headers, "Origin": FOREIGN_ORIGIN})
    rep.check("foreign Origin → 403", foreign.status_code == 403, f"got {foreign.status_code}")
    preflight = client.options(
        f"{base}/mcp",
        headers={
            "Origin": FOREIGN_ORIGIN,
            "Access-Control-Request-Method": "POST",
        },
    )
    acao = preflight.headers.get("access-control-allow-origin")
    rep.check(
        "OPTIONS /mcp foreign Origin → 403 (no ACAO)",
        preflight.status_code == 403 and acao is None,
        f"got {preflight.status_code}"
        + (f" with Access-Control-Allow-Origin={acao!r}" if acao is not None else ""),
    )
    if allowed_origin:
        ok = client.post(f"{base}/mcp", json=_INIT, headers={**headers, "Origin": allowed_origin})
        rep.check(
            f"allowed Origin {allowed_origin!r} → 200",
            ok.status_code == 200,
            f"got {ok.status_code}",
        )


def run_probe(
    base_url: str,
    *,
    expected_name: str,
    tier: str,
    require_auth: bool = False,
    service_token: str | None = None,
    allowed_origin: str | None = None,
) -> Report:
    base = base_url.rstrip("/")
    rep = Report(base, expected_name, tier)
    is_router = expected_name == "genefoundry"
    headers = dict(_HEADERS)
    if service_token and not require_auth:
        headers["Authorization"] = f"Bearer {service_token}"
    with httpx.Client(timeout=30.0, follow_redirects=False) as client:
        init = client.post(f"{base}/mcp", json=_INIT, headers=headers)

        if require_auth:
            rep.check(
                "auth: unauthenticated MCP call → 401",
                init.status_code == 401,
                f"got {init.status_code}",
            )
            if init.status_code == 401:
                rep.check(
                    "auth: 401 carries WWW-Authenticate",
                    "www-authenticate" in {k.lower() for k in init.headers},
                    "missing WWW-Authenticate header",
                )
            return rep

        rep.check(
            "POST /mcp does not 307",
            init.status_code != 307,
            f"got {init.status_code} Location={init.headers.get('location')!r}",
        )
        # httpx sends no Origin header, so this is also the "request without Origin" case.
        rep.check(
            "POST /mcp without Origin → 200", init.status_code == 200, f"got {init.status_code}"
        )
        rep.check(
            "init Content-Type is application/json",
            init.headers.get("content-type", "").startswith("application/json"),
            init.headers.get("content-type", ""),
        )
        if tier == "stateless":
            rep.check(
                "stateless: no Mcp-Session-Id header",
                "mcp-session-id" not in {k.lower() for k in init.headers},
                "session id assigned",
            )

        init_json = _jsonrpc(init)
        result = init_json.get("result") if isinstance(init_json, dict) else None
        info = result.get("serverInfo") if isinstance(result, dict) else None
        name = info.get("name") if isinstance(info, dict) else None
        rep.check(f"serverInfo.name == {expected_name!r}", name == expected_name, f"got {name!r}")

        tl = client.post(f"{base}/mcp", json=_TOOLS_LIST, headers=headers)
        tl_json = _jsonrpc(tl)
        tl_result = tl_json.get("result") if isinstance(tl_json, dict) else None
        tools = tl_result.get("tools") if isinstance(tl_result, dict) else None
        rep.check(
            "tools/list returns ≥ 1 tool",
            isinstance(tools, list) and bool(tools),
            f"{len(tools) if isinstance(tools, list) else 0} tools",
        )

        bad = client.post(
            f"{base}/mcp",
            json=_TOOLS_LIST,
            headers={**headers, "MCP-Protocol-Version": UNSUPPORTED_PROTOCOL},
        )
        rep.check(
            "unsupported MCP-Protocol-Version → 400 (post-init)",
            bad.status_code == 400,
            f"got {bad.status_code}",
        )

        check_sse_rejected(client, base, rep, token=service_token, headers=headers)
        # A 403 proves Origin validation only if the same request without Origin is served;
        # an edge that refuses every request must not earn the pass.
        if init.status_code == 200:
            check_origin(client, base, rep, headers=headers, allowed_origin=allowed_origin)

        health = client.get(f"{base}/health")
        rep.check("GET /health → 200", health.status_code == 200, f"got {health.status_code}")
        body = _jsonrpc(health) if health.status_code == 200 else {}
        rep.check("/health has 'status'", "status" in body, str(body)[:120])
        if not is_router:
            for key in ("version", "transport"):
                rep.check(f"/health has {key!r}", key in body, "missing (backend MUST include it)")
    return rep


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MCP Transport Standard v1 conformance probe")
    parser.add_argument("base_url")
    parser.add_argument("--name", required=True, help="expected serverInfo.name")
    parser.add_argument("--tier", choices=["stateless", "stateful"], default="stateless")
    parser.add_argument("--require-auth", action="store_true")
    parser.add_argument("--token", "--service-token", dest="service_token", default=None)
    parser.add_argument("--allowed-origin", default=None, help="an Origin the server must accept")
    args = parser.parse_args(argv)
    try:
        rep = run_probe(
            args.base_url,
            expected_name=args.name,
            tier=args.tier,
            require_auth=args.require_auth,
            service_token=args.service_token,
            allowed_origin=args.allowed_origin,
        )
    except httpx.HTTPError as exc:
        print(f"TRANSPORT ERROR: {exc}", file=sys.stderr)
        return 2
    for line in rep.passed:
        print(f"  PASS  {line}")
    for line in rep.failed:
        print(f"  FAIL  {line}")
    verdict = "CONFORMANT" if rep.conformant else "NON-CONFORMANT"
    print(
        f"\n{verdict}: {rep.name} @ {rep.base_url} ({len(rep.passed)} pass, {len(rep.failed)} fail)"
    )
    return 0 if rep.conformant else 1


if __name__ == "__main__":
    raise SystemExit(main())
