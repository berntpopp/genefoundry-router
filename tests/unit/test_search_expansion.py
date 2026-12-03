"""Offline document expansion: loading, validation, caps, and the stale-entry hash."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from genefoundry_router.search_expansion import (
    MAX_ITEM_CHARS,
    MAX_ITEMS_PER_FIELD,
    catalog_entry_sha256,
    expansion_texts,
    load_expansion_file,
)


def _write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "exp.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _doc(tools: dict[str, object]) -> dict[str, object]:
    return {"version": 1, "generator": {"models": ["m"]}, "tools": tools}


def test_off_and_blank_disable_expansion() -> None:
    assert expansion_texts("off") == {}
    assert expansion_texts("") == {}
    assert expansion_texts("  OFF ") == {}


def test_builtin_expansions_are_packaged_and_cover_the_fleet() -> None:
    texts = expansion_texts("builtin")
    assert len(texts) >= 250  # ~285 fleet tools at generation time
    assert all(isinstance(v, str) and v for v in texts.values())
    assert "spliceai_predict_splicing" in texts


def test_file_expansions_join_queries_and_keywords(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        _doc({"x_tool": {"source_sha256": "a" * 64, "queries": ["how rare"], "keywords": ["AF"]}}),
    )
    assert expansion_texts(str(path)) == {"x_tool": "how rare AF"}


def test_items_and_lengths_are_capped(tmp_path: Path) -> None:
    many = [f"q{i} " + "w" * (MAX_ITEM_CHARS * 2) for i in range(MAX_ITEMS_PER_FIELD + 10)]
    path = _write(tmp_path, _doc({"x_tool": {"queries": many, "keywords": []}}))
    text = expansion_texts(str(path))["x_tool"]
    assert text.count("q") == MAX_ITEMS_PER_FIELD
    assert len(text) <= MAX_ITEMS_PER_FIELD * (MAX_ITEM_CHARS + 1)


def test_control_characters_are_stripped(tmp_path: Path) -> None:
    path = _write(tmp_path, _doc({"x_tool": {"queries": ["a\x00b‮c"], "keywords": []}}))
    assert expansion_texts(str(path))["x_tool"] == "a b c"


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"version": 2, "tools": {}},
        {"version": 1},
        {"version": 1, "tools": []},
        {"version": 1, "tools": {"x": {"queries": "not-a-list"}}},
        {"version": 1, "tools": {"x": {"queries": [1, 2]}}},
        {"version": 1, "tools": {"x": ["bad"]}},
    ],
)
def test_malformed_files_fail_loudly(tmp_path: Path, payload: object) -> None:
    with pytest.raises(ValueError):
        load_expansion_file(_write(tmp_path, payload))


def test_missing_file_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not found"):
        expansion_texts(str(tmp_path / "missing.json"))


def test_invalid_json_fails_loudly(tmp_path: Path) -> None:
    path = tmp_path / "exp.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON"):
        load_expansion_file(path)


def test_catalog_entry_hash_is_order_insensitive_and_content_sensitive() -> None:
    a = catalog_entry_sha256("x_t", "desc", {"p": "one", "q": "two"})
    assert a == catalog_entry_sha256("x_t", "desc", {"q": "two", "p": "one"})
    assert a != catalog_entry_sha256("x_t", "desc changed", {"p": "one", "q": "two"})
    assert a != catalog_entry_sha256("x_t", "desc", {"p": "one"})
    assert len(a) == 64


def test_manual_keywords_lead_the_keywords_and_survive_the_cap(tmp_path: Path) -> None:
    generated = [f"g{i}" for i in range(MAX_ITEMS_PER_FIELD)]
    entry = {"queries": [], "keywords": generated, "manual_keywords": ["PMC"]}
    text = expansion_texts(str(_write(tmp_path, _doc({"x_tool": entry}))), only=("keywords",))
    assert text["x_tool"].startswith("PMC g0 ") and f"g{MAX_ITEMS_PER_FIELD - 1}" not in text


def _gen_module():  # type: ignore[no-untyped-def]
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "gen_exp", root / "scripts/gen_tool_expansions.py"
    )
    assert spec and spec.loader
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    return gen


def _regenerate(tmp_path: Path, monkeypatch, *flags: str) -> dict[str, object]:  # type: ignore[no-untyped-def]
    gen = _gen_module()
    monkeypatch.setattr(gen, "_generate", lambda *a: {"queries": ["new q"], "keywords": ["new"]})
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    catalog = _write(tmp_path, [{"name": "x_tool", "description": "changed", "params": {}}])
    out = tmp_path / "out.json"
    stale = {
        "source_sha256": "old",
        "queries": ["old q"],
        "keywords": ["K", "New", "Häufigkeit"],
        "manual_keywords": ["PMC"],
    }
    out.write_text(json.dumps(_doc({"x_tool": stale})), encoding="utf-8")
    argv = ["--catalog", str(catalog), "--out", str(out), "--cache-dir", str(tmp_path / "c")]
    assert gen.main([*argv, *flags]) == 0
    return json.loads(out.read_text(encoding="utf-8"))["tools"]["x_tool"]  # type: ignore[no-any-return]


def test_regeneration_keeps_old_keywords_and_the_manual_overlay(
    tmp_path: Path, monkeypatch
) -> None:
    # Generation is stochastic: a description tweak must not delete (e.g. German) vocabulary.
    entry = _regenerate(tmp_path, monkeypatch)
    assert entry["keywords"] == ["new", "K", "Häufigkeit"]  # new first, case-insensitive dedupe
    assert entry["queries"] == ["new q"] and entry["manual_keywords"] == ["PMC"]


def test_fresh_regeneration_drops_old_keywords(tmp_path: Path, monkeypatch) -> None:
    entry = _regenerate(tmp_path, monkeypatch, "--fresh")
    assert entry["keywords"] == ["new"] and entry["manual_keywords"] == ["PMC"]


def test_keyword_carry_over_respects_the_cap() -> None:
    gen = _gen_module()
    new = {"queries": ["q"], "keywords": [f"n{i}" for i in range(30)]}
    merged = gen.carry_over(new, {"keywords": [f"o{i}" for i in range(30)]})
    assert len(merged["keywords"]) == MAX_ITEMS_PER_FIELD
    assert merged["keywords"][:31] == [*new["keywords"], "o0"] and merged["queries"] == ["q"]


def test_clean_ascii_fast_path_matches_unicode_reference() -> None:
    import re
    import unicodedata

    from genefoundry_router.search_expansion import _clean

    space_re = re.compile(r"\s+")

    def reference(item: str) -> str:
        chars = (" " if unicodedata.category(ch)[0] == "C" else ch for ch in item)
        return space_re.sub(" ", "".join(chars)).strip()[:MAX_ITEM_CHARS]

    samples = [
        "",
        "   ",
        "simple printable ascii 0123456789 !@#$%^&*()",
        "  collapse   multiple   spaces  ",
        "tabs\tand\nnewlines\r\nhere",
        "nul\x00and\x1fdel\x7fcontrols",
        "a" * MAX_ITEM_CHARS,
        "b" * (MAX_ITEM_CHARS + 50),
        "  " + ("word " * 80),
        "Häufigkeit und Größe",
        "bidi\u202eoverride\u2066test\u200bzero\ufeffwidth",
        "αβγ 遺伝子 variant",
        *[f"x{chr(cp)}y" for cp in range(128)],
    ]
    for s in samples:
        assert _clean(s) == reference(s), f"mismatch for {s!r}"
