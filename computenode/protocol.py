"""Wire protocol shared by the compute node and the trading host.

Both sides have an Ed25519 key pair. Nothing is encrypted (use it on your LAN / VPN), but everything
is authenticated:

Requests (host -> node) carry four headers:
    X-AT-Key    host public key (base64url)
    X-AT-Time   unix seconds
    X-AT-Nonce  random, never reused
    X-AT-Sig    signature over  REQ_TAG \\n METHOD \\n PATH \\n time \\n nonce \\n sha256(body)
The node only answers keys it trusts, rejects stale timestamps and replayed nonces.

Responses (node -> host) are signed with the node key and bound to the request's nonce, so a
response can't be forged, altered or replayed by anything in between:
    plain:   header X-AT-Sig over  RES_TAG \\n nonce \\n status \\n sha256(body)
    stream:  one JSON object per line {"s": seq, "l": "<ollama line>", "g": sig}
             sig over STR_TAG \\n nonce \\n seq \\n line, ending with {"s": seq, "end": true, "g": sig}
             over ... \\n seq \\n END. A stream without its signed END is treated as cut off.

Trust is TOFU (trust on first use), like SSH: the host pins a node's key the first time it pairs,
and a node trusts the first host that pairs with it (later hosts need `computenode pair` on the node).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

VERSION = 1
REQ_TAG, RES_TAG, STR_TAG = "AITRADER-REQ-v1", "AITRADER-RES-v1", "AITRADER-STR-v1"
MAX_SKEW = 300          # seconds of clock difference tolerated between host and node
H_KEY, H_TIME, H_NONCE, H_SIG = "X-AT-Key", "X-AT-Time", "X-AT-Nonce", "X-AT-Sig"


class AuthError(Exception):
    pass


def b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sha256(b: bytes) -> str:
    return hashlib.sha256(b or b"").hexdigest()


def fingerprint(pub_b64: str) -> str:
    """SSH-style fingerprint of a public key: SHA256:<base64>."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(b64d(pub_b64)).digest()).decode().rstrip("=")


# ---------------------------------------------------------------------------
class Identity:
    """An Ed25519 key pair stored in one file (private key, PKCS8 PEM, mode 600)."""

    def __init__(self, key: Ed25519PrivateKey):
        self.key = key
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.public = b64e(raw)
        self.fingerprint = fingerprint(self.public)

    @classmethod
    def load_or_create(cls, path) -> "Identity":
        path = os.fspath(path)
        if os.path.exists(path):
            with open(path, "rb") as f:
                return cls(serialization.load_pem_private_key(f.read(), password=None))
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        return cls(key)

    def sign(self, msg: str) -> str:
        return b64e(self.key.sign(msg.encode()))


def verify(pub_b64: str, msg: str, sig_b64: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(b64d(pub_b64)).verify(b64d(sig_b64), msg.encode())
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# requests
def req_message(method: str, path: str, ts: str, nonce: str, body: bytes) -> str:
    return "\n".join([REQ_TAG, method.upper(), path, ts, nonce, sha256(body)])


def sign_request(ident: Identity, method: str, path: str, body: bytes = b"") -> dict:
    ts, nonce = str(int(time.time())), secrets.token_urlsafe(18)
    return {H_KEY: ident.public, H_TIME: ts, H_NONCE: nonce,
            H_SIG: ident.sign(req_message(method, path, ts, nonce, body))}


class NonceCache:
    """Remembers nonces for the skew window so a captured request can't be replayed."""

    def __init__(self):
        self.seen: dict[str, float] = {}

    def check(self, nonce: str) -> bool:
        now = time.time()
        if len(self.seen) > 5000:
            self.seen = {n: t for n, t in self.seen.items() if now - t < 2 * MAX_SKEW}
        if nonce in self.seen:
            return False
        self.seen[nonce] = now
        return True


def check_request(headers, method: str, path: str, body: bytes, nonces: NonceCache) -> str:
    """Verify a signed request. Returns the caller's public key; raises AuthError."""
    key, ts, nonce, sig = (headers.get(h) for h in (H_KEY, H_TIME, H_NONCE, H_SIG))
    if not (key and ts and nonce and sig):
        raise AuthError("unsigned request")
    try:
        skew = abs(time.time() - int(ts))
    except ValueError:
        raise AuthError("bad timestamp")
    if skew > MAX_SKEW:
        raise AuthError(f"clock difference of {skew:.0f}s (max {MAX_SKEW}s): check the time on both machines")
    if not verify(key, req_message(method, path, ts, nonce, body), sig):
        raise AuthError("bad signature")
    if not nonces.check(nonce):
        raise AuthError("replayed request")
    return key


# ---------------------------------------------------------------------------
# responses
def res_message(nonce: str, status: int, body: bytes) -> str:
    return "\n".join([RES_TAG, nonce, str(status), sha256(body)])


def str_message(nonce: str, seq: int, line: str) -> str:
    return "\n".join([STR_TAG, nonce, str(seq), line])


def stream_line(ident: Identity, nonce: str, seq: int, line: str) -> bytes:
    return (json.dumps({"s": seq, "l": line, "g": ident.sign(str_message(nonce, seq, line))}) + "\n").encode()


def stream_end(ident: Identity, nonce: str, seq: int) -> bytes:
    return (json.dumps({"s": seq, "end": True, "g": ident.sign(str_message(nonce, seq, "END"))}) + "\n").encode()


class StreamVerifier:
    """Host side: check each signed stream line in order; yields the original Ollama lines."""

    def __init__(self, node_pub: str, nonce: str):
        self.pub, self.nonce, self.seq, self.ended = node_pub, nonce, 0, False

    def feed(self, raw: bytes | str) -> str | None:
        if self.ended:
            raise AuthError("data after end of stream")
        try:
            o = json.loads(raw)
        except ValueError:
            raise AuthError("malformed stream line")
        if o.get("s") != self.seq:
            raise AuthError("stream lines out of order")
        if o.get("end"):
            if not verify(self.pub, str_message(self.nonce, self.seq, "END"), o.get("g", "")):
                raise AuthError("bad end-of-stream signature")
            self.ended = True
            return None
        line = o.get("l", "")
        if not verify(self.pub, str_message(self.nonce, self.seq, line), o.get("g", "")):
            raise AuthError("bad signature on stream line")
        self.seq += 1
        return line
