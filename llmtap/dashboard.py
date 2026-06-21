"""Live terminal dashboard: a line per call plus running totals."""

from __future__ import annotations

import os
import sys
import threading
from typing import Any

# (input, output) USD per 1M tokens.
PRICE = {
    "claude-fable-5": (10.0, 50.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-4-6": (5.0, 25.0),
    "claude-opus-4-5": (5.0, 25.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
}
DEFAULT_PRICE = (5.0, 25.0)
READ_MULT, WRITE_MULT = 0.1, 1.25


def _on() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


class _C:
    def __init__(self, on: bool) -> None:
        g = lambda c: c if on else ""  # noqa: E731
        self.red, self.green, self.yellow = g("\033[31m"), g("\033[32m"), g("\033[33m")
        self.blue, self.cyan, self.dim = g("\033[34m"), g("\033[36m"), g("\033[2m")
        self.bold, self.reset = g("\033[1m"), g("\033[0m")


def cost_of(model: str, usage: dict[str, Any]) -> float:
    pin, pout = PRICE.get(model, DEFAULT_PRICE)
    fresh = int(usage.get("input_tokens", 0) or 0)
    read = int(usage.get("cache_read_input_tokens", 0) or 0)
    write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    out = int(usage.get("output_tokens", 0) or 0)
    return (
        fresh * pin
        + read * pin * READ_MULT
        + write * pin * WRITE_MULT
        + out * pout
    ) / 1_000_000


class Dashboard:
    def __init__(self, quiet: bool = False) -> None:
        self.quiet = quiet
        self.c = _C(_on())
        self._lock = threading.Lock()
        self.calls = 0
        self.errors = 0
        self.cost = 0.0
        self.in_tok = 0
        self.out_tok = 0
        self.cache_read = 0

    def banner(self, host: str, port: int, upstream: str, trace: str) -> None:
        c = self.c
        print(f"{c.bold}{c.cyan}llmtap{c.reset} listening on "
              f"{c.bold}http://{host}:{port}{c.reset}")
        print(f"  {c.dim}→ upstream {upstream}{c.reset}")
        print(f"  {c.dim}→ trace    {trace}{c.reset}")
        print(f"\n  point your client here:")
        print(f"  {c.green}export ANTHROPIC_BASE_URL=http://{host}:{port}{c.reset}\n")
        if not self.quiet:
            print(f"{c.dim}{'#':>4}  {'model':<18} {'in→out':>14} {'cache':>7} "
                  f"{'$':>9} {'lat':>7}{c.reset}")

    def on_call(self, step: dict[str, Any]) -> None:
        c = self.c
        resp = step.get("response") or {}
        usage = resp.get("usage") or {}
        model = resp.get("model") or (step.get("request") or {}).get("model", "?")
        fresh = int(usage.get("input_tokens", 0) or 0)
        read = int(usage.get("cache_read_input_tokens", 0) or 0)
        out = int(usage.get("output_tokens", 0) or 0)
        cost = cost_of(model, usage)
        streamed = (step.get("request") or {}).get("stream")

        with self._lock:
            self.calls += 1
            self.in_tok += fresh
            self.out_tok += out
            self.cache_read += read
            if step.get("error"):
                self.errors += 1
            else:
                self.cost += cost

        if self.quiet:
            return
        if step.get("error"):
            print(f"{c.red}{self.calls:>4}  ERROR  {step['error']}{c.reset}")
            return
        cache_str = f"{c.green}{read}{c.reset}" if read else f"{c.dim}0{c.reset}"
        tag = f"{c.dim} ~{c.reset}" if streamed else ""
        print(
            f"{c.bold}{self.calls:>4}{c.reset}  {model:<18} "
            f"{fresh:>6}→{out:<6} {cache_str:>7} "
            f"{c.yellow}${cost:>7.4f}{c.reset} {step.get('latency_ms', 0) / 1000:>6.1f}s{tag}"
        )

    def summary(self) -> None:
        c = self.c
        print(f"\n{c.bold}── session ──{c.reset}")
        print(f"  calls       {self.calls}  ({c.red}{self.errors} errors{c.reset})")
        print(f"  tokens      {self.in_tok:,} in / {self.out_tok:,} out  "
              f"({c.green}{self.cache_read:,} from cache{c.reset})")
        print(f"  total spend {c.bold}{c.yellow}${self.cost:.4f}{c.reset}")
