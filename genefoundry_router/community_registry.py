"""Community backend registry loader (Federation Standard v1 §3)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from genefoundry_router.exceptions import RegistryError
from genefoundry_router.registry import BackendDef

COMMUNITY_REQUIRED = (
    "name",
    "namespace",
    "url",
    "operator",
    "contact",
    "ownership",
    "server_name",
    "source_name",
    "data_egress",
)
# §8: the cap holds until the nightly job has run unattended for three months.
MAX_COMMUNITY_BACKENDS = 10
COMMUNITY_FORBIDDEN = (
    "trust",
    "entrypoints",
    "transform",
    "url_env",
    "service_token_env",
    "enabled",  # disabling uses only the `disabled:` list or GF_DISABLED_BACKENDS
)


def _read_yaml_mapping(path: Path) -> dict[str, object]:
    if not path.exists():
        raise RegistryError(f"registry file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:  # pragma: no cover - exercised via malformed yaml
        raise RegistryError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise RegistryError(f"{path} must be a mapping")
    return raw


def _mapping_list(raw: dict[str, object], key: str, path: Path) -> list[dict[str, object]]:
    items = raw.get(key) or []
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise RegistryError(f"{path}: {key!r} must be a list of mappings")
    return items


def _is_conforming_community_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and "@" not in parts.netloc
        and port in (None, 443)
        and parts.path == "/mcp"
        and not parts.query
        and not parts.fragment
    )


def load_community_registry(
    path: str | Path,
    core: Sequence[BackendDef],
    tombstones_path: str | Path,
    disabled: Collection[str] = (),
) -> list[BackendDef]:
    """Load ``GF_COMMUNITY_SERVERS_FILE`` (Federation Standard v1 §3).

    Every entry is forced to ``trust=community``. Entries under ``disabled:`` reserve their
    name/namespace but are not loaded; ``disabled`` (GF_DISABLED_BACKENDS) loads matching
    entries with ``enabled=False``. Raises RegistryError on any rule violation.
    """
    path = Path(path)
    raw = _read_yaml_mapping(path)
    if unknown := set(raw) - {"servers", "disabled"}:
        raise RegistryError(f"{path}: unknown top-level keys {sorted(unknown)}")
    servers = _mapping_list(raw, "servers", path)
    retired = _mapping_list(raw, "disabled", path)
    if len(servers) > MAX_COMMUNITY_BACKENDS:
        raise RegistryError(f"{path}: at most {MAX_COMMUNITY_BACKENDS} community backends")
    tombstones_path = Path(tombstones_path)
    tombs = _mapping_list(_read_yaml_mapping(tombstones_path), "tombstones", tombstones_path)
    tombstoned = {str(t[k]) for t in tombs for k in ("name", "namespace") if k in t}
    core_names = {b.name for b in core} | {b.namespace for b in core}

    seen: set[str] = set()
    for entry in [*servers, *retired]:
        for key in ("name", "namespace"):
            value = entry.get(key)
            if not isinstance(value, str) or not value:
                raise RegistryError(f"{path}: community entry {entry!r} is missing {key!r}")
            if value in core_names:
                raise RegistryError(f"community {key} {value!r} is used by a core entry")
        keys = {str(entry["name"]), str(entry["namespace"])}
        if keys & seen:
            raise RegistryError(f"duplicate community name/namespace: {sorted(keys & seen)!r}")
        seen |= keys

    backends: list[BackendDef] = []
    for entry in servers:
        label = entry["name"]
        if forbidden := [k for k in COMMUNITY_FORBIDDEN if k in entry]:
            raise RegistryError(f"community backend {label!r}: forbidden key(s) {forbidden!r}")
        if missing := [k for k in COMMUNITY_REQUIRED if k not in entry]:
            raise RegistryError(f"community backend {label!r}: missing required {missing!r}")
        if tombstoned & {entry["name"], entry["namespace"]}:
            raise RegistryError(f"community backend {label!r}: name or namespace is tombstoned")
        if not _is_conforming_community_url(entry["url"]):
            raise RegistryError(f"community backend {label!r}: url must be https://<host>/mcp")
        try:
            backend = BackendDef.model_validate({**entry, "trust": "community"})
        except ValidationError as exc:
            raise RegistryError(f"invalid community backend {label!r}: {exc}") from exc
        backend.enabled = not ({backend.name, backend.namespace} & set(disabled))
        backends.append(backend)
    return backends
