"""Cloudflare Access JWT verification (RS256, stdlib only) for the site API served behind the medianet tunnel.

Checks signature against the team's JWKS, issuer, audience tag, exp and nbf. Keys are cached for an hour and
re-fetched (rate limited) when a token names an unknown kid.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.request

# DER prefix of DigestInfo for SHA-256 (RFC 8017 9.2)
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _rs256_ok(n: int, e: int, signing_input: bytes, sig: bytes) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    t = _SHA256_PREFIX + hashlib.sha256(signing_input).digest()
    if k < len(t) + 11:
        return False
    return em == b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


class AccessVerifier:
    def __init__(self, team_domain: str, audience: str, jwks_fetch=None):
        self.team = team_domain.strip().removeprefix("https://").strip("/")
        self.aud = audience
        self._fetch = jwks_fetch or self._http_fetch
        self._keys: dict = {}
        self._at = 0.0
        self._tried = 0.0
        self._lock = threading.Lock()

    def _http_fetch(self) -> dict:
        req = urllib.request.Request(f"https://{self.team}/cdn-cgi/access/certs", headers={"User-Agent": "openjev-fleet"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.load(r)

    def _refresh(self, force=False) -> None:
        now = time.time()
        with self._lock:
            if not force and self._keys and now - self._at < 3600:
                return
            if now - self._tried < 30:   # never hammer Cloudflare when a bad kid keeps arriving
                return
            self._tried = now
            try:
                jwks = self._fetch()
            except Exception:
                return
            keys = {}
            for k in jwks.get("keys", []):
                if k.get("kty") == "RSA" and k.get("kid"):
                    keys[k["kid"]] = (int.from_bytes(_b64(k["n"]), "big"), int.from_bytes(_b64(k["e"]), "big"))
            if keys:
                self._keys, self._at = keys, now

    def verify(self, token: str) -> dict | None:
        """Claims dict when the token is valid for this team and audience, else None."""
        try:
            h, p, s = token.split(".")
            head, claims = json.loads(_b64(h)), json.loads(_b64(p))
            if head.get("alg") != "RS256":
                return None
            self._refresh()
            if head.get("kid") not in self._keys:
                self._refresh(force=True)
            key = self._keys.get(head.get("kid"))
            if not key or not _rs256_ok(key[0], key[1], f"{h}.{p}".encode(), _b64(s)):
                return None
            now = time.time()
            aud = claims.get("aud")
            if self.aud not in (aud if isinstance(aud, list) else [aud]):
                return None
            if claims.get("iss") != f"https://{self.team}":
                return None
            if float(claims.get("exp", 0)) < now - 30 or float(claims.get("nbf", 0)) > now + 30:
                return None
            return claims
        except Exception:
            return None
