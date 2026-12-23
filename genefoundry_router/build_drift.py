"""Genome build (GRCh37/GRCh38) and transcript version drift detection.

Safe under ``stateless_http=True``: cross-request tracking runs ONLY when an explicit
``Mcp-Session-Id`` header is present (bounded LRU of sessions), while
:func:`check_batch_drift` checks intra-batch calls with zero cross-request state.
"""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

_SYNTHETIC = frozenset({"search_tools", "call_tool", "call_tools_batch", "skill"})
_MAX_SESSIONS = 1024
_MAX_SESSION_TRANSCRIPTS = 512
_MAX_SCAN_DEPTH = 6

_BUILD_RE = re.compile(r"\b(GRCh37|GRCh38|hg19|hg38)\b", re.IGNORECASE)
_TRANSCRIPT_RE = re.compile(r"\b((?:NM|NR|XM|XR|ENST)_?\d+)\.(\d+)\b")
_BUILD_CANON = {
    "grch37": "GRCh37",
    "hg19": "GRCh37",
    "grch38": "GRCh38",
    "hg38": "GRCh38",
}


def extract_builds_and_transcripts(
    obj: Any, *, _depth: int = 0
) -> tuple[set[str], dict[str, set[str]]]:
    """Extract normalized genome builds and versioned transcripts from a bounded nested object."""
    builds: set[str] = set()
    transcripts: dict[str, set[str]] = {}
    if _depth > _MAX_SCAN_DEPTH or obj is None:
        return builds, transcripts
    if isinstance(obj, str):
        for m in _BUILD_RE.finditer(obj):
            builds.add(_BUILD_CANON[m.group(1).lower()])
        for tm in _TRANSCRIPT_RE.finditer(obj):
            base, ver = tm.group(1), tm.group(2)
            transcripts.setdefault(base, set()).add(f"{base}.{ver}")
        return builds, transcripts
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "_meta":
                continue
            b, t = extract_builds_and_transcripts(v, _depth=_depth + 1)
            builds.update(b)
            for base, vers in t.items():
                transcripts.setdefault(base, set()).update(vers)
        return builds, transcripts
    if isinstance(obj, (list, tuple)):
        for item in obj[:50]:
            b, t = extract_builds_and_transcripts(item, _depth=_depth + 1)
            builds.update(b)
            for base, vers in t.items():
                transcripts.setdefault(base, set()).update(vers)
        return builds, transcripts
    return builds, transcripts


@dataclass
class _SessionState:
    build: tuple[str, str] | None = None  # (canonical_build, tool) of the last single-build call
    # base -> (versioned ids, tool) of the last call that named it, least recent first
    transcripts: dict[str, tuple[frozenset[str], str]] = field(default_factory=dict)


class BuildDriftTracker:
    """Bounded LRU session tracker for cross-call genome build and transcript drift."""

    def __init__(self, *, max_sessions: int = _MAX_SESSIONS) -> None:
        self._max_sessions = max_sessions
        self._sessions: OrderedDict[str, _SessionState] = OrderedDict()
        self._lock = threading.Lock()

    def observe(
        self,
        session_id: str,
        tool_name: str,
        builds: set[str],
        transcripts: dict[str, set[str]],
    ) -> list[dict[str, Any]]:
        if not builds and not transcripts:
            return []
        warnings: list[dict[str, Any]] = []
        with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                state = _SessionState()
                self._sessions[session_id] = state
                if len(self._sessions) > self._max_sessions:
                    self._sessions.popitem(last=False)
            else:
                self._sessions.move_to_end(session_id)

            # One answer listing both builds (ClinVar) or several versions of a transcript is not
            # drift; only a call sharing nothing with the previous single-build call is.
            if len(builds) == 1:
                (b,) = builds
                if state.build is not None and state.build[0] != b:
                    prev_b, prev_tool = state.build
                    warnings.append(
                        {
                            "code": "genome_build_drift",
                            "severity": "high",
                            "previous": prev_b,
                            "previous_tool": prev_tool,
                            "current": b,
                            "current_tool": tool_name,
                            "message": (
                                f"Genome build drift detected: prior call ({prev_tool}) used {prev_b} "
                                f"while {tool_name} used {b}. Do not compare coordinates without liftover."
                            ),
                        }
                    )
                state.build = (b, tool_name)

            for base, versions in sorted(transcripts.items()):
                prev = state.transcripts.pop(base, None)
                if prev is not None and versions.isdisjoint(prev[0]):
                    prev_id, full_id = max(prev[0]), max(versions)
                    warnings.append(
                        {
                            "code": "transcript_version_drift",
                            "severity": "high",
                            "transcript_base": base,
                            "previous": prev_id,
                            "previous_tool": prev[1],
                            "current": full_id,
                            "current_tool": tool_name,
                            "message": (
                                f"Transcript version drift detected for {base}: prior call ({prev[1]}) "
                                f"used {prev_id} while {tool_name} used {full_id}."
                            ),
                        }
                    )
                state.transcripts[base] = (frozenset(versions), tool_name)
            while len(state.transcripts) > _MAX_SESSION_TRANSCRIPTS:
                del state.transcripts[next(iter(state.transcripts))]
        return warnings


