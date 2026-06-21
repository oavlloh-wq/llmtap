"""llmtap — a transparent observability proxy for the Anthropic API.

Point your client at it (no code change, just ANTHROPIC_BASE_URL) and every call
is forwarded to the real API — streaming included — while llmtap records a trace,
tracks tokens/cost/cache in real time, and prints a live terminal dashboard.

    llmtap up --port 8400 --trace run.jsonl
    ANTHROPIC_BASE_URL=http://localhost:8400 python your_agent.py

The trace it writes is the same format read by `rewind` and `cachelens`.
"""

__version__ = "0.1.0"
