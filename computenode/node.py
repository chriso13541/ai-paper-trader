"""The compute node: a small authenticated front door for the Ollama on this machine.

Ollama itself stays on 127.0.0.1 (its default). Only this service listens on the network, and it
only answers trading hosts whose keys it trusts. Standard library + `cryptography`, nothing else.
"""
from __future__ import annotations

import http.client
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from computenode import protocol as P

__version__ = "1.0"
MAX_BODY = 8 * 1024 * 1024


# ---------------------------------------------------------------------------
# state: ~/.config/ai-trader-node (Linux/macOS) or %APPDATA%\ai-trader-node (Windows)
def home() -> Path:
    if os.environ.get("AT_NODE_HOME"):
        return Path(os.environ["AT_NODE_HOME"])
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "ai-trader-node"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ai-trader-node"


class State:
    """config.json + trusted.json, re-read when they change on disk, so CLI commands
    (`pair`, `trust remove`) take effect on a running node immediately."""

    DEFAULTS = {"name": socket.gethostname().split(".")[0], "listen": "0.0.0.0", "port": 11500,
                "ollama": "http://127.0.0.1:11434", "tofu_open": True, "pairing_until": 0}

    def __init__(self, root: Path | None = None):
        self.root = Path(root or home())
        self.cfg_path, self.trust_path = self.root / "config.json", self.root / "trusted.json"
        self.lock = threading.Lock()
        self._cache: dict = {}

    def identity(self) -> P.Identity:
        return P.Identity.load_or_create(self.root / "node.key")

    def _read(self, path: Path, default):
        try:
            m = path.stat().st_mtime_ns
        except FileNotFoundError:
            return default
        hit = self._cache.get(path)
        if hit and hit[0] == m:
            return hit[1]
        val = json.loads(path.read_text())
        self._cache[path] = (m, val)
        return val

    def _write(self, path: Path, val):
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(val, indent=1))
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        tmp.replace(path)

    def config(self) -> dict:
        return {**self.DEFAULTS, **self._read(self.cfg_path, {})}

    def set_config(self, **kw):
        with self.lock:
            self._write(self.cfg_path, {**self._read(self.cfg_path, {}), **kw})

    def trusted(self) -> list[dict]:
        return self._read(self.trust_path, [])

    def is_trusted(self, key: str) -> dict | None:
        return next((t for t in self.trusted() if t["key"] == key), None)

    def pairing_open(self) -> str | None:
        c = self.config()
        if c.get("pairing_until", 0) > time.time():
            return "window"
        if c.get("tofu_open") and not self.trusted():
            return "first-use"
        return None

    def add_host(self, key: str, name: str, addr: str) -> dict:
        with self.lock:
            hosts = [t for t in self._read(self.trust_path, []) if t["key"] != key]
            entry = {"name": name[:60], "key": key, "fingerprint": P.fingerprint(key),
                     "added": time.strftime("%Y-%m-%d %H:%M:%S"), "from": addr}
            self._write(self.trust_path, hosts + [entry])
            # one pairing per window; after the first host, TOFU is closed for good
            self._write(self.cfg_path, {**self._read(self.cfg_path, {}), "tofu_open": False, "pairing_until": 0})
        return entry

    def remove_host(self, match: str) -> list[dict]:
        with self.lock:
            hosts = self._read(self.trust_path, [])
            gone = [t for t in hosts if match in (t["key"], t["name"]) or t["fingerprint"].startswith(match)
                    or t["fingerprint"].replace("SHA256:", "").startswith(match)]
            self._write(self.trust_path, [t for t in hosts if t not in gone])
        return gone


# ---------------------------------------------------------------------------
def system_info() -> dict:
    info = {"os": f"{platform.system()} {platform.release()}", "machine": platform.machine(),
            "python": platform.python_version(), "cpus": os.cpu_count()}
    try:
        if shutil.which("nvidia-smi"):
            out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total",
                                  "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3).stdout
            info["gpus"] = [{"name": n.strip(), "vram_used_gb": round(float(u) / 1024, 1),
                             "vram_total_gb": round(float(t) / 1024, 1)}
                            for n, u, t in (l.split(",") for l in out.strip().splitlines() if l.count(",") == 2)]
        elif sys.platform == "darwin":
            chip = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=3).stdout.strip()
            mem = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3).stdout.strip() or 0)
            info["gpus"] = [{"name": chip or "Apple Silicon", "unified_memory_gb": round(mem / 2**30)}]
    except Exception:
        pass
    return info


class Ollama:
    def __init__(self, url: str):
        u = urlparse(url)
        self.host, self.port = u.hostname or "127.0.0.1", u.port or 11434
        self.https = u.scheme == "https"

    def conn(self, timeout):
        C = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        return C(self.host, self.port, timeout=timeout)

    def call(self, method, path, body=None, timeout=10) -> tuple[int, bytes]:
        c = self.conn(timeout)
        try:
            c.request(method, path, body=body, headers={"Content-Type": "application/json"} if body else {})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()


# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = f"ai-trader-node/{__version__}"
    protocol_version = "HTTP/1.0"     # streamed bodies end when the connection closes

    def log_message(self, fmt, *a):
        if os.environ.get("AT_NODE_QUIET") != "1":
            sys.stderr.write(f"{time.strftime('%H:%M:%S')} {self.client_address[0]} {fmt % a}\n")

    @property
    def st(self) -> State:
        return self.server.state

    @property
    def ident(self) -> P.Identity:
        return self.server.ident

    # -- helpers ----------------------------------------------------------
    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise P.AuthError("request too large")
        return self.rfile.read(n) if n else b""

    def _send(self, status: int, obj, nonce: str | None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if nonce:
            self.send_header(P.H_SIG, self.ident.sign(P.res_message(nonce, status, body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self, body: bytes, allow_untrusted=False) -> tuple[str, str]:
        key = P.check_request(self.headers, self.command, self.path, body, self.server.nonces)
        if not allow_untrusted and not self.st.is_trusted(key):
            raise PermissionError(f"host {P.fingerprint(key)} is not trusted by this node")
        return key, self.headers[P.H_NONCE]

    def _route(self):
        u = urlparse(self.path)
        nonce = self.headers.get(P.H_NONCE)
        try:
            body = self._body() if self.command == "POST" else b""
            if u.path == "/v1/hello":
                ch = (parse_qs(u.query).get("challenge") or [""])[0][:100]
                return self._send(200, {"node": "ai-trader-node", "protocol": P.VERSION, "version": __version__,
                                        "name": self.st.config()["name"], "pubkey": self.ident.public,
                                        "fingerprint": self.ident.fingerprint,
                                        "pairing": self.st.pairing_open() or "closed"}, ch or None)
            if u.path == "/v1/pair" and self.command == "POST":
                key, nonce = self._auth(body, allow_untrusted=True)
                known = self.st.is_trusted(key)
                if not known:
                    if not self.st.pairing_open():
                        return self._send(403, {"error": "pairing is closed on this node. On that machine run: "
                                                         "python computenode pair"}, nonce)
                    name = (json.loads(body or b"{}").get("name") or "host")
                    known = self.st.add_host(key, str(name), self.client_address[0])
                    sys.stderr.write(f"Paired with host '{known['name']}' {known['fingerprint']} from {known['from']}\n")
                return self._send(200, {"ok": True, "host": known["name"], "node": self.st.config()["name"],
                                        "fingerprint": self.ident.fingerprint}, nonce)
            key, nonce = self._auth(body)
            if u.path == "/v1/unpair" and self.command == "POST":
                self.st.remove_host(key)
                return self._send(200, {"ok": True}, nonce)
            if u.path == "/v1/status":
                return self._send(200, self._status(), nonce)
            if u.path == "/v1/show" and self.command == "POST":
                code, out = self.server.ollama.call("POST", "/api/show", body, timeout=10)
                return self._send(code, json.loads(out or b"{}"), nonce)
            if u.path == "/v1/chat" and self.command == "POST":
                return self._chat(body, nonce)
            return self._send(404, {"error": "unknown endpoint"}, nonce)
        except P.AuthError as e:
            return self._send(401, {"error": str(e)}, None)
        except PermissionError as e:
            return self._send(403, {"error": str(e)}, nonce)
        except (ConnectionError, OSError) as e:
            return self._send(502, {"error": f"Ollama on this machine isn't answering: {e}"}, nonce)

    do_GET = do_POST = _route

    def _status(self) -> dict:
        ol = self.server.ollama
        out = {"name": self.st.config()["name"], "fingerprint": self.ident.fingerprint, "version": __version__,
               "system": self.server.sysinfo, "ollama": {"reachable": False}}
        try:
            _, v = ol.call("GET", "/api/version", timeout=3)
            _, tags = ol.call("GET", "/api/tags", timeout=5)
            _, ps = ol.call("GET", "/api/ps", timeout=5)
            out["ollama"] = {"reachable": True, "version": json.loads(v).get("version"),
                             "models": json.loads(tags).get("models", []), "loaded": json.loads(ps).get("models", [])}
        except Exception as e:
            out["ollama"]["error"] = f"{type(e).__name__}: {e}"
        return out

    def _chat(self, body: bytes, nonce: str):
        """Proxy one /api/chat call to Ollama, streaming, every line signed."""
        req = json.loads(body)
        req["stream"] = True
        read_timeout = float(self.headers.get("X-AT-Read-Timeout") or 600)
        c = self.server.ollama.conn(read_timeout)
        try:
            c.request("POST", "/api/chat", body=json.dumps(req), headers={"Content-Type": "application/json"})
            r = c.getresponse()
            if r.status != 200:
                err = r.read().decode(errors="replace")[:500]
                return self._send(r.status, {"error": err or f"Ollama returned {r.status}"}, nonce)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            seq = 0
            while True:
                line = r.readline()
                if not line:
                    break
                line = line.decode().strip()
                if not line:
                    continue
                self.wfile.write(P.stream_line(self.ident, nonce, seq, line))
                self.wfile.flush()
                seq += 1
            self.wfile.write(P.stream_end(self.ident, nonce, seq))
            self.wfile.flush()
        finally:
            c.close()


class NodeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, state: State):
        self.state = state
        self.ident = state.identity()
        cfg = state.config()
        self.ollama = Ollama(cfg["ollama"])
        self.nonces = P.NonceCache()
        self.sysinfo = system_info()
        super().__init__((cfg["listen"], int(cfg["port"])), Handler)
