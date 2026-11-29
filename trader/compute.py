"""Compute servers: the machines that run the AI models.

The trading host (bots, dashboard, scheduler, database) never runs a model itself. It sends every
model call over the network to a *compute server*. Two kinds:

  node    (recommended) a machine running `computenode` (in this repo) next to its Ollama.
          Every request is signed with this host's Ed25519 key and every response with the node's.
          Trust is TOFU: the node's key is pinned the first time you add it; if it ever changes,
          calls are refused until you approve the new key (like SSH known_hosts).
  ollama  a bare Ollama URL. No authentication at all - kept for compatibility and same-box use.

Servers are added/removed from the dashboard (Tools -> Compute servers) or `python -m trader compute`
and live in runs/settings.json; config.yaml `compute.servers` can pre-list some too.
The *active* server is the one live checks use; switching needs no restart.

Fallback: if the chosen server can't be reached, the call goes to the next reachable server that has
the same model. If none can, the call fails and the bots fail safe: the AI bot opens nothing new,
rule-based exits still run.
"""
from __future__ import annotations

import concurrent.futures as cf
import fcntl
import json
import logging
import os
import re
import secrets
import socket
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass

import requests

from computenode import protocol as P

from .config import RUNS_DIR

log = logging.getLogger(__name__)

SETTINGS = RUNS_DIR / "settings.json"
HOST_KEY = RUNS_DIR / "keys" / "host.key"
_CFG: dict | None = None          # set once per process by configure()


def configure(cfg: dict):
    global _CFG
    _CFG = cfg


def host_identity() -> P.Identity:
    """This trading host's key pair (created on first use, runs/keys/host.key, mode 600)."""
    return P.Identity.load_or_create(HOST_KEY)


# ---------------------------------------------------------------------------
# runs/settings.json - small runtime settings shared by the dashboard, jobs and the scheduler
@contextmanager
def _locked():
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    with open(SETTINGS.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text())
    except Exception:
        return {}


def _write_settings(s: dict):
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(SETTINGS)


def update_settings(**changes) -> dict:
    """Atomically merge `changes` into settings.json (a value of None deletes the key)."""
    with _locked():
        s = load_settings()
        for k, v in changes.items():
            if v is None:
                s.pop(k, None)
            else:
                s[k] = v
        _write_settings(s)
        return s


def _edit_settings(fn):
    """Read-modify-write settings.json under the lock."""
    with _locked():
        s = load_settings()
        fn(s)
        _write_settings(s)
        return s


# ---------------------------------------------------------------------------
@dataclass
class Server:
    name: str
    url: str                      # node: http://192.168.1.217:11500   ollama: http://127.0.0.1:11434
    kind: str = "node"            # node | ollama
    note: str = ""
    api_key_env: str = ""         # ollama kind only: env var with a bearer token (Ollama behind a proxy)
    source: str = "config"        # config | dashboard
    pubkey: str = ""              # node kind: the pinned node key ("" = not paired yet)

    @property
    def base(self) -> str:
        return self.url.rstrip("/")

    @property
    def fingerprint(self) -> str:
        return P.fingerprint(self.pubkey) if self.pubkey else ""

    def headers(self) -> dict:
        key = os.environ.get(self.api_key_env, "") if self.api_key_env else ""
        return {"Authorization": f"Bearer {key}"} if key else {}

    def to_dict(self) -> dict:
        return {**asdict(self), "fingerprint": self.fingerprint}


NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(:\d{1,5})?/?$")


def _cfg(cfg=None) -> dict:
    if cfg is not None:
        return cfg
    if _CFG is None:
        from .config import load_config
        configure(load_config())
    return _CFG


def servers(cfg=None) -> list[Server]:
    cfg = _cfg(cfg)
    st = load_settings()
    pins = st.get("pins", {})
    out, seen = [], set()
    for s in (cfg.get("compute") or {}).get("servers") or []:
        name = str(s["name"])
        if name in seen:
            continue
        out.append(Server(name=name, url=str(s["url"]), kind=s.get("kind", "node"), note=s.get("note", ""),
                          api_key_env=s.get("api_key_env", ""), source="config",
                          pubkey=(pins.get(name) or {}).get("pubkey", "")))
        seen.add(name)
    for s in st.get("servers", []):
        if s.get("name") in seen:
            continue
        out.append(Server(name=s["name"], url=s["url"], kind=s.get("kind", "node"), note=s.get("note", ""),
                          source="dashboard", pubkey=(pins.get(s["name"]) or {}).get("pubkey", "")))
        seen.add(s["name"])
    return out


