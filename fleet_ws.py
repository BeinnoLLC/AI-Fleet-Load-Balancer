"""Minimal RFC 6455 WebSocket client (stdlib only) for the controller -> hub tunnel."""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
import urllib.parse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WSClosed(Exception):
    pass


class WSClient:
    def __init__(self, sock):
        self.sock = sock
        self._lock = threading.Lock()
        self.closed = False

    @classmethod
    def connect(cls, url: str, headers: dict | None = None, timeout: float = 15.0, ctx=None) -> "WSClient":
        u = urllib.parse.urlparse(url)
        secure = u.scheme in ("wss", "https")
        port = u.port or (443 if secure else 80)
        raw = socket.create_connection((u.hostname, port), timeout=timeout)
        sock = (ctx or ssl.create_default_context()).wrap_socket(raw, server_hostname=u.hostname) if secure else raw
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        lines = [f"GET {path} HTTP/1.1", f"Host: {u.netloc}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise WSClosed("closed during handshake")
            buf += chunk
            if len(buf) > 65536:
                raise WSClosed("handshake too large")
        head, rest = buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode("latin1")
        if " 101 " not in status:
            sock.close()
            raise WSClosed(f"upgrade refused: {status}")
        acc = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if acc.lower() not in head.decode("latin1").lower():
            sock.close()
            raise WSClosed("bad Sec-WebSocket-Accept")
        c = cls(sock)
        c._buf = rest
        sock.settimeout(None)
        return c

    _buf = b""

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                self.closed = True
                raise WSClosed("connection closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        hdr = bytes([0x80 | opcode])
        n = len(payload)
        mask = os.urandom(4)
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)) if n < 4096 else _mask_big(payload, mask)
        with self._lock:
            self.sock.sendall(hdr + mask + masked)

    def send_text(self, s: str) -> None:
        self._send_frame(0x1, s.encode())

    def recv(self) -> str | None:
        """Next text message, or None when the peer closed. Answers pings itself."""
        msg, op0 = b"", None
        while True:
            b0, b1 = self._read(2)
            fin, op = b0 & 0x80, b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if n > 32 * 1024 * 1024:
                raise WSClosed("frame too large")
            mask = self._read(4) if b1 & 0x80 else None
            data = self._read(n) if n else b""
            if mask:
                data = _mask_big(data, mask)
            if op == 0x8:
                self.closed = True
                try:
                    self._send_frame(0x8, data[:2])
                except OSError:
                    pass
                return None
            if op == 0x9:
                self._send_frame(0xA, data)
                continue
            if op == 0xA:
                continue
            if op in (0x1, 0x2):
                op0 = op
                msg = data
            else:  # continuation
                msg += data
            if fin:
                return msg.decode("utf-8", "replace")

    def close(self) -> None:
        self.closed = True
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _mask_big(data: bytes, mask: bytes) -> bytes:
    if not data:
        return data
    n = len(data)
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
