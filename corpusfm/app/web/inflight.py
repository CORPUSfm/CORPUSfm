"""Bounded graceful web shutdown: the connection budget and what was still open when it ran out.

fms-dev stalled three times on restart while a Claude client held a `POST /corpusfm/mcp` open: uvicorn
waits for every open connection before it runs the lifespan shutdown, and that request never ended,
so systemd waited out its stop timeout and sent SIGKILL — the generation drain never ran at all.

`CONNECTION_SHUTDOWN_GRACE_S` bounds that wait (uvicorn's `timeout_graceful_shutdown`); after it,
uvicorn cancels the remaining request tasks and the lifespan shutdown proceeds as before. The register
below names what was cancelled. It records the request method and whether it targets MCP — never the query
string, headers or body — and for an MCP POST the JSON-RPC method and, for `tools/call`, the tool
name, read passively from the body chunks the application itself receives. Arguments, ids and
credentials are never retained.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import threading
import time

#: Spent BEFORE the lifespan shutdown, so before the generation drain's own grace
#: (`generate.SHUTDOWN_GRACE_S`); both must fit inside the service managers' stop budgets
#: (`service_identity.SYSTEMD_STOP_TIMEOUT_S` / `WINSW_STOP_TIMEOUT_S`).
CONNECTION_SHUTDOWN_GRACE_S = 5

logger = logging.getLogger("corpusfm.web.shutdown")

_MCP_PEEK_LIMIT = 64 * 1024
_SAFE_NAME = re.compile(r"[A-Za-z0-9_./:\-]{1,128}")
_PATH_LIMIT = 200
_LIST_LIMIT = 20

_lock = threading.Lock()
_ids = itertools.count(1)
_open: "dict[int, dict]" = {}


def _safe(value) -> "str | None":
    if isinstance(value, str) and _SAFE_NAME.fullmatch(value):
        return value
    return None if value is None else "?"


def mcp_summary(body: bytes) -> "tuple[str | None, str | None]":
    """`(method, tool)` of a JSON-RPC message, or `(None, None)` when it cannot be read."""
    try:
        msg = json.loads(body)
    except Exception:
        return None, None
    if isinstance(msg, list):
        methods = [_safe(m.get("method")) for m in msg if isinstance(m, dict)]
        methods = [m for m in methods if m]
        return ("batch[" + ",".join(methods[:5]) + "]" if methods else None), None
    if not isinstance(msg, dict):
        return None, None
    method = _safe(msg.get("method"))
    tool = None
    params = msg.get("params")
    if method == "tools/call" and isinstance(params, dict):
        tool = _safe(params.get("name"))
    return method, tool


def _route_path(scope) -> str:
    path = scope.get("path") or ""
    root = scope.get("root_path") or ""
    while root and root != "/" and path.startswith(root):
        path = path[len(root):] or "/"
    return path[:_PATH_LIMIT]


def _is_mcp(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


def describe(entry: dict, now: "float | None" = None) -> str:
    age = (time.monotonic() if now is None else now) - entry["started"]
    text = f"{entry['method']} {entry['path']} open {age:.1f}s"
    if entry.get("mcp_method"):
        text += f" mcp={entry['mcp_method']}"
    if entry.get("mcp_tool"):
        text += f" tool={entry['mcp_tool']}"
    return text


def open_requests() -> "list[str]":
    now = time.monotonic()
    with _lock:
        entries = sorted(_open.values(), key=lambda e: e["started"])
    return [describe(e, now) for e in entries]


def log_open_requests(stage: str) -> None:
    pending = open_requests()
    if not pending:
        return
    shown = "; ".join(pending[:_LIST_LIMIT])
    more = f" (+{len(pending) - _LIST_LIMIT} more)" if len(pending) > _LIST_LIMIT else ""
    logger.warning("%s: %d request(s) still open: %s%s", stage, len(pending), shown, more)


class InflightRequests:
    """Pure ASGI (no buffering, streaming untouched): register each HTTP request while it runs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = _route_path(scope)
        entry = {"method": _safe(scope.get("method")) or "?", "path": "/mcp" if _is_mcp(path) else "<web route>",
                 "started": time.monotonic(), "mcp_method": None, "mcp_tool": None}
        rid = next(_ids)
        with _lock:
            _open[rid] = entry

        app_receive = receive
        if entry["method"] == "POST" and _is_mcp(path):
            buf = bytearray()
            state = {"done": False}

            async def app_receive():
                message = await receive()
                if not state["done"] and message.get("type") == "http.request":
                    chunk = message.get("body", b"") or b""
                    if len(buf) + len(chunk) > _MCP_PEEK_LIMIT:
                        state["done"] = True
                    else:
                        buf.extend(chunk)
                        if not message.get("more_body", False):
                            state["done"] = True
                            entry["mcp_method"], entry["mcp_tool"] = mcp_summary(bytes(buf))
                    if state["done"]:
                        buf.clear()
                return message

        try:
            await self.app(scope, app_receive, send)
        except asyncio.CancelledError:
            # Nothing inside the application cancels its own request task from outside; reaching
            # here means the server gave up on it — at shutdown, once the connection grace ran out.
            logger.warning("request cancelled before completion: %s", describe(entry))
            raise
        finally:
            with _lock:
                _open.pop(rid, None)
