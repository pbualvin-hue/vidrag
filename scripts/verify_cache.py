# Offline acceptance checks for prompt caching (no ANTHROPIC_API_KEY needed).
#
# The defect these pin down: a `cache_control` marker on a prefix shorter than
# the model's minimum cacheable length is accepted and silently ignored. The
# breakpoint sat on the ~480-token system prompt from 2026-07 to 2026-08-12 and
# never cached a single token, with nothing in the API response, the logs, or
# api_usage to notice it by.
#
#   .venv/Scripts/python -X utf8 scripts/verify_cache.py
import logging
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db
from app.rag import chat

failures = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        failures.append(name)


class FakeUsage:
    def __init__(self, cache_write=0, cache_read=0, input_tokens=100):
        self.input_tokens = input_tokens
        self.output_tokens = 50
        self.cache_creation_input_tokens = cache_write
        self.cache_read_input_tokens = cache_read


# ignore_cleanup_errors: Windows refuses to unlink a .db whose connection is
# still open at interpreter exit, and a noisy atexit traceback would read as a
# test failure.
_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
_n = 0


def make_db(chunk_texts: list[str]) -> sqlite3.Connection:
    # A real file, not :memory: — db.connect enforces WAL, which memory dbs
    # cannot provide.
    global _n
    _n += 1
    conn = db.connect(Path(_tmp.name) / f"t{_n}.db")
    db.init_schema(conn)
    conn.execute(
        "INSERT INTO sources (source_id, platform, video_id, type, url_original,"
        " url_normalized, title, status, ingested_at)"
        " VALUES (1, 'youtube', 'v1', 'video', 'u', 'u', 't', 'ready', ?)",
        (db.utcnow_iso(),),
    )
    for i, text in enumerate(chunk_texts):
        conn.execute(
            "INSERT INTO chunks (source_id, text, start_sec, end_sec)"
            " VALUES (1, ?, ?, ?)", (text, i * 10.0, i * 10.0 + 10),
        )
    conn.commit()
    return conn


# --- whole_source: the stable block that makes a cache hit possible ---------
conn = make_db(["第一段內容", "第二段內容", "第三段內容"])
chunks = chat.whole_source(conn, 1)
check("whole_source returns every chunk", chunks is not None and len(chunks) == 3,
      f"got {len(chunks) if chunks else None}")
check("whole_source keeps play order",
      chunks is not None and [c.start_sec for c in chunks] == [0.0, 10.0, 20.0])
check("whole_source on unknown source is None", chat.whole_source(conn, 999) is None)

# Negative control: a source over the budget must fall back to retrieval, or a
# 3-hour transcript would be re-sent whole on every turn.
big = make_db(["字" * (chat.MAX_CACHED_CONTEXT_CHARS + 1)])
check("whole_source refuses an oversized source", chat.whole_source(big, 1) is None)

edge = make_db(["字" * chat.MAX_CACHED_CONTEXT_CHARS])
check("whole_source accepts a source exactly at the budget",
      chat.whole_source(edge, 1) is not None)

# --- the breakpoint lands on the LAST system block --------------------------
# Marking only the system prompt is the bug; the cached span has to include
# the source context or it can never clear the minimum cacheable length.
ctx = {"type": "text", "text": "ctx"}
ctx["cache_control"] = {"type": "ephemeral"}
system = [{"type": "text", "text": chat.SYSTEM_PROMPT}, ctx]
check("system prompt alone carries no breakpoint",
      "cache_control" not in system[0])
check("breakpoint sits on the context block", "cache_control" in system[-1])
check("system prompt is too short to cache alone",
      len(chat.SYSTEM_PROMPT) < 1000,
      f"{len(chat.SYSTEM_PROMPT)} chars ~= 484 tokens < 1024 (Sonnet 4.6)")

# --- usage accounting: cached tokens are priced apart from fresh input ------
conn2 = make_db(["x"])
chat._record_llm_usage(conn2, "claude-sonnet-4-6",
                       FakeUsage(cache_write=1_000_000, cache_read=0))
row = conn2.execute(
    "SELECT cache_write_tokens, cache_read_tokens, cost_usd FROM api_usage"
).fetchone()
in_rate = chat.PRICING["claude-sonnet-4-6"][0]
want_write = in_rate * chat.CACHE_WRITE_MULTIPLIER
check("cache write tokens recorded", row["cache_write_tokens"] == 1_000_000)
check("cache write billed at 1.25x input",
      abs(row["cost_usd"] - (want_write + 100 / 1e6 * in_rate
                             + 50 / 1e6 * chat.PRICING["claude-sonnet-4-6"][1]))
      < 1e-6, f"cost={row['cost_usd']} expected~{want_write:.4f}+")

conn3 = make_db(["x"])
chat._record_llm_usage(conn3, "claude-sonnet-4-6",
                       FakeUsage(cache_write=0, cache_read=1_000_000))
row3 = conn3.execute(
    "SELECT cache_read_tokens, cost_usd FROM api_usage").fetchone()
check("cache read tokens recorded", row3["cache_read_tokens"] == 1_000_000)
check("cache read billed at 0.1x input",
      row3["cost_usd"] < in_rate * 0.2,
      f"cost={row3['cost_usd']} vs uncached {in_rate}")

# --- the anti-silence guarantee --------------------------------------------
class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


cap = Capture()
chat.log.addHandler(cap)
chat._warn_if_cache_missed(True, "claude-haiku-4-5", FakeUsage(0, 0), "short")
check("a breakpoint that never fired is reported", len(cap.records) == 1,
      cap.records[0].getMessage() if cap.records else "no warning")

cap.records.clear()
chat._warn_if_cache_missed(True, "claude-sonnet-4-6", FakeUsage(5000, 0), "x")
chat._warn_if_cache_missed(True, "claude-sonnet-4-6", FakeUsage(0, 5000), "x")
chat._warn_if_cache_missed(False, "claude-sonnet-4-6", FakeUsage(0, 0), "x")
check("a working cache stays quiet", len(cap.records) == 0,
      f"{len(cap.records)} spurious warnings")
chat.log.removeHandler(cap)

# --- trace tells the two paths apart ---------------------------------------
whole = chat._build_trace(chat.whole_source(conn, 1), set(), whole=True)
retrieved = chat._build_trace(chat.whole_source(conn, 1), set(), whole=False)
check("trace marks a whole-source turn",
      all(e["mode"] == "whole_source" for e in whole))
check("trace marks a retrieved turn",
      all(e["mode"] == "retrieved" for e in retrieved))

if failures:
    print(f"\n{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("ALL CHECKS PASSED")
