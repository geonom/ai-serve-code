"""This plugin against ai-serve's own rules (ai-serve docs/contracts/plugins.md): manifest valid, tools/list read
completely with the declared risk, status readable. Rules from a checkout of ai-serve (AI_SERVE_CORE, else
../ai-serve-ui or ../ai-serve); skipped without one."""
import importlib.util
import json
import os
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

HERE = pathlib.Path(__file__).resolve().parent.parent


def _core():
    for c in (os.environ.get("AI_SERVE_CORE"), HERE.parent / "ai-serve-ui", HERE.parent / "ai-serve"):
        if c and (pathlib.Path(c) / "backend" / "plugins" / "contracts.py").is_file():
            return pathlib.Path(c)
    return None


CORE = _core()
pytestmark = pytest.mark.skipif(CORE is None, reason="no ai-serve checkout (AI_SERVE_CORE) to take the rules from")
MANIFEST = json.loads((HERE / "llama-serve.service.json").read_text())


def _contracts():
    spec = importlib.util.spec_from_file_location("ai_serve_plugin_contracts", CORE / "backend/plugins/contracts.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_manifest_and_tools():
    C = _contracts()
    assert set(C.parse_provides(MANIFEST["provides"])) == {"tools"}
    from code_plugin import app as A
    client = TestClient(A.app, client=("127.0.0.1", 50000))
    raw = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]
    entries, errors = C.normalize_catalog("tools", MANIFEST["id"], raw)
    assert not errors and [e["id"] for e in entries] == ["run_python"] and entries[0]["risk"] == "execute"
    assert C.normalize_status(client.get("/plugin/status").json())["busy"] is False
