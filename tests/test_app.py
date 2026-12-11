"""The plugin as ai-serve's tool hub sees it: MCP at /mcp, one tool `run_python` (risk execute), refusals as tool
errors, a failing program as a normal result, only callers on this machine."""
import pytest
from fastapi.testclient import TestClient

from code_plugin import app as A
from code_plugin import sandbox as S

client = TestClient(A.app, client=("127.0.0.1", 50000))


def rpc(method, params=None):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()


def test_list():
    assert rpc("initialize", {})["result"]["serverInfo"]["name"] == "ai-serve-code"
    tools = rpc("tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["run_python"] and tools[0]["risk"] == "execute"


@pytest.mark.skipif(S.available() is not None, reason="no sandbox here")
def test_run_and_a_failing_program_is_a_result():
    res = rpc("tools/call", {"name": "run_python", "arguments": {
        "files": {"main.py": "print(6 * 7)\nraise ValueError('nope')"}, "command": ["python", "main.py"]}})["result"]
    assert res["isError"] is False
    data = res["structuredContent"]
    assert data["stdout"] == "42\n" and data["exit_code"] == 1 and "ValueError: nope" in data["stderr"]


@pytest.mark.parametrize("args", [
    {"files": {"../x.py": ""}, "command": ["python", "x.py"]},
    {"files": {"a.py": ""}, "command": ["bash", "-c", "id"]},
    {"files": {"a.py": ""}, "command": ["python", "-m", "pip", "install", "x"]},
    {"files": {"a.py": ""}, "command": ["python", "a.py"], "timeout_s": 9999},
    {"files": "nope", "command": ["python", "a.py"]},
])
def test_refusals_are_tool_errors(args):
    res = rpc("tools/call", {"name": "run_python", "arguments": args})["result"]
    assert res["isError"] is True


def test_only_this_machine():
    other = TestClient(A.app, client=("10.0.0.5", 50000))
    assert other.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 403


def test_status():
    st = client.get("/plugin/status").json()
    assert st["busy"] is False and st["facts"][0]["label"] == "Sandbox"
