"""Exercise the deployed ASGI boundary, including real MCP JSON-RPC messages."""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from fastapi.testclient import TestClient

from . import api, views
from .models import Dispatch, Job, Membership, Tenant
from .tests import FAST, STRONG, fixtures, url

ORIGIN = "https://drapo-tests.invalid"


@override_settings(CLOUD=True, LOCAL=False, ORIGIN=ORIGIN, ORIGIN_HOST="drapo-tests.invalid",
                   ALLOWED_HOSTS=["drapo-tests.invalid"], PASSWORD_HASHERS=FAST,
                   SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
                   SESSION_COOKIE_NAME="__Host-drapo_session", SESSION_COOKIE_SECURE=True,
                   CSRF_COOKIE_SECURE=True)
class FastAPIWeb(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        for user in (self.owner, self.u):
            user.set_password(STRONG)
            user.save()
        self.web = self.enterContext(TestClient(api.create_app(), base_url=ORIGIN))

    def sign_in(self, name="helper"):
        page = self.web.get("/api/console")
        self.assertEqual(set(page.json()), {"csrf", "cloud", "user"})
        self.assertIsNone(page.json()["user"])
        cookie = page.headers["set-cookie"]
        for private in ("HttpOnly", "SameSite=Strict", "Secure", "__Host-drapo_session"):
            self.assertIn(private, cookie)
        old = self.web.cookies[settings.SESSION_COOKIE_NAME]
        self.web.headers.update({"Origin": ORIGIN, "X-CSRFToken": page.json()["csrf"]})
        result = self.web.post("/api/login", json={"username": name, "password": STRONG})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(name, result.json()["user"]["username"])
        self.assertNotEqual(old, self.web.cookies[settings.SESSION_COOKIE_NAME])
        self.web.headers.update({"X-CSRFToken": result.json()["csrf"]})

    def test_assets_transport_and_private_paths(self):
        page = self.web.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page.headers["cache-control"])
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertIn("<body data-guest>", page.text)
        self.assertIn("Cookie", page.headers["vary"])
        url = re.search(r'/assets/app\.js\?v=[0-9a-f]{16}', page.text).group()
        script = self.web.get(url)
        self.assertEqual(script.headers["content-encoding"], "gzip")
        self.assertIn("immutable", script.headers["cache-control"])
        self.assertIn("EventSource", script.text)
        self.assertEqual(self.web.get(url, headers={"If-None-Match": script.headers["etag"]}).status_code, 304)
        self.assertEqual(self.web.head(url).content, b"")
        self.assertNotIn("immutable", self.web.get("/assets/app.js?v=stale").headers["cache-control"])
        for path in ("/assets/django.secret", "/openapi.json", "/docs", "/characters", "/private/"):
            self.assertEqual(self.web.get(path).status_code, 404)
        self.assertEqual(self.web.get("/", headers={"host": "invalid.local"}).status_code, 400)
        self.assertEqual(self.web.get("http://drapo-tests.invalid/").status_code, 403)
        self.assertEqual(self.web.get("http://drapo-tests.invalid/",
                                      headers={"X-Forwarded-Proto": "https"}).status_code, 200)
        self.assertEqual(self.web.get("/api/console", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)

    def test_responsive_character_art_is_fingerprinted_and_cacheable(self):
        html = self.web.get("/").text
        urls = re.findall(r'/assets/hero[\w-]*\.webp[^",\s]*', html)
        self.assertEqual({url.split("?")[0] for url in urls}, {
            "/assets/hero.webp", "/assets/hero-hd.webp", "/assets/hero-playing.webp",
        })
        for url in set(urls):
            with self.subTest(url=url):
                self.assertRegex(url, r'\?v=[0-9a-f]{16}$')
                response = self.web.get(url)
                self.assertEqual(response.headers["content-type"], "image/webp")
                self.assertIn("immutable", response.headers["cache-control"])
                self.assertEqual(response.content[8:12], b"WEBP")

    def test_inputs_and_origin(self):
        self.assertEqual(self.web.get("/api/events").status_code, 401)
        self.assertEqual(self.web.get("/api/games").status_code, 401)
        self.assertEqual(self.web.post("/api/login", json={}).status_code, 403)
        self.assertEqual(self.web.post("/api/login", content="x", headers={"Content-Type": "text/plain"}).status_code, 415)
        self.assertEqual(self.web.post("/api/login", json={"x": "z" * 96_000}).status_code, 413)
        response = self.web.post("/api/login", json=["never-echo-this-input"])
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("never-echo", response.text)
        self.sign_in()
        self.assertNotIn("data-guest", self.web.get("/").text)
        self.assertEqual(self.web.get("/api/events", headers={"Origin": "https://example.org"}).status_code, 403)
        self.assertEqual(self.web.post("/api/logout", json={}, headers={"Origin": "https://example.org"}).status_code, 403)
        self.assertEqual(self.web.post("/api/logout", json={}, headers={"X-CSRFToken": "stale"}).status_code, 403)
        self.assertEqual(self.web.get("/api/games/malformed").status_code, 400)
        self.assertEqual(self.web.get(url(self.other)).status_code, 404)
        self.assertEqual(self.web.get("/api/admin").status_code, 403)
        self.assertEqual(self.issue().status_code, 403)
        self.assertEqual(self.web.post("/api/logout", json={}).status_code, 200)
        self.assertEqual(self.web.get("/api/games").status_code, 401)

    def test_public_projection_and_stream(self):
        self.sign_in()
        self.t.provider = "vmos"
        self.t.label = "private-device"
        self.t.save()
        Job.objects.create(tenant=self.t, actor=self.u, action="run", result="running",
                           options={"private": "sensitive-option"},
                           detail={"phase": "boot", "message": "VMOS private-device",
                                   "events": [{"text": "Clousd $15"}, {"text": "已準備完畢", "device": "secret"}]})
        page = self.web.get("/api/console?game=" + str(self.other.pk))
        detail = page.json()["detail"]
        self.assertEqual(detail["id"], str(self.t.pk))
        self.assertEqual(detail["active"]["phase"], "login")
        self.assertEqual(detail["active"]["events"], [{"text": "已準備完畢"}])
        with patch("portal.realtime.ROTATE", .25):
            response = self.web.get("/api/events?game=" + str(self.t.pk))
        self.assertIn("text/event-stream", response.headers["content-type"])
        self.assertIn("event: snapshot", response.text)
        event = json.loads(response.text.split("data: ", 1)[1].splitlines()[0])
        self.assertEqual(event["selected"], str(self.t.pk))
        self.assertEqual(event["games"], page.json()["games"])
        self.assertEqual(event["progress"]["active"], detail["active"])
        for r in (page, response, self.web.get(url(self.t, "progress")), self.web.get(url(self.t))):
            self.assertEqual(r.status_code, 200)
            self.assertIn("no-store", r.headers["cache-control"])
            for private in ("private-device", "sensitive-option", "vmos", "clousd", "device",
                            "billing", "router", "provider", "phone", "$15", "$12.34", self.other.character):
                self.assertNotIn(private.lower(), r.text.lower())

    def test_stream_detects_a_worker_which_died_without_sending_a_notification(self):
        self.sign_in()
        Job.objects.create(tenant=self.t, actor=self.u, action="run", result="running", execution="lost")
        Dispatch.objects.create(pk=1, execution="lost", updated=timezone.now() - timedelta(minutes=4))
        with patch("portal.realtime.ROTATE", .65), patch("portal.realtime.RECHECK", .1):
            response = self.web.get("/api/events?game=" + str(self.t.pk))
        snapshots = [json.loads(s[6:]) for s in response.text.splitlines() if s.startswith("data: ")]
        self.assertTrue(snapshots[0]["progress"]["active"])
        self.assertIsNone(snapshots[-1]["progress"]["active"])
        self.assertFalse(Job.objects.filter(active=True).exists())

    @override_settings(TESTING=False)
    def test_unexpected_exceptions_do_not_return_input_or_diagnostics(self):
        with patch("portal.asgi_security.session_request", side_effect=RuntimeError("synthetic-sensitive-input")):
            with self.assertLogs("portal.asgi_security", "ERROR") as logged:
                result = self.web.get("/api/console")
        self.assertEqual(result.status_code, 500)
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertNotIn("synthetic-sensitive-input", result.text + str(logged.output))

    def test_number_of_queries_independent_of_games(self):
        def queries():
            with CaptureQueriesContext(connection) as queries:
                views.snapshot(self.u, self.t.pk)
            return len(queries)
        projected = views._projection(self.u, latest=True).get(pk=self.t.pk)
        self.assertTrue({"profile", "activities", "preferences"} <= projected.get_deferred_fields())
        self.assertEqual(projected._stat_stp, 20)
        before = queries()
        for i in range(5):
            t = Tenant.objects.create(name="Test " + str(i), character="Hero " + str(i))
            Membership.objects.create(tenant=t, user=self.u, operate=True)
        self.assertEqual(queries(), before)
        self.assertLessEqual(before, 3)

    def issue(self, action="issue"):
        return self.web.post("/api/mcp/token", json={"action": action})

    def rpc(self, token, method, params=None, **extra):
        headers = {"Accept": "application/json, text/event-stream", **extra}
        if token:
            headers["Authorization"] = "Bearer " + token
        return self.web.post("/mcp", headers=headers,
                             json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def test_real_mcp_handshake_and_read_only_tools(self):
        self.sign_in("owner")
        self.assertEqual(self.rpc(None, "tools/list").status_code, 401)
        self.assertEqual(self.web.get("/api/console").json()["mcpEndpoint"], ORIGIN + "/mcp")
        info = self.issue().json()
        self.assertEqual(info["endpoint"], ORIGIN + "/mcp")
        token = info["token"]
        self.assertNotIn(self.web.cookies[settings.SESSION_COOKIE_NAME], token)
        self.assertEqual(self.rpc(token, "tools/list", Origin="https://elsewhere.invalid").status_code, 403)
        result = self.rpc(token, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                               "clientInfo": {"name": "drapo-check", "version": "1"}})
        self.assertEqual(result.status_code, 200)
        self.assertIn("tools", result.json()["result"]["capabilities"])
        available = self.rpc(token, "tools/list").json()["result"]["tools"]
        self.assertEqual({t["name"] for t in available}, {"list_characters", "get_progress", "list_stages",
                                                          "get_job_log", "get_job_screenshot"})
        for tool in available:
            name = tool["name"]
            if name in ("get_job_log", "get_job_screenshot"):
                continue  # Dedicated diagnostics tests provide jobs with and without images.
            args = {} if name == "list_characters" else {"game_id": str(self.t.pk)}
            result = self.rpc(token, "tools/call", {"name": name, "arguments": args}).json()["result"]
            self.assertFalse(result.get("isError"), name)
            text = result["content"][0]["text"]
            self.assertIn({"list_characters": "Rowan", "get_progress": "active", "list_stages": "grass"}[name], text)
            for private in ("options", "phone_state", "provider", "$12.34", token):
                self.assertNotIn(private, text)
        self.assertEqual(Job.objects.count(), 0)

    def test_token_replacement_revocation_and_logout(self):
        self.sign_in("owner")
        first = self.issue().json()["token"]
        second = self.issue().json()["token"]
        self.assertEqual(self.rpc(first, "tools/list").status_code, 401)
        self.assertTrue(self.issue("revoke").json()["revoked"])
        self.assertEqual(self.rpc(second, "tools/list").status_code, 401)
        third = self.issue().json()["token"]
        self.assertEqual(self.web.post("/api/logout", json={}).status_code, 200)
        self.web.cookies.clear()
        self.assertEqual(self.rpc(third, "tools/list").status_code, 200)
        self.sign_in("owner")
        self.assertTrue(self.issue("revoke").json()["revoked"])
        self.assertEqual(self.rpc(third, "tools/list").status_code, 401)

    def test_token_survives_session_expiry_but_not_demotion(self):
        self.sign_in("owner")
        issued = self.issue().json()
        self.assertIsNone(issued["expires"])
        token = issued["token"]
        self.web.cookies.clear()
        self.assertEqual(self.rpc(token, "tools/list").status_code, 200)
        future = timezone.now() + timedelta(days=90)
        with patch("django.utils.timezone.now", return_value=future):
            self.assertEqual(self.rpc(token, "tools/list").status_code, 200)
        self.owner.is_superuser = False
        self.owner.save()
        self.assertEqual(self.rpc(token, "tools/list").status_code, 401)


class LocalShutdown(SimpleTestCase):
    def test_uvicorn_reraised_sigterm_still_runs_job_cleanup(self):
        # Never install a process-wide signal handler in the test runner.
        with tempfile.TemporaryDirectory() as state:
            env = dict(os.environ, DRAPO_COMPONENT="", DRAPO_WEB_STATE=state, DRAPO_TESTING="1",
                       DRAPO_ORIGIN="http://127.0.0.1:18931", DJANGO_SETTINGS_MODULE="portal.settings")
            subprocess.run([sys.executable, "-c", """
import signal
from unittest.mock import patch
import uvicorn
from portal import launch
launch.django.setup()

def immediate_shutdown(host, port):
    server = uvicorn.Server(uvicorn.Config(None, log_config=None))
    with server.capture_signals():
        signal.raise_signal(signal.SIGTERM)

with patch.object(launch, "call_command"), patch("portal.initialize.initialize"), \\
        patch("portal.jobs.recover"), patch("portal.jobs.shutdown") as shutdown, \\
        patch("portal.api.serve", immediate_shutdown):
    launch.serve()
    shutdown.assert_called_once_with()
    assert not launch.pidfile.exists()
"""], env=env, check=True, timeout=25, stdout=subprocess.DEVNULL)
