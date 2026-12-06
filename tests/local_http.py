"""Loopback HTTP server for tests."""
from __future__ import annotations

import socketserver
from http.server import ThreadingHTTPServer


class LocalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        # HTTPServer.server_bind resolves the bound address back to a host name.
        # On GitHub's macOS runners that lookup takes 35 seconds in every new
        # process, which made each test that starts a server process that slow.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