def check_batch_drift(items: list[tuple[str, Any, Any]]) -> list[dict[str, Any]]:
    """Run stateless intra-batch drift detection over ``[(tool_name, args, result), ...]``."""
    tracker = BuildDriftTracker(max_sessions=1)
    warnings: list[dict[str, Any]] = []
    for tool_name, args, res in items:
        b1, t1 = extract_builds_and_transcripts(args)
        b2, t2 = extract_builds_and_transcripts(res)
        b1.update(b2)
        for base, vers in t2.items():
            t1.setdefault(base, set()).update(vers)
        warnings.extend(tracker.observe("batch", tool_name, b1, t1))
    return warnings


def _append_warnings(result: Any, warnings: list[dict[str, Any]]) -> Any:
    if not warnings:
        return result
    if isinstance(result, ToolResult) and isinstance(result.structured_content, dict):
        sc = dict(result.structured_content)
        if not isinstance(sc.get("_meta"), dict):
            return result
        inner = dict(sc["_meta"])
        existing = inner.get("warnings")
        inner["warnings"] = [*(existing if isinstance(existing, list) else []), *warnings]
        sc["_meta"] = inner
        blocks = list(result.content)
        if (
            len(blocks) == 1
            and isinstance(blocks[0], TextContent)
            and blocks[0].text.lstrip().startswith("{")
        ):
            try:
                parsed = json.loads(blocks[0].text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("_meta"), dict):
                ex = parsed["_meta"].get("warnings")
                parsed["_meta"]["warnings"] = [*(ex if isinstance(ex, list) else []), *warnings]
                blocks[0] = TextContent.model_construct(
                    type="text",
                    text=json.dumps(parsed, separators=(",", ":")),
                    annotations=blocks[0].annotations,
                    meta=blocks[0].meta,
                )
        return result.model_copy(update={"structured_content": sc, "content": blocks})
    if isinstance(result, dict) and isinstance(result.get("_meta"), dict):
        out = dict(result)
        inner = dict(out["_meta"])
        ex = inner.get("warnings")
        inner["warnings"] = [*(ex if isinstance(ex, list) else []), *warnings]
        out["_meta"] = inner
        return out
    return result


class SessionDriftMiddleware(Middleware):
    """Detect GRCh37/GRCh38 and transcript version drift when an explicit session ID is sent."""

    def __init__(self, tracker: BuildDriftTracker | None = None) -> None:
        self.tracker = tracker or BuildDriftTracker()

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        name = getattr(context.message, "name", "") or ""
        if name in _SYNTHETIC:
            return await call_next(context)
        try:
            headers = get_http_headers()
        except Exception:
            headers = {}
        session_id = headers.get("mcp-session-id") or headers.get("x-gf-session-id")
        if not session_id:
            return await call_next(context)

        arguments = getattr(context.message, "arguments", None)
        result = await call_next(context)
        builds, transcripts = extract_builds_and_transcripts(arguments)
        sc = result.structured_content if isinstance(result, ToolResult) else result
        b2, t2 = extract_builds_and_transcripts(sc)
        builds.update(b2)
        for base, vers in t2.items():
            transcripts.setdefault(base, set()).update(vers)
        warnings = self.tracker.observe(session_id, name, builds, transcripts)
        return _append_warnings(result, warnings)
