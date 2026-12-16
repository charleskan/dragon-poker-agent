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
host = urlsplit(os.environ["DRAPO_ORIGIN"]).netloc
headers = {"Host": host, "X-Forwarded-Proto": "https", "Origin": "http://localhost:8732"}


def call(path, data=None, *, code=200):
    conn = HTTPConnection("127.0.0.1", 8080, timeout=10)
    if data is not None:
        conn.request("POST", path, json.dumps(data), {**headers, "Content-Type": "application/json"})
    else:
        conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    raw = response.read()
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


for _ in range(70):
    try:
        call("/healthz")
        break
    except ConnectionRefusedError:
        time.sleep(.5)
else:
    raise RuntimeError("Web did not become ready")
assert b"app.js" in call("/")
assert b"schedulePoll" in call("/assets/app.js")
assert call("/api/session")["cloud"]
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
assert call(base)["router"]["verified"] == 0
preview = call(base + "/launch", {"action": "preview", "id": "grass", "count": 1,
                                 "sp": "off", "nonce": str(uuid4()), "revision": game["revision"]})
assert not preview["active"] and preview["result"] == "incomplete"
print("First login, password change and empty memory verified." if first else
      "Restart kept the changed password and tenant.")
