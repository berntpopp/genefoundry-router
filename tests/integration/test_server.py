from types import SimpleNamespace

from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP

from genefoundry_router.config import RouterSettings
from genefoundry_router.registry import BackendDef
from genefoundry_router.server import build_app, build_server


def test_build_server_skips_disabled_and_urlless(gnomad_fake):
    settings = RouterSettings(_env_file=None)
    registry = [
        BackendDef(name="gnomad", url_env="X", namespace="gnomad"),
        BackendDef(name="hgnc", url_env="Y", namespace="hgnc", enabled=False),
        BackendDef(name="gtex", url_env="Z", namespace="gtex"),  # url=None -> skipped
    ]
    server = build_server(settings, registry, proxy_targets={"gnomad": gnomad_fake})
    assert isinstance(server, FastMCP)


async def test_built_server_exposes_namespaced_tools(gnomad_fake):
    settings = RouterSettings(_env_file=None)
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    # enable_search=False so raw namespaced names are listed (search would hide them).
    server = build_server(
        settings, registry, proxy_targets={"gnomad": gnomad_fake}, enable_search=False
    )
    async with Client(server) as client:
        names = {t.name for t in await client.list_tools()}
    assert "gnomad_get_variant_details" in names


async def test_server_surfaces_discovery_instructions(gnomad_fake):
    # issue #3: the host's model must be oriented on the search surface via the
    # MCP `instructions` field, listing only enabled namespaces.
    settings = RouterSettings(_env_file=None)
    registry = [
        BackendDef(name="gnomad", url_env="X", namespace="gnomad"),
        BackendDef(name="hgnc", url_env="Y", namespace="hgnc", enabled=False),
    ]
    server = build_server(settings, registry, proxy_targets={"gnomad": gnomad_fake})
    async with Client(server) as client:
        instructions = client.instructions or ""
    assert "search_tools" in instructions
    assert "call_tool" in instructions
    assert "gnomad" in instructions
    assert "hgnc" not in instructions  # disabled backend is not advertised


def test_build_app_serves_health(gnomad_fake):
    settings = RouterSettings(_env_file=None)
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    app = build_app(settings, registry, proxy_targets={"gnomad": gnomad_fake})
    client = TestClient(app)
    assert client.get("/health").json()["status"] == "healthy"


def test_build_app_metrics_token_from_settings(gnomad_fake):
    settings = RouterSettings(_env_file=None, GF_METRICS_TOKEN="scrape-secret")  # noqa: S106 - test fixture data
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    app = build_app(settings, registry, proxy_targets={"gnomad": gnomad_fake})
    client = TestClient(app)

    assert client.get("/metrics").status_code == 401
    resp = client.get("/metrics", headers={"Authorization": "Bearer scrape-secret"})
    assert resp.status_code == 200
    assert "genefoundry_backend_up" in resp.text
    assert client.get("/health").status_code == 200


def test_request_id_present_on_origin_rejection(gnomad_fake):
    settings = RouterSettings(
        _env_file=None,
        GF_ALLOWED_ORIGINS=["https://allowed.example"],
    )
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    app = build_app(settings, registry, proxy_targets={"gnomad": gnomad_fake})

    resp = TestClient(app).get("/health", headers={"Origin": "https://bad.example"})

    assert resp.status_code == 403
    assert resp.headers.get("X-Request-ID")


def test_request_id_present_on_body_cap_rejection(gnomad_fake):
    settings = RouterSettings(_env_file=None, GF_MAX_BODY_BYTES=2)
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    app = build_app(settings, registry, proxy_targets={"gnomad": gnomad_fake})

    resp = TestClient(app).post("/health", content=b"abcd")

    assert resp.status_code == 413
    assert resp.headers.get("X-Request-ID")


def test_request_id_present_on_rate_limit_rejection(gnomad_fake, monkeypatch):
    # Mid-window: two calls across a 60 s window edge would both pass.
    monkeypatch.setattr("genefoundry_router.limits.time", SimpleNamespace(monotonic=lambda: 1215.0))
    settings = RouterSettings(_env_file=None, GF_RATE_LIMIT_RPM=1)
    registry = [BackendDef(name="gnomad", url_env="X", namespace="gnomad")]
    app = build_app(settings, registry, proxy_targets={"gnomad": gnomad_fake})
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    resp = client.get("/health")

    assert resp.status_code == 429
    assert resp.headers.get("X-Request-ID")
