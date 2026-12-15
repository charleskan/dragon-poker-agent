"""Exercise loopback protections without listening on a port or contacting Google."""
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
        self.token = self.enterContext(patch("console.identity", return_value="stub-id-token"))
        self.connection = self.enterContext(patch("console.HTTPSConnection"))
        response = self.connection.return_value.getresponse.return_value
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

    def test_invalid_host_origin_method_body_or_path_rejected_before_auth(self):
        host = f"Host: {console.LOCAL}"
        for headers, method, path in [
            ("Host: invalid", "GET", "/"), (host+"\r\n"+host, "GET", "/"),
            (host, "GET", "https://elsewhere.invalid/"), (host, "GET", "//elsewhere.invalid/"),
            (host, "POST", "/api/login"), (host+"\r\nOrigin: https://other.invalid", "GET", "/"),
            (host+"\r\nSec-Fetch-Site: cross-site", "GET", "/"),
            (host+"\r\nTransfer-Encoding: chunked", "POST", "/api/login"),
            (host+"\r\nContent-Length: 200000", "POST", "/api/login"),
            (host, "GET", "/metadata"), (host, "DELETE", "/api/login"),
        ]:
            self.assertNotIn(b"200 OK", self.call(headers, method, path))
        self.token.assert_not_called()
        self.connection.assert_not_called()
