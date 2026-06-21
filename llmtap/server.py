"""The proxy: forward to the upstream API, stream passthrough, record the call."""

from __future__ import annotations

import http.client
import http.server
import json
import socketserver
import time
from typing import Any
from urllib.parse import urlsplit

from .dashboard import Dashboard
from .recorder import Recorder

# Hop-by-hop headers (RFC 7230) plus ones we must not relay or that we recompute.
_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
    "host", "accept-encoding", "content-length",
}


def parse_sse(raw: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    """Reconstruct a Message + usage from a recorded SSE byte stream."""
    model = stop = None
    usage: dict[str, Any] = {}
    blocks: dict[int, dict[str, Any]] = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype == "message_start":
            msg = ev.get("message", {}) or {}
            model = msg.get("model", model)
            usage.update(msg.get("usage", {}) or {})
        elif etype == "content_block_start":
            idx = ev.get("index", 0)
            cb = dict(ev.get("content_block", {}) or {})
            cb.setdefault("text", cb.get("text", "")) if cb.get("type") == "text" else None
            blocks[idx] = cb
        elif etype == "content_block_delta":
            idx = ev.get("index", 0)
            d = ev.get("delta", {}) or {}
            b = blocks.setdefault(idx, {"type": "text", "text": ""})
            if d.get("type") == "text_delta":
                b["text"] = b.get("text", "") + d.get("text", "")
            elif d.get("type") == "input_json_delta":
                b["partial_json"] = b.get("partial_json", "") + d.get("partial_json", "")
        elif etype == "message_delta":
            stop = (ev.get("delta", {}) or {}).get("stop_reason", stop)
            usage.update(ev.get("usage", {}) or {})
    content = [blocks[k] for k in sorted(blocks)]
    return usage, {"model": model, "stop_reason": stop, "content": content, "usage": usage}


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # injected by serve()
    upstream = "https://api.anthropic.com"
    recorder: Recorder | None = None
    dashboard: Dashboard | None = None

    def log_message(self, *args: Any) -> None:  # silence the default access log
        pass

    # all verbs funnel through one handler
    def do_POST(self) -> None: self._handle()
    def do_GET(self) -> None: self._handle()
    def do_PUT(self) -> None: self._handle()
    def do_DELETE(self) -> None: self._handle()

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            req_json = json.loads(body.decode("utf-8")) if body else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            req_json = {}

        u = urlsplit(self.upstream)
        is_https = u.scheme == "https"
        port = u.port or (443 if is_https else 80)
        host_header = u.hostname if not u.port else f"{u.hostname}:{u.port}"
        fwd = {k: v for k, v in self.headers.items() if k.lower() not in _HOP}
        fwd["Host"] = host_header

        t0 = time.perf_counter()
        try:
            ConnCls = http.client.HTTPSConnection if is_https else http.client.HTTPConnection
            conn = ConnCls(u.hostname, port, timeout=600)
            conn.request(self.command, self.path, body=body, headers=fwd)
            resp = conn.getresponse()
        except Exception as exc:  # upstream unreachable
            self._send_json(502, {"type": "error", "error": {"type": "proxy_error",
                                  "message": f"upstream: {exc}"}})
            self._record(req_json, None, (time.perf_counter() - t0) * 1000, error=str(exc))
            return

        ctype = (resp.getheader("Content-Type") or "")
        is_stream = bool(req_json.get("stream")) or ctype.startswith("text/event-stream")

        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in _HOP or k.lower() == "content-encoding":
                continue
            self.send_header(k, v)

        if is_stream:
            self.send_header("Connection", "close")
            self.end_headers()
            raw = self._pump(resp)
            _, response_obj = parse_sse(raw)
            self.close_connection = True
        else:
            data = resp.read()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
            try:
                response_obj = json.loads(data.decode("utf-8")) if data else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                response_obj = {}

        latency = (time.perf_counter() - t0) * 1000
        try:
            conn.close()
        except Exception:
            pass
        self._record(req_json, response_obj, latency)

    def _pump(self, resp: http.client.HTTPResponse) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = resp.read(2048)
            if not chunk:
                break
            chunks.append(chunk)
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                break
        return b"".join(chunks)

    def _send_json(self, status: int, obj: dict[str, Any]) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _record(self, req: dict, resp: dict | None, latency: float, error: str | None = None) -> None:
        if self.recorder is None:
            return
        step = self.recorder.record(req, resp, latency, error=error)
        if self.dashboard is not None:
            self.dashboard.on_call(step)


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(host: str, port: int, upstream: str, recorder: Recorder,
                dashboard: Dashboard | None) -> _Server:
    handler = type(
        "BoundHandler",
        (_Handler,),
        {"upstream": upstream.rstrip("/"), "recorder": recorder, "dashboard": dashboard},
    )
    return _Server((host, port), handler)