def fallback_enabled(cfg=None) -> bool:
    s = load_settings()
    if "fallback" in s:
        return bool(s["fallback"])
    return bool((_cfg(cfg).get("compute") or {}).get("fallback", True))


def active_name(cfg=None) -> str | None:
    names = [s.name for s in servers(cfg)]
    if not names:
        return None
    pick = load_settings().get("active") or (_cfg(cfg).get("compute") or {}).get("active")
    return pick if pick in names else names[0]


def get(name: str | None = None, cfg=None) -> Server:
    """A server by name; None = the active one. KeyError if there's no such server (or none at all)."""
    name = name or active_name(cfg)
    if not name:
        raise KeyError("no compute servers yet: add one in Tools -> Compute servers, "
                       "or `python -m trader compute add NAME URL`")
    for s in servers(cfg):
        if s.name == name:
            return s
    raise KeyError(f"no compute server named '{name}'. Known: {', '.join(s.name for s in servers(cfg)) or 'none'}")


# ---------------------------------------------------------------------------
# talking to a node
class NodeError(RuntimeError):
    pass


class NotANode(NodeError):
    pass


def node_hello(url: str, timeout: float = 3) -> dict:
    """Ask a node who it is; it signs our random challenge, which proves it holds the key it presents."""
    ch = secrets.token_urlsafe(16)
    r = requests.get(url.rstrip("/") + f"/v1/hello?challenge={ch}", timeout=timeout)
    r.raise_for_status()
    info = r.json()
    if not isinstance(info, dict) or info.get("node") != "ai-trader-node":
        raise NotANode("not an ai-trader compute node")
    if not P.verify(info["pubkey"], P.res_message(ch, r.status_code, r.content), r.headers.get(P.H_SIG, "")):
        raise NodeError("node failed to prove it owns its key")
    return info


def node_call(server: Server, method: str, path: str, obj=None, timeout: float = 10) -> tuple[int, dict]:
    """One signed request to a paired node; the response's signature is checked against the pinned key."""
    if not server.pubkey:
        raise NodeError(f"{server.name} isn't paired yet")
    body = json.dumps(obj).encode() if obj is not None else b""
    hdr = P.sign_request(host_identity(), method, path, body)
    if body:
        hdr["Content-Type"] = "application/json"
    r = requests.request(method, server.base + path, data=body or None, headers=hdr, timeout=timeout)
    if r.status_code == 401:
        raise NodeError(f"{server.name} rejected our signature: {r.json().get('error', r.text)[:200]}")
    if not P.verify(server.pubkey, P.res_message(hdr[P.H_NONCE], r.status_code, r.content), r.headers.get(P.H_SIG, "")):
        raise NodeError(f"{server.name}: response signature doesn't match the pinned key "
                        "(node reinstalled, or something in between). Check Tools -> Compute servers.")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code == 403:
        raise NodeError(f"{server.name}: {data.get('error', 'forbidden')}")
    return r.status_code, data


