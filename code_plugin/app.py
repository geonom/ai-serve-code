"""ai-serve-code: running Python code and its tests in a sandbox, as an agent tool for ai-serve (capability `tools`,
an MCP server over streamable HTTP at /mcp). The assistant (or another agent) writes a small program and its tests,
runs them here, reads what failed, fixes it and runs again.

`run_python` is `risk: execute`: ai-serve switches it on as "asks first" -- each run waits for the person's yes
until the owner lets it run on its own. What runs is walled in by code_plugin/sandbox.py (no network, no home folder,
only its own workspace, limits) after code_plugin/rules.py checked the files and the command."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from typing import Any, Dict, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from code_plugin import rules as R
from code_plugin import sandbox as S

VERSION = "0.1.0"
MCP_PROTOCOL = "2025-06-18"
MAX_PARALLEL = 2
app = FastAPI(title="ai-serve-code", version=VERSION)
_slots = asyncio.Semaphore(MAX_PARALLEL)
_state: Dict[str, Any] = {"busy": 0, "runs": 0, "last": None}

TOOLS = [{
    "name": "run_python",
    "title": "Run Python code and tests",
    "description": (
        "Runs Python 3.12 in a sandbox: give the files (relative paths -> text) and the command, e.g. "
        '["python", "main.py"] or ["pytest", "-q"] (pytest is installed). Each run starts from an empty folder with '
        "only these files -- send every file the program needs each time. No network, no packages can be installed "
        "(standard library + pytest only), at most 300 s (default 30). Returns exit_code, stdout, stderr, whether "
        "it timed out, and the files the program wrote (small text files with their content). To build something: "
        "write the code and tests, run pytest, read the failures, fix, run again."),
    "inputSchema": {"type": "object", "properties": {
        "files": {"type": "object", "additionalProperties": {"type": "string"},
                  "description": "relative path -> file content"},
        "command": {"type": "array", "items": {"type": "string"},
                    "description": 'e.g. ["python", "main.py"] or ["pytest", "-q"]'},
        "timeout_s": {"type": "integer", "minimum": 1, "maximum": R.MAX_TIMEOUT_S}},
        "required": ["files", "command"], "additionalProperties": False},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    "risk": "execute",
}]


def _result(data: Any, is_error: bool = False) -> Dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    out: Dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if isinstance(data, dict):
        out["structuredContent"] = data
    return out


async def call_tool(name: Any, args: Any) -> Dict[str, Any]:
    if name != "run_python":
        return _result(f"unknown tool {name!r}", True)
    if not isinstance(args, dict):
        return _result("arguments must be an object", True)
    why = S.available()
    if why:
        return _result(why, True)
    try:
        files = R.check_files(args.get("files"))
        argv = R.check_command(args.get("command"))
        timeout = R.check_timeout(args.get("timeout_s"))
    except R.Refused as e:
        return _result(str(e), True)
    async with _slots:
        _state["busy"] += 1
        try:
            r = await S.run(files, argv, timeout)
        finally:
            _state["busy"] -= 1
            _state["runs"] += 1
            _state["last"] = time.time()
    data = {"exit_code": r.exit_code, "timed_out": r.timed_out, "seconds": r.seconds, "stdout": r.stdout,
            "stderr": r.stderr, "files": r.files, "output_cut": r.output_cut}
    if r.stopped:
        data["stopped"] = r.stopped                       # macOS: the run passed its memory or process limit
    # a program that fails is a normal result (the agent reads why) -- only refusals are tool errors
    return _result(data)


def _rpc(rid: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _rpc_error(rid: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


async def handle(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    if "id" not in msg:
        return None
    rid, method = msg["id"], msg["method"]
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "initialize":
        wanted = params.get("protocolVersion")
        return _rpc(rid, {"protocolVersion": wanted if isinstance(wanted, str) else MCP_PROTOCOL,
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "ai-serve-code", "version": VERSION}})
    if method == "ping":
        return _rpc(rid, {})
    if method == "tools/list":
        return _rpc(rid, {"tools": TOOLS})
    if method == "tools/call":
        return _rpc(rid, await call_tool(params.get("name"), params.get("arguments") or {}))
    return _rpc_error(rid, -32601, f"method not found: {method}")


def _loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1") or os.environ.get("CODE_PLUGIN_TESTING") == "1"


@app.post("/mcp")
async def mcp(request: Request):
    if not _loopback(request):            # only ai-serve on this machine calls it
        return JSONResponse({"detail": "only from this machine"}, status_code=403)
    try:
        msg = await request.json()
    except ValueError:
        return JSONResponse(_rpc_error(None, -32700, "parse error"), status_code=400)
    if isinstance(msg, list):
        out = [r for r in [await handle(m) for m in msg] if r]
        return JSONResponse(out) if out else Response(status_code=202)
    out = await handle(msg)
    return JSONResponse(out) if out is not None else Response(status_code=202)


@app.get("/mcp")
async def mcp_stream():
    return Response(status_code=405, headers={"Allow": "POST"})


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/plugin/status")
async def status():
    why = S.available()
    if sys.platform == "darwin":
        sandbox = "sandbox-exec (macOS), no network; processes and memory watched"
    else:
        limits = "processes and memory capped" if why is None and await S._scope_works() else \
            "memory capped, no process cap (no systemd user scope)"
        sandbox = f"bubblewrap, no network; {limits}"
    return {"busy": _state["busy"] > 0, "ready": why is None,
            "facts": [{"label": "Sandbox", "value": why or sandbox},
                      {"label": "Runs", "value": str(_state["runs"])}],
            "workers": []}
