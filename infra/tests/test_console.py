"""Exercise loopback protections without listening on a port or contacting Google."""
from contextlib import ExitStack
from io import BytesIO
import unittest
from unittest.mock import Mock, patch

import console


class Socket:
    def __init__(self, wire):
        self.input = BytesIO(wire)
        self.output = BytesIO()

    def makefile(self, *args):
        return self.input

    def sendall(self, data):
        self.output.write(data)


class Loopback(unittest.TestCase):
    def setUp(self):
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        self.token = mocks.enter_context(patch("console.identity", return_value="stub-id-token"))
        self.connection = mocks.enter_context(patch("console.HTTPSConnection"))
        self.response = response = self.connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b"{}"
        response.getheaders.return_value = [
            ("Authorization", "Bearer stub-id-token"),
            ("Set-Cookie", "external=bad"),
            ("Set-Cookie", console.COOKIE + "=safe; Secure; HttpOnly"),
        ]

    def call(self, headers, method="GET", path="/api/session", data=""):
        socket = Socket(f"{method} {path} HTTP/1.0\r\n{headers}\r\n\r\n{data}".encode())
        console.Console(socket, ("127.0.0.1", 3000), Mock())
        return socket.output.getvalue()

    def test_forward_only_drapo_cookie_and_fixed_host(self):
        result = self.call(f"Host: {console.LOCAL}\r\nCookie: other=local; {console.COOKIE}=abc")
        self.connection.assert_called_once_with(console.UPSTREAM, timeout=100)
        headers = self.connection.return_value.request.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer stub-id-token")
        self.assertEqual(headers["Cookie"], console.COOKIE + "=abc")
        self.assertIn(b"200 OK", result)
        self.assertIn(b"=safe; Secure; HttpOnly", result)
        self.assertNotIn(b"external", result)
        self.assertNotIn(b"stub-id-token", result)

    def test_events_forward_each_chunk_before_eof(self):
        path = "/api/events?game=demo"
        socket = Socket((f"GET {path} HTTP/1.1\r\nHost: {console.LOCAL}\r\nOrigin: {console.ORIGIN}\r\n"
                         f"Cookie: {console.COOKIE}=abc\r\nSec-Fetch-Site: same-origin\r\n"
                         "Connection: keep-alive\r\nAccept-Encoding: gzip\r\n\r\n").encode())
        self.response.getheaders.return_value.extend([
            ("Content-Type", "text/event-stream; charset=utf-8"), ("Transfer-Encoding", "chunked"),
            ("Connection", "keep-alive"), ("Cache-Control", "public"),
        ])
        event = b"retry: 1500\nevent: snapshot\ndata: {}\n\n"

        def chunks():
            self.assertIn(b"200 OK", socket.output.getvalue())
            yield event
            self.assertTrue(socket.output.getvalue().endswith(event))
            yield b": ping\n\n"
            self.assertTrue(socket.output.getvalue().endswith(b": ping\n\n"))
            yield b""

        self.response.read1.side_effect = chunks()
        console.Console(socket, ("127.0.0.1", 3000), Mock())
        request = self.connection.return_value.request.call_args
        self.assertEqual(request.args, ("GET", path))
        self.assertIsNone(request.kwargs["body"])
        headers = request.kwargs["headers"]
        self.assertEqual(headers["Origin"], "https://" + console.UPSTREAM)
        self.assertEqual(headers["Accept"], "text/event-stream")
        self.assertEqual(headers["Accept-Encoding"], "identity")
        self.assertEqual(headers["Cookie"], console.COOKIE + "=abc")
        self.assertNotIn("Connection", headers)
        result = socket.output.getvalue()
        self.assertIn(b"Connection: close", result)
        self.assertIn(b"private, no-store, no-transform", result)
        for unwanted in (b"Content-Length", b"Transfer-Encoding", b"keep-alive", b"public", b"stub-id-token"):
            self.assertNotIn(unwanted, result)
        self.response.read.assert_not_called()
        self.response.close.assert_called_once()
        self.connection.return_value.close.assert_called_once()

    def test_stream_disconnect_closes_upstream_without_html_error(self):
        self.response.getheaders.return_value = [("Content-Type", "text/event-stream")]
        self.response.read1.side_effect = [b": ping\n\n", b"next"]
        socket = Socket(f"GET /api/events HTTP/1.1\r\nHost: {console.LOCAL}\r\n\r\n".encode())

        def write(data):
            if data == b": ping\n\n":
                raise BrokenPipeError()
            socket.output.write(data)

        socket.sendall = write
        console.Console(socket, ("127.0.0.1", 3000), Mock())
        self.assertIn(b"200 OK", socket.output.getvalue())
        self.assertNotIn(b"502", socket.output.getvalue())
        self.response.read1.assert_called_once()
        self.response.close.assert_called_once()
        self.connection.return_value.close.assert_called_once()

    def test_events_auth_error_has_normal_json_body(self):
        self.response.status = 401
        self.response.getheaders.return_value = [("Content-Type", "application/json")]
        result = self.call(f"Host: {console.LOCAL}", path="/api/events")
        self.assertIn(b"401 Unauthorized", result)
        self.assertIn(b"Content-Length: 2", result)
        self.assertTrue(result.endswith(b"{}"))
        self.response.read1.assert_not_called()

    def test_unexpected_stream_response_is_closed_without_buffering(self):
        self.response.getheaders.return_value = [("Content-Type", "text/html")]
        result = self.call(f"Host: {console.LOCAL}", path="/api/events")
        self.assertIn(b"502", result)
        self.response.read.assert_not_called()
        self.response.read1.assert_not_called()
        self.response.close.assert_called_once()
        self.connection.return_value.close.assert_called_once()

    def test_json_body_keeps_browser_origin_without_forwarding_hop_headers(self):
        result = self.call(f"Host: {console.LOCAL}\r\nOrigin: {console.ORIGIN}\r\nContent-Type: application/json\r\n"
                           "X-CSRFToken: token\r\nContent-Length: 2\r\nConnection: keep-alive",
                           "POST", "/api/login", "{}")
        self.assertIn(b"200 OK", result)
        sent = self.connection.return_value.request.call_args.kwargs
        self.assertEqual(sent["body"], b"{}")
        self.assertEqual(sent["headers"]["Origin"], console.ORIGIN)
        self.assertEqual(sent["headers"]["X-CSRFToken"], "token")
        self.assertNotIn("Connection", sent["headers"])
        self.assertNotIn("Content-Length", sent["headers"])

    def test_invalid_host_origin_method_body_or_path_rejected_before_auth(self):
        host = f"Host: {console.LOCAL}"
        valid_post = host + f"\r\nOrigin: {console.ORIGIN}\r\nContent-Type: application/json"
        for headers, method, path in [
            ("Host: invalid", "GET", "/"), (host+"\r\n"+host, "GET", "/"),
            (host, "GET", "https://elsewhere.invalid/"), (host, "GET", "//elsewhere.invalid/"),
            (host, "POST", "/api/login"), (host+"\r\nOrigin: https://other.invalid", "GET", "/"),
            (host+"\r\nSec-Fetch-Site: cross-site", "GET", "/"),
            (host+"\r\nTransfer-Encoding: chunked", "POST", "/api/login"),
            (host+"\r\nContent-Length: 200000", "POST", "/api/login"),
            (host+"\r\nOrigin: https://elsewhere.invalid", "GET", "/api/events"),
            (host+f"\r\nOrigin: {console.ORIGIN}\r\nOrigin: https://elsewhere.invalid", "GET", "/api/events"),
            (host+"\r\nSec-Fetch-Site: same-origin\r\nSec-Fetch-Site: cross-site", "GET", "/api/events"),
            (host+"\r\nTransfer-Encoding:", "GET", "/api/events"),
            (host+"\r\nContent-Encoding: gzip", "GET", "/api/events"),
            (host+"\r\nContent-Length: +0", "GET", "/api/events"),
            (host+"\r\nContent-Length: 1", "GET", "/api/events"),
            (host+"\r\nContent-Length: 0\r\nContent-Length: 0", "GET", "/api/events"),
            (valid_post+"\r\nContent-Length: 2", "POST", "/api/login"),  # truncated
            (host, "GET", "/metadata"), (host, "DELETE", "/api/login"), (host, "GET", "/mcp"),
        ]:
            self.assertNotIn(b"200 OK", self.call(headers, method, path))
        self.token.assert_not_called()
        self.connection.assert_not_called()