def node_chat(server: Server, body: dict, read_timeout: float, deadline_s: float) -> dict:
    """Streaming chat through a node. Every line is signature-checked; a stream that ends without the
    node's signed END marker is treated as cut off. Same return shape as llm.ollama_chat."""
    if not server.pubkey:
        raise NodeError(f"{server.name} isn't paired yet")
    raw = json.dumps({**body, "stream": True, "keep_alive": body.get("keep_alive", "30m")}).encode()
    hdr = {**P.sign_request(host_identity(), "POST", "/v1/chat", raw), "Content-Type": "application/json",
           "X-AT-Read-Timeout": str(int(read_timeout))}
    t0 = time.time()
    content, thinking, tool_calls = [], [], []
    with requests.post(server.base + "/v1/chat", data=raw, headers=hdr, stream=True, timeout=(10, read_timeout)) as r:
        if r.status_code != 200:
            ok = P.verify(server.pubkey, P.res_message(hdr[P.H_NONCE], r.status_code, r.content), r.headers.get(P.H_SIG, ""))
            msg = (r.json().get("error") if ok and r.content else None) or r.text[:200]
            if r.status_code == 404:          # model not on that node -> caller tries the next server
                e = requests.HTTPError(msg)
                e.response = r
                raise e
            raise NodeError(f"{server.name}: {msg}" + ("" if ok else " (unsigned reply)"))
        sv = P.StreamVerifier(server.pubkey, hdr[P.H_NONCE])
        for raw_line in r.iter_lines():
            if not raw_line:
                continue
            line = sv.feed(raw_line)
            if line is None:
                break
            ch = json.loads(line)
            if ch.get("error"):
                raise RuntimeError(f"ollama on {server.name}: {ch['error']}")
            m = ch.get("message") or {}
            if m.get("content"):
                content.append(m["content"])
            if m.get("thinking"):
                thinking.append(m["thinking"])
            if m.get("tool_calls"):
                tool_calls.extend(m["tool_calls"])
            if time.time() - t0 > deadline_s:
                raise TimeoutError(f"model still writing after {deadline_s:.0f}s (deadline)")
        if not sv.ended:
            raise NodeError(f"{server.name}: stream ended without the node's signed end marker (cut off?)")
    return {"role": "assistant", "content": "".join(content), "tool_calls": tool_calls or None,
            "thinking": "".join(thinking) or None}


def _pin(name: str, pubkey: str):
    _edit_settings(lambda s: s.setdefault("pins", {}).__setitem__(
        name, {"pubkey": pubkey, "fingerprint": P.fingerprint(pubkey), "pinned": time.strftime("%Y-%m-%d %H:%M:%S")}))


def _pair(server: Server) -> dict:
    code, data = node_call(server, "POST", "/v1/pair", {"name": socket.gethostname().split(".")[0]}, timeout=8)
    if code != 200:
        raise NodeError(f"{server.name}: pairing failed ({data.get('error', code)})")
    return data


def ensure_paired(server: Server) -> Server:
    """TOFU for servers listed in config.yaml: pin + pair on first contact."""
    if server.kind != "node" or server.pubkey:
        return server
    info = node_hello(server.base)
    server.pubkey = info["pubkey"]
    _pair(server)
    _pin(server.name, server.pubkey)
    log.warning("compute: paired with %s, pinned key %s (trust on first use)", server.name, server.fingerprint)
    return server


# ---------------------------------------------------------------------------
# add / remove / trust
def add_server(name: str, url: str, note: str = "", cfg=None) -> dict:
    """Add a compute server. A node is paired right away and its key pinned (TOFU).
    A bare Ollama URL is accepted too, flagged as unauthenticated."""
    if not NAME_RE.match(name):
        raise ValueError("name: letters, numbers, . _ - only (max 40)")
    url = url.strip().rstrip("/")
    if not URL_RE.match(url):
        raise ValueError("URL must look like http://192.168.1.50:11500")
    if any(s.name == name for s in servers(cfg)):
        raise ValueError(f"a server named '{name}' already exists")
    try:
        info = node_hello(url)
    except NotANode:
        info = None
    except NodeError as e:           # it IS a node, but couldn't prove its key: refuse
        raise ValueError(f"{url}: {e}")
    except Exception:
        info = None
    if info:
        dup = next((x for x in servers(cfg) if x.pubkey and x.pubkey == info["pubkey"]), None)
        if dup:
            raise ValueError(f"that node is already added as '{dup.name}' ({P.fingerprint(info['pubkey'])})")
        srv = Server(name=name, url=url, kind="node", note=note, source="dashboard", pubkey=info["pubkey"])
        try:
            _pair(srv)
        except NodeError as e:
            raise ValueError(str(e))
        _pin(name, srv.pubkey)
        _edit_settings(lambda s: s.setdefault("servers", []).append({"name": name, "url": url, "kind": "node", "note": note}))
        return {"name": name, "kind": "node", "fingerprint": srv.fingerprint, "node_name": info.get("name")}
    try:   # not a node: a bare Ollama?
        v = requests.get(url + "/api/version", timeout=3).json().get("version")
    except Exception:
        raise ValueError(f"can't reach {url}. Is the compute node running there (`python computenode serve`)? "
                         "Nodes listen on port 11500 by default.")
    _edit_settings(lambda s: s.setdefault("servers", []).append({"name": name, "url": url, "kind": "ollama", "note": note}))
    return {"name": name, "kind": "ollama", "fingerprint": "", "ollama_version": v,
            "warning": "plain Ollama: no authentication. Prefer running the compute node on that machine."}


