from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "skills" / "asynx" / "runtime"))

from asxlib import AsxError, AsynxClient
from asxlib import client as client_module
from local_http import LocalHTTPServer

# A service elsewhere: its download addresses must not lead into this network.
REMOTE_BASE = "https://asynx.example/api"
_real_getaddrinfo = socket.getaddrinfo
_real_public_address = client_module._public_address


def _resolving(names: dict[str, list[str]]) -> Any:
    """getaddrinfo that answers the given names and resolves everything else normally."""

    def lookup(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        answers = names.get(host)
        if answers is None:
            return _real_getaddrinfo(host, port, *args, **kwargs)
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in answers
        ]

    return lookup


class AssetHandler(BaseHTTPRequestHandler):
    requests: ClassVar[list[tuple[str, str | None]]] = []
    redirect_target: ClassVar[str | None] = None

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        type(self).requests.append((self.path, self.headers.get("Authorization")))
        if self.path == "/huge-error":
            self.send_response(404)
            self.send_header("Content-Length", str(64 * 1024 * 1024))
            self.end_headers()
            return
        target = type(self).redirect_target
        if self.path == "/redirect" and target:
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()
            return
        body = b"asset-bytes"
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class AssetClientTestCase(unittest.TestCase):
    def setUp(self) -> None:
        AssetHandler.requests = []
        AssetHandler.redirect_target = None
        self.servers: list[LocalHTTPServer] = []
        self.threads: list[threading.Thread] = []

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(timeout=2)

    def _start_server(self) -> str:
        server = LocalHTTPServer(("127.0.0.1", 0), AssetHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append(server)
        self.threads.append(thread)
        host, port = server.server_address[:2]
        host_text = host.decode("ascii") if isinstance(host, bytes) else str(host)
        return f"http://{host_text}:{int(port)}"

    def test_default_endpoint_keeps_authorization(self) -> None:
        base_url = self._start_server()
        client = AsynxClient(base_url, "asx-test-key")
        metrics: dict[str, Any] = {}

        body, content_type = client.asset("task/one", 0, metrics=metrics)

        self.assertEqual(body, b"asset-bytes")
        self.assertEqual(content_type, "image/png")
        self.assertEqual(metrics["source"], "asset_endpoint")
        self.assertIsNone(metrics["download_url"])
        self.assertGreaterEqual(metrics["ttfb_seconds"], 0.0)
        self.assertGreaterEqual(metrics["transfer_seconds"], 0.0)
        self.assertEqual(metrics["bytes"], len(body))
        self.assertEqual(
            AssetHandler.requests,
            [("/v1/tasks/task%2Fone/assets/0", "Bearer asx-test-key")],
        )

    def test_cross_origin_download_url_does_not_send_authorization(self) -> None:
        base_url = self._start_server()
        download_url = self._start_server() + "/asset.png"
        client = AsynxClient(base_url, "asx-test-key")
        metrics: dict[str, Any] = {}

        body, _content_type = client.asset("task", 0, download_url, metrics=metrics)

        self.assertEqual(body, b"asset-bytes")
        self.assertEqual(metrics["source"], "download_url")
        self.assertEqual(metrics["download_url"], download_url)
        self.assertEqual(metrics["bytes"], len(body))
        self.assertEqual(AssetHandler.requests, [("/asset.png", None)])

    def test_cross_origin_redirect_does_not_leak_authorization(self) -> None:
        base_url = self._start_server()
        target_url = self._start_server() + "/asset.png"
        AssetHandler.redirect_target = target_url
        client = AsynxClient(base_url, "asx-test-key")

        body, _content_type = client.asset("task", 0, base_url + "/redirect")

        self.assertEqual(body, b"asset-bytes")
        self.assertEqual(
            AssetHandler.requests,
            [("/redirect", "Bearer asx-test-key"), ("/asset.png", None)],
        )

    def test_download_url_rejects_unsafe_urls(self) -> None:
        base_url = self._start_server()
        client = AsynxClient(base_url, "asx-test-key")

        for download_url in (
            "file:///tmp/image.png",
            "ftp://example.com/image.png",
            "http://user:pass@example.com/image.png",
            "http://example.com/image.png#fragment",
            " http://example.com/image.png",
        ):
            with self.subTest(download_url=download_url):
                with self.assertRaises(AsxError) as caught:
                    client.asset("task", 0, download_url)
                self.assertEqual(caught.exception.code, "invalid_asset_url")

        self.assertEqual(AssetHandler.requests, [])

    def test_redirect_rejects_unsafe_location(self) -> None:
        base_url = self._start_server()
        AssetHandler.redirect_target = "file:///tmp/image.png"
        client = AsynxClient(base_url, "asx-test-key")

        with self.assertRaises(AsxError) as caught:
            client.asset("task", 0, base_url + "/redirect")

        self.assertEqual(caught.exception.code, "invalid_asset_redirect")
        self.assertEqual(AssetHandler.requests, [("/redirect", "Bearer asx-test-key")])


    def test_download_refuses_addresses_inside_the_network(self) -> None:
        # Guards against a download URL reaching this machine or its LAN via
        # names, shorthand IP forms or ranges the old literal-IP check missed.
        client = AsynxClient(REMOTE_BASE, "asx-test-key")
        for download_url in (
            "http://localhost:9/asset.png",
            "http://127.1:9/asset.png",
            "http://2130706433:9/asset.png",
            "http://[::ffff:127.0.0.1]:9/asset.png",
            "http://0.0.0.0:9/asset.png",
            "http://10.0.0.1:9/asset.png",
            "http://100.64.0.1:9/asset.png",
            "http://169.254.169.254/latest/meta-data",
        ):
            with self.subTest(download_url=download_url):
                host = urlsplit(download_url).hostname
                try:
                    socket.getaddrinfo(host, 9)
                except OSError:
                    # Windows does not resolve shorthand forms such as 127.1, so they reach nothing.
                    self.skipTest(f"{host} does not resolve on this platform")
                with self.assertRaises(AsxError) as caught:
                    client.asset("task", 0, download_url)
                self.assertEqual(caught.exception.code, "asset_address_blocked")

    def test_name_resolving_inward_is_refused_and_connection_uses_the_checked_address(self) -> None:
        # A later DNS answer (rebinding) must not change where the checked connection goes.
        local = self._start_server()
        port = int(local.rsplit(":", 1)[1])
        client = AsynxClient(REMOTE_BASE, "asx-test-key")
        url = f"http://cdn.example:{port}/asset.png"
        with patch.dict(os.environ, {"no_proxy": "*"}):
            with patch("socket.getaddrinfo", _resolving({"cdn.example": ["10.0.0.5"]})):
                with self.assertRaises(AsxError) as caught:
                    client.asset("task", 0, url)
                self.assertEqual(caught.exception.code, "asset_address_blocked")

            answers = iter([["127.0.0.1"]])
            rebinding = {"cdn.example": ["::1"]}

            def lookup(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
                if host == "cdn.example":
                    return _resolving({host: next(answers, rebinding[host])})(host, port)
                return _real_getaddrinfo(host, port, *args, **kwargs)

            # Stand in for a public address: the test server listens on loopback.
            public = lambda value: value == "127.0.0.1" or _real_public_address(value)
            with patch("socket.getaddrinfo", lookup), patch.object(
                client_module, "_public_address", public
            ), patch.object(client_module.time, "sleep"):
                body, _content_type = client.asset("task", 0, url)

        self.assertEqual(body, b"asset-bytes")
        self.assertEqual(AssetHandler.requests, [("/asset.png", None)])

    def test_redirect_into_the_network_is_refused(self) -> None:
        # A storage redirect must not reach the cloud metadata service or the LAN.
        local = self._start_server()
        AssetHandler.redirect_target = "http://169.254.169.254/latest/meta-data"
        client = AsynxClient(REMOTE_BASE, "asx-test-key")
        public = lambda value: value == "127.0.0.1" or _real_public_address(value)
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"no_proxy": "*"}
        ), patch.object(client_module, "_public_address", public):
            destination = Path(directory) / "video.part"
            with self.assertRaises(AsxError) as caught:
                client.asset_to_file("task", 0, destination, local + "/redirect")
            self.assertFalse(destination.exists())
        self.assertEqual(caught.exception.code, "asset_address_blocked")
        self.assertEqual(AssetHandler.requests, [("/redirect", None)])

    def test_local_proxy_still_carries_public_downloads(self) -> None:
        # Proxies such as Clash listen on 127.0.0.1; only the target is checked through them.
        proxy = self._start_server()
        client = AsynxClient(REMOTE_BASE, "asx-test-key")
        names = {"cdn.example": ["93.184.215.14"], "inner.example": ["192.168.1.10"]}
        with patch.dict(os.environ, {"http_proxy": proxy, "no_proxy": ""}), patch(
            "socket.getaddrinfo", _resolving(names)
        ):
            body, _content_type = client.asset("task", 0, "http://cdn.example/asset.png")
            with self.assertRaises(AsxError) as caught:
                client.asset("task", 0, "http://inner.example/asset.png")

        self.assertEqual(body, b"asset-bytes")
        self.assertEqual(caught.exception.code, "asset_address_blocked")
        self.assertEqual(AssetHandler.requests, [("http://cdn.example/asset.png", None)])

    def test_error_answer_from_storage_is_size_limited(self) -> None:
        # An oversized error body from third-party storage must not be read into memory.
        base_url = self._start_server()
        client = AsynxClient(base_url, "asx-test-key")

        with self.assertRaises(AsxError) as caught:
            client.asset("task", 0, base_url + "/huge-error")

        self.assertEqual(caught.exception.code, "response_too_large")

if __name__ == "__main__":
    unittest.main()
