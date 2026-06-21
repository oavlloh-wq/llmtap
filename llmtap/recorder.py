"""Writes a JSONL trace, one line per proxied call.

Format is intentionally identical to what `rewind` records and `cachelens`
reads, so the three tools share data with no glue:

    {"id", "ts", "latency_ms",
     "request":  {"model", "system", "tools", "messages", "max_tokens"},
     "response": {"model", "stop_reason", "content", "usage"},
     "error": null}
"""

from __future__ import annotations

import datetime as _dt
import json
import threading
from typing import Any


def _slim_request(req: dict[str, Any]) -> dict[str, Any]:
    keys = ("model", "system", "tools", "messages", "max_tokens", "stream")
    return {k: req[k] for k in keys if k in req}


class Recorder:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._n = 0

    def record(
        self,
        request: dict[str, Any],
        response: dict[str, Any] | None,
        latency_ms: float,
        error: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            step = {
                "id": self._n,
                "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                "latency_ms": round(latency_ms, 1),
                "request": _slim_request(request or {}),
                "response": response,
                "error": error,
            }
            self._n += 1
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(step, ensure_ascii=False) + "\n")
            return step