def remove_server(name: str, cfg=None) -> dict:
    s = get(name, cfg)
    if s.source == "config":
        raise ValueError(f"'{name}' is defined in config.yaml; remove it there")
    unpaired = False
    if s.kind == "node" and s.pubkey:
        try:   # tell the node to forget us too (best effort: it may be offline)
            unpaired = node_call(s, "POST", "/v1/unpair", timeout=4)[0] == 200
        except Exception:
            pass

    def drop(st):
        st["servers"] = [x for x in st.get("servers", []) if x["name"] != name]
        st.get("pins", {}).pop(name, None)
        if st.get("active") == name:
            st.pop("active")
    _edit_settings(drop)
    return {"removed": name, "node_forgot_us": unpaired}


def trust_new_key(name: str, expect_fingerprint: str | None = None, cfg=None) -> dict:
    """Re-pin a node whose key changed (reinstalled). If `expect_fingerprint` is given, the node's
    current key must match it, so you approve exactly the key you looked at."""
    s = get(name, cfg)
    if s.kind != "node":
        raise ValueError(f"{name} isn't a compute node")
    info = node_hello(s.base)
    new_fp = P.fingerprint(info["pubkey"])
    if expect_fingerprint and expect_fingerprint != new_fp:
        raise ValueError(f"{name}'s key is {new_fp}, not the {expect_fingerprint} you approved; nothing changed")
    old = s.fingerprint
    s.pubkey = info["pubkey"]
    try:
        _pair(s)
    except NodeError as e:
        raise ValueError(f"{e}. On that machine run: python computenode pair")
    _pin(name, s.pubkey)
    _NODE_STATUS.pop(s.base, None)
    return {"name": name, "old": old, "new": new_fp}


TASKS = {"research": "Research", "review": "Trade reviews", "plans": "Plan write-ups"}


def preferred(task: str, cfg=None) -> str | None:
    """Server to send a kind of work to first (dashboard setting, else config compute.prefer); None = active.
    Fallback still applies if it's down or lacks the model."""
    name = (load_settings().get("prefer") or {}).get(task) or ((_cfg(cfg).get("compute") or {}).get("prefer") or {}).get(task)
    return name if name and any(x.name == name for x in servers(cfg)) else None


def set_preferred(task: str, name: str | None, cfg=None):
    if task not in TASKS:
        raise ValueError(f"unknown task {task}; one of {', '.join(TASKS)}")
    if name:
        get(name, cfg)

    def upd(st):
        pr = st.get("prefer") or {}
        if name:
            pr[task] = name
        else:
            pr.pop(task, None)
        st["prefer"] = pr
    _edit_settings(upd)


def set_active(name: str, cfg=None):
    get(name, cfg)
    update_settings(active=name)


# ---------------------------------------------------------------------------
# what a server has
_TAGS: dict[str, tuple[float, list]] = {}
_NODE_STATUS: dict[str, tuple[float, dict]] = {}
_CAPS: dict = {}


def _node_status(server: Server, timeout: float, max_age: float) -> dict:
    hit = _NODE_STATUS.get(server.base)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    ensure_paired(server)
    _, data = node_call(server, "GET", "/v1/status", timeout=max(timeout, 3))
    _NODE_STATUS[server.base] = (time.time(), data)
    return data


def tags(server: Server, timeout: float = 3, max_age: float = 30) -> list[dict] | None:
    """Model list (Ollama /api/tags format); None if unreachable. Cached briefly."""
    if server.kind == "node":
        try:
            st = _node_status(server, timeout, max_age)
        except Exception:
            _NODE_STATUS.pop(server.base, None)
            return None
        return st["ollama"].get("models", []) if st.get("ollama", {}).get("reachable") else None
    hit = _TAGS.get(server.base)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    try:
        r = requests.get(server.base + "/api/tags", timeout=timeout, headers=server.headers())
        r.raise_for_status()
        ms = r.json().get("models", [])
    except Exception:
        _TAGS.pop(server.base, None)
        return None
    _TAGS[server.base] = (time.time(), ms)
    return ms


