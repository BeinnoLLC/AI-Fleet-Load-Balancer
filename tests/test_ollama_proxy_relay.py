"""fleet/ollama-proxy.py (sonic's LAN proxy) must not leak a thread + epoll fd per connection."""
import importlib.util
import os
import socket
import socketserver
import threading
import time
import unittest

HERE = os.path.dirname(__file__)
spec = importlib.util.spec_from_file_location("ollama_proxy", os.path.join(HERE, "..", "fleet", "ollama-proxy.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.recv(65536)
        self.request.sendall(b"y" * 2_000_000)   # far bigger than one recv chunk / socket buffer


class Relay(unittest.TestCase):
    def test_connections_do_not_leak_threads_or_fds(self):
        up = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
        up.daemon_threads = True
        threading.Thread(target=up.serve_forever, daemon=True).start()
        proxy.TARGET_HOST, proxy.TARGET_PORT = "127.0.0.1", up.server_address[1]
        srv = proxy.Server(("127.0.0.1", 0), proxy.Proxy)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        fds0 = len(os.listdir("/proc/self/fd"))
        threads0 = threading.active_count()
        payload = b"GET /api/version HTTP/1.0\r\n\r\n"
        held = []   # like an HTTP keep-alive pool: the client keeps its end open after the upstream closed
        for _ in range(40):
            c = socket.socket()
            c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)   # a slow LAN reader: the send buffer fills
            c.settimeout(5)
            c.connect(srv.server_address)
            held.append(c)
            c.sendall(payload)
            time.sleep(0.05)
            got = b""
            while True:
                b = c.recv(1 << 20)
                if not b:
                    break
                got += b
            self.assertEqual(len(got), 2_000_000)
        # relay threads finish asynchronously after the upstream closes: poll until both counts settle (up to 15 s)
        # instead of one fixed sleep, which flaked on a loaded host (autopublish run 2026-12-16)
        deadline = time.time() + 15
        while True:
            extra_threads = threading.active_count() - threads0
            extra_fds = len(os.listdir("/proc/self/fd")) - fds0
            if (extra_threads < 5 and extra_fds < 8 + len(held)) or time.time() > deadline:
                break
            time.sleep(0.1)
        self.assertLess(extra_threads, 5)
        self.assertLess(extra_fds, 8 + len(held))
        for c in held:
            c.close()
        srv.shutdown(); up.shutdown(); srv.server_close(); up.server_close()


if __name__ == "__main__":
    unittest.main()
