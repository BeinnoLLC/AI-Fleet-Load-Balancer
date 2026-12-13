"""Pure-python Ed25519 (RFC 8032) so release signing needs no third-party package.

Used for: signing release manifests on the main hub and verifying them on every
node / site controller (the public key is pinned on the node at join time).
Slow (a few ms per operation) but only touched a handful of times per update.
"""
from __future__ import annotations

import hashlib
import json
import os

_q = 2 ** 255 - 19
_l = 2 ** 252 + 27742317777372353535851937790883648493
_d = -121665 * pow(121666, _q - 2, _q) % _q
_I = pow(2, (_q - 1) // 4, _q)


def _H(m: bytes) -> bytes:
    return hashlib.sha512(m).digest()


def _add(P, Q):
    A = (P[1] - P[0]) * (Q[1] - Q[0]) % _q
    B = (P[1] + P[0]) * (Q[1] + Q[0]) % _q
    C = 2 * P[3] * Q[3] * _d % _q
    D = 2 * P[2] * Q[2] % _q
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % _q, G * H % _q, F * G % _q, E * H % _q)


def _mul(s: int, P):
    Q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            Q = _add(Q, P)
        P = _add(P, P)
        s >>= 1
    return Q


def _compress(P) -> bytes:
    zi = pow(P[2], _q - 2, _q)
    x, y = P[0] * zi % _q, P[1] * zi % _q
    return int(y | ((x & 1) << 255)).to_bytes(32, "little")


def _recover_x(y: int, sign: int):
    if y >= _q:
        return None
    x2 = (y * y - 1) * pow(_d * y * y + 1, _q - 2, _q) % _q
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_q + 3) // 8, _q)
    if (x * x - x2) % _q != 0:
        x = x * _I % _q
    if (x * x - x2) % _q != 0:
        return None
    if (x & 1) != sign:
        x = _q - x
    return x


def _decompress(s: bytes):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _q)


_By = 4 * pow(5, _q - 2, _q) % _q
_Bx = _recover_x(_By, 0)
_G = (_Bx, _By, 1, _Bx * _By % _q)


def _expand(seed: bytes):
    h = _H(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def generate_keypair() -> tuple[str, str]:
    seed = os.urandom(32)
    return seed.hex(), public_key(seed.hex())


def public_key(seed_hex: str) -> str:
    a, _ = _expand(bytes.fromhex(seed_hex))
    return _compress(_mul(a, _G)).hex()


def sign(seed_hex: str, msg: bytes) -> str:
    seed = bytes.fromhex(seed_hex)
    a, prefix = _expand(seed)
    A = _compress(_mul(a, _G))
    r = int.from_bytes(_H(prefix + msg), "little") % _l
    Rs = _compress(_mul(r, _G))
    h = int.from_bytes(_H(Rs + A + msg), "little") % _l
    s = (r + h * a) % _l
    return (Rs + s.to_bytes(32, "little")).hex()


def verify(pub_hex: str, msg: bytes, sig_hex: str) -> bool:
    try:
        A = bytes.fromhex(pub_hex)
        sig = bytes.fromhex(sig_hex)
    except (ValueError, TypeError):
        return False
    if len(sig) != 64 or len(A) != 32:
        return False
    Apt, Rpt = _decompress(A), _decompress(sig[:32])
    if Apt is None or Rpt is None:
        return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _l:
        return False
    h = int.from_bytes(_H(sig[:32] + A + msg), "little") % _l
    return _compress(_mul(s, _G)) == _compress(_add(Rpt, _mul(h, Apt)))


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def fingerprint(pub_hex: str) -> str:
    return hashlib.sha256(bytes.fromhex(pub_hex)).hexdigest()[:16]
