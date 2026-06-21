"""llmtap CLI: `up` (run the proxy) and `selftest` (offline proof it works)."""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .dashboard import Dashboard
from .recorder import Recorder
from .server import make_server


def cmd_up(args: argparse.Namespace) -> int:
    recorder = Recorder(args.trace)
    dash = Dashboard(quiet=args.quiet)
    server = make_server(args.host, args.port, args.upstream, recorder, dash)
    dash.banner(args.host, args.port, args.upstream.rstrip("/"), args.trace)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down…")
    finally:
        server.shutdown()
        dash.summary()
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """Spin up a fake upstream, run the proxy against it, and verify end-to-end.

    No network and no API key: this proves forwarding, streaming, and recording.
    """
    import http.server
    import json
    import os
    import tempfile
    import threading
    import urllib.request

    ok = True

    def check(name: str, cond: bool) -> None:
        nonlocal ok
        mark = "\033[32m✓\033[0m" if cond else "\033[31m✗\033[0m"
        print(f"  {mark} {name}")
        ok = ok and cond

    CANNED = {
        "id": "msg_test", "type": "message", "role": "assistant",
        "model": "claude-opus-4-8", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "hello from upstream"}],
        "usage": {"input_tokens": 11, "output_tokens": 4,
                  "cache_read_input_tokens": 7, "cache_creation_input_tokens": 0},
    }
    SSE = (
        'event: message_start\n'
        'data: {"type":"message_start","message":{"model":"claude-opus-4-8","usage":{"input_tokens":9,"cache_read_input_tokens":0}}}\n\n'
        'event: content_block_start\n'
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"streamed "}}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"answer"}}\n\n'
        'event: message_delta\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":6}}\n\n'
        'data: [DONE]\n\n'
    )

    class FakeUpstream(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            wants_stream = b'"stream": true' in body or b'"stream":true' in body
            if wants_stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(SSE.encode("utf-8"))
            else:
                data = json.dumps(CANNED).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    import socketserver

    class _T(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    up = _T(("127.0.0.1", 0), FakeUpstream)
    up_port = up.server_address[1]
    threading.Thread(target=up.serve_forever, daemon=True).start()

    trace_path = os.path.join(tempfile.mkdtemp(), "selftest.jsonl")
    recorder = Recorder(trace_path)
    proxy = make_server("127.0.0.1", 0, f"http://127.0.0.1:{up_port}", recorder, Dashboard(quiet=True))
    proxy_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, daemon=True).start()

    base = f"http://127.0.0.1:{proxy_port}"
    # Bypass any system HTTP proxy — we're talking to localhost.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    print(f"{'':2}fake upstream :{up_port}  ·  proxy :{proxy_port}\n")

    # 1) non-streaming
    req = urllib.request.Request(
        f"{base}/v1/messages",
        data=json.dumps({"model": "claude-opus-4-8", "max_tokens": 64,
                         "messages": [{"role": "user", "content": "hi"}]}).encode(),
        headers={"Content-Type": "application/json", "x-api-key": "sk-test"},
    )
    out = json.loads(opener.open(req, timeout=10).read())
    check("non-stream: response forwarded unchanged",
          out.get("content", [{}])[0].get("text") == "hello from upstream")

    # 2) streaming
    req2 = urllib.request.Request(
        f"{base}/v1/messages",
        data=json.dumps({"model": "claude-opus-4-8", "max_tokens": 64, "stream": True,
                         "messages": [{"role": "user", "content": "hi"}]}).encode(),
        headers={"Content-Type": "application/json", "x-api-key": "sk-test"},
    )
    streamed = opener.open(req2, timeout=10).read().decode()
    check(
        "stream: raw SSE bytes passed through",
        "event: message_start" in streamed
        and "streamed " in streamed
        and "answer" in streamed,
    )

    # 3) recording
    with open(trace_path, encoding="utf-8") as fh:
        lines = [json.loads(x) for x in fh if x.strip()]
    check("trace: both calls recorded", len(lines) == 2)
    check("trace: non-stream usage captured",
          lines[0]["response"]["usage"]["cache_read_input_tokens"] == 7)
    check("trace: stream reconstructed text + stop_reason",
          lines[1]["response"]["stop_reason"] == "end_turn"
          and lines[1]["response"]["content"][0]["text"] == "streamed answer")
    check("trace: stream output tokens parsed from SSE",
          lines[1]["response"]["usage"].get("output_tokens") == 6)

    proxy.shutdown()
    up.shutdown()
    print()
    if ok:
        print("\033[32mall checks passed — llmtap works end-to-end.\033[0m")
        return 0
    print("\033[31msome checks failed.\033[0m")
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="llmtap",
                                description="Transparent observability proxy for the Anthropic API.")
    p.add_argument("--version", action="version", version=f"llmtap {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    up = sub.add_parser("up", help="run the proxy")
    up.add_argument("--host", default="127.0.0.1")
    up.add_argument("--port", type=int, default=8400)
    up.add_argument("--upstream", default="https://api.anthropic.com",
                    help="API to forward to (default: Anthropic)")
    up.add_argument("--trace", default="llmtap.jsonl", help="JSONL trace output path")
    up.add_argument("-q", "--quiet", action="store_true", help="no per-call dashboard line")
    up.set_defaults(func=cmd_up)

    st = sub.add_parser("selftest", help="offline end-to-end test (no network/key)")
    st.set_defaults(func=cmd_selftest)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
