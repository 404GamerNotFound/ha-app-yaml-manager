import io
import json
import os
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from yaml_manager.api import create_handler


class IngressAccessTests(unittest.TestCase):
    def request(self, method, path, protected, origin="127.0.0.1", token=""):
        backend = SimpleNamespace(json_bytes=lambda value: json.dumps(value).encode())
        handler = object.__new__(create_handler(backend))
        handler.client_address = (origin, 12345)
        handler.raw_requestline = f"{method} {path} HTTP/1.0\r\n".encode()
        # Simulate the kernel-reported peer; the forwarded headers are spoofed.
        handler.rfile = io.BytesIO(b"X-Forwarded-For: 172.30.32.2\r\nX-Remote-User-Id: spoof\r\n\r\n")
        handler.wfile = io.BytesIO()
        with patch.dict(os.environ, {"HA_INGRESS_ONLY": protected, "SUPERVISOR_TOKEN": token}):
            accepted = handler.parse_request()
            if accepted and method == "GET" and path == "/health":
                handler.do_GET()
        return accepted, handler.wfile.getvalue()

    def test_denies_non_supervisor_for_all_methods(self):
        for method in ("GET", "POST", "PUT", "DELETE"):
            with self.subTest(method=method):
                accepted, response = self.request(method, "/api/file", "1")
                self.assertFalse(accepted)
                self.assertIn(b"HTTP/1.0 403 ", response)

    def test_allows_supervisor_health_request(self):
        accepted, response = self.request("GET", "/health", "1", "172.30.32.2")
        self.assertTrue(accepted)
        self.assertIn(b"200 OK", response)

    def test_local_development_health_request(self):
        accepted, response = self.request("GET", "/health", "0")
        self.assertTrue(accepted)
        self.assertIn(b"200 OK", response)

    def test_supervisor_token_enforces_ingress_even_without_flag(self):
        accepted, response = self.request("GET", "/health", "0", token="dummy")
        self.assertFalse(accepted)
        self.assertIn(b"HTTP/1.0 403 ", response)