def _caps(server: Server, name: str, digest: str) -> list[str]:
    key = (server.base, name, digest)
    if key not in _CAPS:
        try:
            if server.kind == "node":
                _CAPS[key] = node_call(server, "POST", "/v1/show", {"model": name}, timeout=8)[1].get("capabilities") or []
            else:
                _CAPS[key] = requests.post(server.base + "/api/show", json={"model": name}, timeout=5,
                                           headers=server.headers()).json().get("capabilities") or []
        except Exception:
            return []
    return _CAPS[key]


def models(server: Server | None = None, cfg=None) -> list[dict]:
    """Installed models on a server (default: active), with size and capabilities. [] if unreachable."""
    try:
        server = server or get(cfg=cfg)
    except KeyError:
        return []
    out = []
    for m in tags(server, max_age=5) or []:
        d = m.get("details") or {}
        caps = _caps(server, m["name"], m.get("digest", ""))
        out.append({"name": m["name"], "size_gb": round((m.get("size") or 0) / 1e9, 1),
                    "params": d.get("parameter_size"), "quant": d.get("quantization_level"),
                    "family": d.get("family"), "modified": (m.get("modified_at") or "")[:10],
                    "capabilities": caps,
                    "chat": not caps or "completion" in caps})   # embedding-only models can't review trades
    return sorted(out, key=lambda m: m["name"])


def has_model(server: Server, model: str, max_age: float = 30) -> bool:
    ms = tags(server, timeout=2, max_age=max_age)
    if ms is None:
        return False
    names = {m["name"] for m in ms}
    return model in names or f"{model}:latest" in names


def status(server: Server, timeout: float = 1.5) -> dict:
    """Reachable? version, latency, models, which are loaded right now; for nodes also the key state."""
    out = {**server.to_dict(), "reachable": False, "latency_ms": None, "version": None,
           "models": 0, "loaded": [], "error": None, "key_changed": False, "new_fingerprint": None,
           "system": None, "node_name": None}
    t0 = time.time()
    try:
        if server.kind == "node":
            info = node_hello(server.base, timeout=timeout)
            out["latency_ms"] = round((time.time() - t0) * 1000)
            out["node_name"] = info.get("name")
            if server.pubkey and info["pubkey"] != server.pubkey:
                out.update(key_changed=True, new_fingerprint=info["fingerprint"],
                           error="node key changed since it was added: approve it only if you reinstalled that node")
                return out
            st = _node_status(server, timeout, max_age=5)
            out["fingerprint"] = server.fingerprint or info["fingerprint"]
            out["system"] = st.get("system")
            ol = st.get("ollama", {})
            if not ol.get("reachable"):
                out["error"] = "node is up, but Ollama on that machine isn't answering"
                return out
            out.update(reachable=True, version=ol.get("version"), models=len(ol.get("models", [])),
                       loaded=[{"name": m["name"], "vram_gb": round((m.get("size_vram") or 0) / 1e9, 1)}
                               for m in ol.get("loaded", [])])
            return out
        r = requests.get(server.base + "/api/version", timeout=timeout, headers=server.headers())
        r.raise_for_status()
        out["latency_ms"] = round((time.time() - t0) * 1000)
        out["version"] = r.json().get("version")
        out["reachable"] = True
        ms = tags(server, timeout=timeout, max_age=10)
        out["models"] = len(ms or [])
        ps = requests.get(server.base + "/api/ps", timeout=timeout, headers=server.headers()).json()
        out["loaded"] = [{"name": m["name"], "vram_gb": round((m.get("size_vram") or 0) / 1e9, 1)}
                         for m in ps.get("models", [])]
    except requests.ConnectionError:
        out["error"] = "can't connect (off, asleep, or the service isn't running)"
    except requests.Timeout:
        out["error"] = "no answer in time (busy or asleep)"
    except (NodeError, P.AuthError) as e:
        out["error"] = str(e)[:300]
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    return out


