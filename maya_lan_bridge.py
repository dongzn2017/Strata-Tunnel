"""Lightweight LAN compatibility & monitoring bridge on :8081 -> 127.0.0.1:8080 for 255 / monitor5070.mjs."""
from __future__ import annotations

import argparse
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import sys
import time
import urllib.request

ALLOWED_NETS = (
    IPv4Network("192.168.0.0/24"),
    IPv4Network("127.0.0.0/8"),
)
ALLOWED_LOCAL_IPS = {"127.0.0.1", "192.168.0.157"}


def _clean_ip(addr: str) -> str:
    if addr.startswith("::ffff:"):
        return addr[7:]
    return addr


def _ip_allowed(addr: str) -> bool:
    try:
        ip = IPv4Address(_clean_ip(addr))
        return any(ip in net for net in ALLOWED_NETS)
    except ValueError:
        return False


def _fetch_upstream_json(upstream_port: int, path: str, timeout: float = 3.0) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{upstream_port}{path}", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch_upstream_json_opt(upstream_port: int, path: str, timeout: float = 2.0) -> dict:
    try:
        return _fetch_upstream_json(upstream_port, path, timeout=timeout)
    except Exception:
        return {}


def make_handler(
    upstream_port: int,
    lan_ip: str,
    listen_port: int,
    default_budget: int,
    default_effort: str,
    front_layers: int,
    max_tokens: int = 16384,
    engine_name: str = "maya-ds4-dual",
    topology: str = "",
    allowed_cidr: str = "",
):
    allowed_nets = [IPv4Network("127.0.0.0/8")]
    if allowed_cidr:
        for item in allowed_cidr.split(","):
            item = item.strip()
            if item:
                allowed_nets.append(IPv4Network(item, strict=False))
    else:
        try:
            allowed_nets.append(IPv4Network(f"{lan_ip}/24", strict=False))
        except ValueError:
            allowed_nets.append(IPv4Network("192.168.0.0/24"))
    allowed_local_ips = {"127.0.0.1", lan_ip}
    topo_label = topology or (
        f"3060[0..{front_layers-1}] + 5070[{front_layers}..39+head+dspark]"
        if front_layers > 0
        else "single-gpu"
    )

    def _ip_ok(addr: str) -> bool:
        try:
            ip = IPv4Address(_clean_ip(addr))
            return any(ip in net for net in allowed_nets)
        except ValueError:
            return False

    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _guard(self) -> bool:
            peer = _clean_ip(self.client_address[0])
            local_ip = _clean_ip(self.request.getsockname()[0])
            if not _ip_ok(peer) or local_ip not in allowed_local_ips:
                body = b"Forbidden"
                self.send_response(403)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return False
            return True

        def _send_json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _capabilities(self) -> None:
            try:
                health = _fetch_upstream_json_opt(upstream_port, "/health")
                props = _fetch_upstream_json_opt(upstream_port, "/props")
                models = _fetch_upstream_json(upstream_port, "/v1/models")
                model_id = (models.get("data") or [{}])[0].get("id") or health.get("model") or "local-model"
                n_ctx = int(
                    health.get("max_context")
                    or props.get("default_generation_settings", {}).get("n_ctx")
                    or (models.get("data") or [{}])[0].get("max_context")
                    or 131072
                )
                gen = {
                    "max_tokens": max_tokens,
                    "reasoning_budget_tokens": default_budget,
                    "reasoning_effort": default_effort,
                }
                identity = {"model": model_id, "context_tokens": n_ctx, "generation": gen}
                fp = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
                host_hdr = _clean_ip(self.request.getsockname()[0])
                host = lan_ip if host_hdr == "127.0.0.1" else host_hdr
                origin = f"http://{host}:{listen_port}"
                ready = True
                if health:
                    ready = health.get("status") in (None, "ok") and not health.get("unloaded")
                self._send_json(200, {
                    "schema_version": 1,
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "service": "strata",
                    "engine": engine_name,
                    "topology": topo_label,
                    "ready": ready,
                    "fingerprint": fp,
                    "api_base_url": f"{origin}/v1",
                    "metrics_url": f"{origin}/metrics",
                    "cluster_monitor_url": f"http://{host}:{upstream_port}/#monitor",
                    "model": model_id,
                    "server_model": model_id,
                    "context_tokens": n_ctx,
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "tool_calling": True,
                    "parallel_tool_calls": True,
                    "generation_defaults": gen,
                    "total_slots": int(props.get("total_slots") or 1),
                })
            except Exception as exc:
                self._send_json(503, {"ready": False, "error": f"Upstream unavailable: {exc}"})

        def _proxy(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else None
            headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "content-length")}
            headers["Host"] = f"127.0.0.1:{upstream_port}"
            if body is not None:
                headers["Content-Length"] = str(len(body))
            conn = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=600)
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                resp = conn.getresponse()
                self.send_response(resp.status, resp.reason)
                hop = {"connection", "keep-alive", "transfer-encoding", "proxy-authenticate", "proxy-authorization", "te", "trailers", "upgrade"}
                for k, v in resp.getheaders():
                    if k.lower() not in hop:
                        self.send_header(k, v)
                is_stream = "text/event-stream" in (resp.getheader("Content-Type") or "")
                if is_stream or self.command == "GET":
                    self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except Exception as exc:
                try:
                    self._send_json(502, {"error": f"Upstream proxy error: {exc}"})
                except Exception:
                    pass
            finally:
                conn.close()

        def do_GET(self):
            if not self._guard():
                return
            path = self.path.split("?", 1)[0]
            if path == "/capabilities":
                self._capabilities()
                return
            if path == "/api/status":
                try:
                    m = _fetch_upstream_json(upstream_port, "/metrics")
                    self._send_json(200, {
                        "alive": (m.get("live") or {}).get("state") != "unloaded",
                        "phase": (m.get("live") or {}).get("state"),
                        "model": (m.get("engine") or {}).get("model"),
                        "topology": topo_label,
                        "context": (m.get("engine") or {}).get("max_context"),
                        "live": m.get("live"),
                        "tiers": m.get("tiers"),
                        "hardware": m.get("hardware"),
                        "requests": m.get("requests"),
                        "time": m.get("time"),
                    })
                except Exception as exc:
                    self._send_json(503, {"alive": False, "error": str(exc)})
                return
            self._proxy()

        def do_POST(self):
            if not self._guard():
                return
            self._proxy()

        def do_DELETE(self):
            if not self._guard():
                return
            self._proxy()

    return BridgeHandler


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--upstream-port", type=int, default=8080)
    ap.add_argument("--lan-ip", default="192.168.0.157")
    ap.add_argument("--thinking-budget", type=int, default=3072)
    ap.add_argument("--reasoning-effort", default="medium")
    ap.add_argument("--front-layers", type=int, default=11)
    ap.add_argument("--max-tokens", type=int, default=16384)
    ap.add_argument("--engine-name", default="maya-ds4-dual")
    ap.add_argument("--topology", default="")
    ap.add_argument("--allowed-cidr", default="")
    a = ap.parse_args()
    handler = make_handler(
        a.upstream_port,
        a.lan_ip,
        a.port,
        a.thinking_budget,
        a.reasoning_effort,
        a.front_layers,
        max_tokens=a.max_tokens,
        engine_name=a.engine_name,
        topology=a.topology,
        allowed_cidr=a.allowed_cidr,
    )
    httpd = ThreadingHTTPServer(("0.0.0.0", a.port), handler)
    print(f"[LAN Bridge] Listening on 0.0.0.0:{a.port} (engine={a.engine_name}, lan={a.lan_ip}) -> 127.0.0.1:{a.upstream_port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
