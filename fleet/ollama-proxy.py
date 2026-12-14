#!/usr/bin/env python3
"""Expose the local Ollama daemon on a user-owned fleet port."""
from __future__ import annotations

import selectors
import socket
import socketserver
import threading

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 11435
TARGET_HOST = "127.0.0.1"
TARGET_PORT = 11434


def _shutdown(*socks: socket.socket) -> None:
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def relay(left: socket.socket, right: socket.socket, done: threading.Event | None = None) -> None:
    """Copy left -> right until either side ends.

    2026-12-14 fix (sonic "Server disconnected" every ~2 h): the old relay returned on EOF without waking
    its partner, which then sat in select() forever on a socket the handler had already closed: one thread
    and one epoll fd leaked per connection (439 epoll fds after 47 min), the process hit its 1024-file limit
    ("OSError: [Errno 24] Too many open files"), the watchdog restarted it and every in-flight stream was cut.
    Now EOF or an error shuts BOTH sockets down so the partner wakes, select() has a timeout, and the sockets
    stay blocking so sendall() never drops data with BlockingIOError on a full send buffer.
    """
    done = done or threading.Event()
    sel = selectors.DefaultSelector()
    try:
        sel.register(left, selectors.EVENT_READ)
        while not done.is_set():
            if not sel.select(timeout=1.0):
                continue
            data = left.recv(1024 * 256)
            if not data:
                break
            right.sendall(data)
    except (ConnectionError, OSError, ValueError):
        pass
    finally:
        done.set()
        _shutdown(left, right)
        sel.close()


class Proxy(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            upstream = socket.create_connection((TARGET_HOST, TARGET_PORT), timeout=10)
        except OSError:
            return
        upstream.settimeout(None)
        self.request.settimeout(None)
        done = threading.Event()
        try:
            relay_thread = threading.Thread(target=relay, args=(self.request, upstream, done), daemon=True)
            relay_thread.start()
            relay(upstream, self.request, done)
            relay_thread.join(timeout=5)
        finally:
            upstream.close()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    with Server((LISTEN_HOST, LISTEN_PORT), Proxy) as server:
        server.serve_forever()