def all_status(cfg=None) -> list[dict]:
    ss = servers(cfg)
    if not ss:
        return []
    with cf.ThreadPoolExecutor(max_workers=len(ss)) as ex:
        return list(ex.map(status, ss))


# ---------------------------------------------------------------------------
# chat with fallback
class ComputeUnavailable(RuntimeError):
    pass


_DOWN: dict[str, float] = {}     # server name -> when it last failed to connect
DOWN_FOR = 60                     # skip a dead server for this long before trying it first again


def order(model: str, pinned: str | None = None, cfg=None) -> list[Server]:
    """Servers to try for `model`: the pinned/active one first, then (if fallback is on)
    every other server that is reachable and has the model."""
    try:
        first = get(pinned, cfg)
    except KeyError:
        if pinned or not servers(cfg):
            return []
        raise
    out = [first]
    if fallback_enabled(cfg):
        out += [s for s in servers(cfg) if s.name != first.name and has_model(s, model)]
        # a server that just failed to connect goes to the back of the line for a minute,
        # so a sleeping machine doesn't add a connect timeout to every call
        recent = lambda s: time.time() - _DOWN.get(s.name, 0) < DOWN_FOR
        out = [s for s in out if not recent(s)] + [s for s in out if recent(s)]
    return out


# ---------------------------------------------------------------------------
# models that can't do structured output
# Some model/engine combinations refuse Ollama's `format` (JSON schema or "json"), e.g. qwen3.5 on the
# MLX engine: {"error":"structured output is unavailable"}. Those get the schema written into the
# prompt instead, and the JSON is pulled out of the reply. Every caller still validates the result
# (bad JSON -> the reviewer fails safe and rejects), so this never loosens anything.
def _no_structured() -> set:
    return set(load_settings().get("no_structured_output", []))


def _mark_no_structured(server: str, model: str):
    key = f"{server}|{model}"

    def add(st):
        cur = st.get("no_structured_output", [])
        if key not in cur:
            st["no_structured_output"] = cur + [key]
    _edit_settings(add)
    log.warning("compute: %s on %s can't do structured output; asking for JSON in the prompt instead", model, server)


def _is_structured_error(e: Exception) -> bool:
    return "structured output" in str(e).lower()


RULE_MARK = "OUTPUT FORMAT:"


def _with_rule(body: dict) -> dict:
    """Put the JSON schema in the system prompt too. Used with Ollama's `format` (constrained decoding
    plus explicit grounding) and alone for models that can't do constrained output."""
    fmt = body.get("format")
    msgs = [dict(m) for m in body.get("messages", [])]
    if any(RULE_MARK in (m.get("content") or "") for m in msgs if m.get("role") == "system"):
        return {**body, "messages": msgs}
    rule = (f"\n\n{RULE_MARK} reply with ONE JSON object and nothing else - no prose before or after, "
            "no markdown code fences.")
    if isinstance(fmt, dict):
        rule += " It must match this JSON Schema exactly (all required fields, allowed values only):\n" + json.dumps(fmt)
    sys_i = next((i for i, m in enumerate(msgs) if m.get("role") == "system"), None)
    if sys_i is None:
        msgs.insert(0, {"role": "system", "content": rule.strip()})
    else:
        msgs[sys_i]["content"] = (msgs[sys_i].get("content") or "") + rule
    return {**body, "messages": msgs}


def _prompted_json(body: dict) -> dict:
    """Same request without `format`: the schema lives only in the system prompt."""
    return {k: v for k, v in _with_rule(body).items() if k != "format"}


def extract_json(text: str) -> str | None:
    """The first complete JSON object in a reply (skips prose and ``` fences). None if there isn't one."""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text, i)
            if isinstance(obj, dict):
                return json.dumps(obj)
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return None


def _send(s: Server, body: dict, read_timeout: float, deadline_s: float) -> dict:
    from .llm import ollama_chat
    if s.kind == "node":
        ensure_paired(s)
        return node_chat(s, body, read_timeout, deadline_s)
    return ollama_chat(s.base + "/api/chat", body, read_timeout, deadline_s, headers=s.headers())


