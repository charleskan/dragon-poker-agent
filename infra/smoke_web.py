"""Black-box login, schema, cookie and data checks for the disposable CI network."""
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

assert not Path("private").exists()
assert "CLOUSD_API_KEY" not in os.environ
assert "VMOS_CREDENTIALS" not in os.environ
assert "OPENROUTER_API_KEY" not in os.environ
assert len(bytes.fromhex(os.environ["DRAPO_TRANSFER_LOOKUP_KEY"])) == 32
host = urlsplit(os.environ["DRAPO_ORIGIN"]).netloc
headers = {"Host": host, "X-Forwarded-Proto": "https", "Origin": "http://localhost:8732"}


def call(path, data=None, *, code=200, custom=None):
    conn = HTTPConnection("127.0.0.1", 8080, timeout=10)
    if data is not None:
        conn.request("POST", path, json.dumps(data), {**headers, "Content-Type": "application/json", **(custom or {})})
    else:
        conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    assert response.status == code, (path, response.status)
    if response.getheader("Set-Cookie"):
        cookie = SimpleCookie(response.getheader("Set-Cookie"))["__Host-drapo_session"]
        assert cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Strict"
        headers["Cookie"] = cookie.key + "=" + cookie.value
    if "application/json" not in response.getheader("Content-Type", ""):
        return raw
    result = json.loads(raw)
    if "csrf" in result:
        headers["X-CSRFToken"] = result["csrf"]
    return result


def stream(game_id):
    # Read the initial snapshot while the HTTP response is still open.
    conn = HTTPConnection("127.0.0.1", 8080, timeout=18)
    conn.request("GET", "/api/events?game=" + game_id,
                 headers={**headers, "Origin": os.environ["DRAPO_ORIGIN"], "Accept": "text/event-stream"})
    with conn.getresponse() as response:
        assert response.status == 200
        assert response.getheader("Content-Type").startswith("text/event-stream")
        assert response.readline().startswith(b"retry:")
        assert response.readline().strip() == b"event: snapshot"
        data = json.loads(response.readline().removeprefix(b"data: "))
        assert data["selected"] == game_id
        assert data["progress"]["active"] is None
    conn.close()


def check_mcp():
    info = call("/api/mcp/token", {"action": "issue"})
    assert info["endpoint"] == os.environ["DRAPO_ORIGIN"] + "/mcp"
    client = {"Origin": os.environ["DRAPO_ORIGIN"], "Accept": "application/json, text/event-stream", "Cookie": ""}
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
           "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                      "clientInfo": {"name": "drapo-smoke", "version": "1"}}}
    call("/mcp", rpc, code=401, custom=client)
    client["Authorization"] = "Bearer " + info["token"]
    assert "tools" in call("/mcp", rpc, custom=client)["result"]["capabilities"]
    rpc.update(method="tools/list", params={})
    tools = call("/mcp", rpc, custom=client)["result"]["tools"]
    assert {t["name"] for t in tools} == {"list_characters", "list_stages", "get_progress",
                                             "get_job_log", "get_job_screenshot"}
    rpc.update(method="tools/call", params={"name": "list_characters", "arguments": {}})
    result = call("/mcp", rpc, custom=client)["result"]
    assert not result.get("isError") and "Example" in result["content"][0]["text"]
    assert call("/api/mcp/token", {"action": "revoke"})["revoked"]
    call("/mcp", rpc, code=401, custom=client)
    print("FastAPI console, PostgreSQL SSE and authenticated FastAPI MCP verified.")


for _ in range(70):
    try:
        call("/healthz")
        break
    except ConnectionRefusedError:
        time.sleep(.5)
else:
    raise RuntimeError("Web did not become ready")
assert b"app.js?v=" in call("/")
assert b"EventSource" in call("/assets/app.js")
for art in ("hero.webp", "hero-hd.webp", "hero-playing.webp"):
    assert call("/assets/" + art)[8:12] == b"WEBP", art
assert call("/api/console")["cloud"]
initial = os.environ["DRAPO_INITIAL_ADMIN"]
changed = "New_Secret!only-for-ci456789"
first = sys.argv[1] == "1"
if not first:
    call("/api/login", {"username": "admin", "password": initial}, code=401)
auth = call("/api/login", {"username": "admin", "password": initial if first else changed})
assert auth["user"]["role"] == "admin"
if first:
    call("/api/password", {"oldPassword": initial, "password": changed})
    call("/api/admin/games", {"character": "Example", "name": "Smoke", "enabled": True, "limit": 3})
game, = call("/api/games")["games"]
base = "/api/games/" + game["id"]
assert call("/api/console")["detail"]["id"] == game["id"]
stream(game["id"])
check_mcp()
assert call(base)["router"]["verified"] == 0
preview = call(base + "/launch", {"action": "preview", "id": "grass", "count": 1,
                                 "sp": "off", "nonce": str(uuid4()), "revision": game["revision"]})
assert not preview["active"] and preview["result"] == "incomplete"
assert call("/api/logout", {})["user"] is None
call("/api/games", code=401)
print("First login, password change and empty memory verified." if first else
      "Restart kept the changed password and tenant.")
