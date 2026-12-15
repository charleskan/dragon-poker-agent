#!/usr/bin/env python3
"""Mac-only, loopback browser bridge to the private Cloud Run console."""
from http.client import HTTPSConnection, HTTPException
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Lock
import time
from urllib.parse import urlsplit
import webbrowser

LOCAL = "localhost:8732"
ORIGIN = "http://" + LOCAL
UPSTREAM = "drapo-web-481892049079.asia-northeast1.run.app"
COOKIE = "__Host-drapo_session"
PROJECT = "drapo-prod-12345"
TOKEN_LOCK = Lock()
_cached = ("", 0)


def identity():
    """Use the project owner's existing CLI session. Never send the token to the browser."""
    global _cached
    with TOKEN_LOCK:
        if time.monotonic() >= _cached[1]:
            gcloud = shutil.which("gcloud", path=os.defpath + ":/opt/homebrew/bin:/usr/local/bin:" +
                                  str(Path.home() / "google-cloud-sdk/bin"))
            if not gcloud:
                raise RuntimeError("Install Google Cloud CLI")
            result = subprocess.run([gcloud, "--quiet", "--project=" + PROJECT, "auth", "print-identity-token"],
                                    capture_output=True, text=True, timeout=25, stdin=subprocess.DEVNULL)
            token = result.stdout.strip()
            if result.returncode or token.count(".") != 2 or not token.isascii() or not token.isprintable():
                raise RuntimeError("Sign in with Google Cloud CLI")
            _cached = token, time.monotonic() + 300
        return _cached[0]


class Console(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.proxy()

    def do_POST(self):
        self.proxy()

    def proxy(self):
        try:
            dest = urlsplit(self.path)
            if (self.headers.get_all("Host") != [LOCAL] or dest.scheme or dest.netloc or dest.fragment
                    or not self.path.startswith("/") or self.path.startswith("//") or "\\" in self.path
                    or self.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none")
                    or self.headers.get_all("Origin", []) not in ([], [ORIGIN])
                    or self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1):
                return self.send_error(403)
            if dest.path not in ("/", "/healthz") and not dest.path.startswith(("/assets/", "/api/")):
                return self.send_error(404)
            size = int(self.headers.get("Content-Length", "0"))
            post = self.command == "POST"
            if (size < 0 or size > 96000 or not post and size or post and
                    (self.headers.get("Origin") != ORIGIN or self.headers.get_content_type() != "application/json")):
                return self.send_error(400)
            headers = {k: self.headers[k] for k in ("Content-Type", "X-CSRFToken", "Origin", "Sec-Fetch-Site")
                       if k in self.headers}
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            if COOKIE in cookies:
                headers["Cookie"] = COOKIE + "=" + cookies[COOKIE].coded_value
            headers["Authorization"] = "Bearer " + identity()
            data = self.rfile.read(size) if size else None
            if size and len(data) != size:
                return self.send_error(400)
            upstream = HTTPSConnection(UPSTREAM, timeout=100)
            try:
                upstream.request(self.command, self.path, body=data, headers=headers)
                reply = upstream.getresponse()
                body = reply.read()
                self.send_response(reply.status)
                for k, v in reply.getheaders():
                    if k.lower() in ("content-type", "content-security-policy", "permissions-policy",
                                     "x-content-type-options", "x-frame-options", "referrer-policy",
                                     "cross-origin-resource-policy", "cross-origin-opener-policy"):
                        self.send_header(k, v)
                    if k.lower() == "set-cookie" and v.startswith(COOKIE + "="):
                        self.send_header(k, v)
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                upstream.close()
        except (OSError, ValueError, CookieError, HTTPException, subprocess.SubprocessError, RuntimeError):
            self.send_error(502, "Check gcloud auth login and the private service")


def main():
    try:
        identity()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        sys.exit("請先在 Mac 安裝 Google Cloud CLI，並以 Drapo 專案擁有人執行 gcloud auth login。")
    with ThreadingHTTPServer(("127.0.0.1", 8732), Console) as server:
        print("私人 Drapo Console 已開啟  " + ORIGIN + "\n按 Control + C 關閉本機連線。")
        webbrowser.open(ORIGIN)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
