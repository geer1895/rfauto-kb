"""Pure-stdlib RFC 8032 Ed25519 signing and verification (zero optional deps).

Uses only :mod:`hashlib`, :mod:`secrets`, and Python arbitrary-precision
integers so the core package stays strictly at 2 mandatory dependencies
(``typer``, ``pyyaml``) while delivering standard 32-byte public keys and
64-byte deterministic RFC 8032 signatures.
"""

from __future__ import annotations

import hashlib
import secrets

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, -1, _P)) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)

_Point = tuple[int, int, int, int]  # Extended coordinates (X, Y, Z, T)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = ((y * y - 1) * pow(_D * y * y + 1, -1, _P)) % _P
    if x2 == 0:
        return 0 if sign == 0 else None
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _SQRT_M1) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _base_point() -> _Point:
    y = (4 * pow(5, -1, _P)) % _P
    x = _recover_x(y, 0)
    assert x is not None
    return (x, y, 1, (x * y) % _P)


_BASE: _Point = _base_point()
_IDENTITY: _Point = (0, 1, 1, 0)


def _point_add(p1: _Point, p2: _Point) -> _Point:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * t1 * t2 * _D) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_mul(scalar: int, point: _Point) -> _Point:
    acc = _IDENTITY
    addend = point
    k = scalar
    while k > 0:
        if k & 1:
            acc = _point_add(acc, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return acc


def _points_equal(p1: _Point, p2: _Point) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    if (x1 * z2 - x2 * z1) % _P != 0:
        return False
    if (y1 * z2 - y2 * z1) % _P != 0:
        return False
    return True


def _encode_point(point: _Point) -> bytes:
    x, y, z, _ = point
    z_inv = pow(z, -1, _P)
    ax = (x * z_inv) % _P
    ay = (y * z_inv) % _P
    val = ay | ((ax & 1) << 255)
    return val.to_bytes(32, "little")


def _decode_point(raw: bytes) -> _Point | None:
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _expand_seed(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError(f"Ed25519 seed must be exactly 32 bytes, got {len(seed)}")
    digest = hashlib.sha512(seed).digest()
    a = int.from_bytes(digest[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, digest[32:]


def public_key_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte RFC 8032 Ed25519 public key from a 32-byte seed."""
    a, _prefix = _expand_seed(seed)
    return _encode_point(_point_mul(a, _BASE))


def generate_keypair(seed: bytes | None = None) -> tuple[bytes, bytes]:
    """Return ``(seed_32, public_key_32)`` using a supplied or CSPRNG seed."""
    raw_seed = secrets.token_bytes(32) if seed is None else bytes(seed)
    return raw_seed, public_key_from_seed(raw_seed)


def sign(seed: bytes, message: bytes) -> bytes:
    """Produce a deterministic 64-byte RFC 8032 Ed25519 signature."""
    a, prefix = _expand_seed(seed)
    pub = _encode_point(_point_mul(a, _BASE))
    r = int.from_bytes(hashlib.sha512(prefix + bytes(message)).digest(), "little") % _L
    r_enc = _encode_point(_point_mul(r, _BASE))
    k = int.from_bytes(hashlib.sha512(r_enc + pub + bytes(message)).digest(), "little") % _L
    s = (r + k * a) % _L
    return r_enc + s.to_bytes(32, "little")


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte RFC 8032 Ed25519 signature (strict canonical check)."""
    pk = bytes(public_key)
    sig = bytes(signature)
    if len(pk) != 32 or len(sig) != 64:
        return False
    a_pt = _decode_point(pk)
    if a_pt is None:
        return False
    r_bytes = sig[:32]
    r_pt = _decode_point(r_bytes)
    if r_pt is None:
        return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(r_bytes + pk + bytes(message)).digest(), "little") % _L
    lhs = _point_mul(s, _BASE)
    rhs = _point_add(r_pt, _point_mul(k, a_pt))
    return _points_equal(lhs, rhs)
