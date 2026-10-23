#!/usr/bin/env python3
"""Expose the local Ollama daemon on a user-owned fleet port."""
from __future__ import annotations

import selectors
import socket
import socketserver
import threading
from typing import cast

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 11435
TARGET_HOST = "127.0.0.1"
TARGET_PORT = 11434


def relay(left: socket.socket, right: socket.socket) -> None:
    sel = selectors.DefaultSelector()
    left.setblocking(False)
    right.setblocking(False)
    sel.register(left, selectors.EVENT_READ, right)
    sel.register(right, selectors.EVENT_READ, left)
    try:
        while True:
            events = sel.select()
            if not events:
                continue
            for key, _ in events:
                sock = cast(socket.socket, key.fileobj)
                data = sock.recv(1024 * 256)
                if not data:
                    return
                key.data.sendall(data)
    except (ConnectionError, OSError):
        pass
    finally:
        sel.close()


class Proxy(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        upstream = socket.create_connection((TARGET_HOST, TARGET_PORT), timeout=10)
        try:
            relay_thread = threading.Thread(target=relay, args=(self.request, upstream), daemon=True)
            relay_thread.start()
            relay(upstream, self.request)
            relay_thread.join(timeout=2)
        finally:
            upstream.close()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    with Server((LISTEN_HOST, LISTEN_PORT), Proxy) as server:
        server.serve_forever()