def _attempt(s: Server, body: dict, read_timeout: float, deadline_s: float) -> dict:
    """One call, falling back to prompt-described JSON if this model/server refuses structured output."""
    if body.get("format") and f"{s.name}|{body['model']}" in _no_structured():
        msg = _send(s, _prompted_json(body), read_timeout, deadline_s)
    else:
        try:
            return _send(s, body, read_timeout, deadline_s)
        except Exception as e:
            if not (body.get("format") and _is_structured_error(e)):
                raise
            _mark_no_structured(s.name, body["model"])
            msg = _send(s, _prompted_json(body), read_timeout, deadline_s)
    if not msg.get("tool_calls"):
        js = extract_json(msg.get("content") or "")
        if js is not None:
            msg["content"] = js
    msg["_prompted_json"] = True
    return msg


def _schema_errors(content: str, schema: dict) -> list[str]:
    from .schema import validate
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        js = extract_json(content or "")
        if js is None:
            return ["the reply is not a JSON object"]
        obj = json.loads(js)
    return validate(obj, schema)


def _send_any_format(s: Server, body: dict, read_timeout: float, deadline_s: float) -> dict:
    """Send one call. Replies that were asked for a JSON schema are validated against it, whichever way
    the JSON was produced; an invalid reply gets ONE corrective retry that shows the model its mistakes.
    Still invalid -> msg["_schema_errors"] is set, and callers that trade on it fail safe."""
    fmt = body.get("format")
    if not isinstance(fmt, dict):
        return _attempt(s, body, read_timeout, deadline_s)
    body = _with_rule(body)
    msg = _attempt(s, body, read_timeout, deadline_s)
    if msg.get("tool_calls"):
        return msg
    errs = _schema_errors(msg.get("content") or "", fmt)
    if not errs:
        return msg
    log.warning("compute: %s reply didn't match its schema (%s); asking it to correct", body["model"], "; ".join(errs[:3]))
    fix = {**body, "messages": body["messages"] + [
        {"role": "assistant", "content": (msg.get("content") or "")[:6000]},
        {"role": "user", "content": "Your reply did not match the required JSON schema:\n- " + "\n- ".join(errs[:10])
                                    + "\nReply again with ONLY the corrected JSON object."}]}
    msg2 = _attempt(s, fix, read_timeout, deadline_s)
    errs2 = _schema_errors(msg2.get("content") or "", fmt)
    if errs2:
        log.warning("compute: %s reply still invalid after one correction: %s", body["model"], "; ".join(errs2[:3]))
        msg2["_schema_errors"] = errs2
    else:
        msg2["_repaired"] = True
    return msg2


def chat(body: dict, read_timeout: float = 180, deadline_s: float = 900, server: str | None = None,
         cfg=None) -> dict:
    """Send one chat call to the right compute server. Returns the assembled message plus
    "_server": the name of the server that answered."""
    tried = []
    for s in order(body["model"], server, cfg):
        try:
            msg = _send_any_format(s, body, read_timeout, deadline_s)
            msg["_server"] = s.name
            _DOWN.pop(s.name, None)
            if tried:
                log.warning("compute: %s unavailable, used %s instead", ", ".join(tried), s.name)
            return msg
        except (requests.ConnectionError, requests.ConnectTimeout) as e:
            tried.append(s.name)
            _TAGS.pop(s.base, None)
            _NODE_STATUS.pop(s.base, None)
            _DOWN[s.name] = time.time()
            log.warning("compute server %s (%s) unreachable: %s", s.name, s.base, type(e).__name__)
        except (NodeError, P.AuthError) as e:
            # auth problems (key changed, not trusted) are never silently retried on the same server,
            # but another trusted server may still answer
            tried.append(f"{s.name} ({e})")
            log.error("compute: %s", e)
        except requests.HTTPError as e:
            # 404 = model not on this server: try the next one
            if e.response is not None and e.response.status_code == 404:
                tried.append(f"{s.name} (no {body['model']})")
                continue
            raise
    raise ComputeUnavailable(f"no compute server could run {body['model']} (tried: {', '.join(tried) or 'none configured'})")


def available(model: str, server: str | None = None, cfg=None) -> Server | None:
    """The server that would answer a call for `model` right now, or None."""
    try:
        cands = order(model, server, cfg)
    except KeyError:
        return None
    for s in cands:
        if has_model(s, model, max_age=5):
            return s
    return None
