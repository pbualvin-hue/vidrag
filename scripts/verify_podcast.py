# Offline checks for ingest_podcast (rule 1 podcast, 2026-07-17).
# Written 2026-08-12 as the precondition for extracting the shared chunk-write
# and failure-cleanup helpers: this path had zero coverage, and refactoring
# untested code that already works in production is a bad trade.
# The ffprobe/Groq/network boundary is stubbed; everything below it is real.
# Run: .venv/Scripts/python -X utf8 scripts/verify_podcast.py
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app import db
from app.config import Settings
from app.ingest import pipeline, podcast
from app.ingest.base import TranscriptSegment
from app.ingest.transcribe import TranscriptionResult

failures = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        failures.append(name)


class StubEmbedder:
    model_name = "stub-model"
    dim = 4

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(4, dtype=np.float32)
        v[len(text) % 4] = 1.0
        return v

    def embed_chunks(self, title: str, texts: list[str]) -> list[np.ndarray]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> np.ndarray:
        return self._vec(text)


def settings_for(data_dir: Path, groq_key: str = "gsk_test") -> Settings:
    return Settings(
        data_dir=data_dir, db_path=data_dir / "t.db", groq_api_key=groq_key,
        anthropic_api_key="", app_token="", mcp_token="",
        monthly_budget_usd=5, max_video_duration_secs=14400,
        chat_model_mode="accurate", embedding_model="stub-model",
    )


EPISODE = {
    "guid": "https://example.com/ep/42",
    "title": "第 42 集:個人知識庫怎麼設計",
    "audio_url": "https://example.com/ep42.mp3",
    "link": "https://example.com/ep/42.html",
    "published_at": "2026-05-04T00:00:00Z",
    "duration_secs": 1800,
    "feed_title": "某個播客",
}


def install_stubs(segments: list | None = None, duration: float = 1800.0,
                  download_error: Exception | None = None) -> None:
    """Replace the network + Groq boundary; everything below stays real."""
    def fake_download(audio_url, workdir, max_secs, declared=None):
        if download_error:
            raise download_error
        Path(workdir).mkdir(parents=True, exist_ok=True)
        p = Path(workdir) / "ep.mp3"
        p.write_bytes(b"fake-audio")
        return p

    podcast.download_episode = fake_download
    segs = segments if segments is not None else [
        TranscriptSegment(text="這集在講個人知識庫的切塊策略。", start_sec=0.0,
                          end_sec=30.0)]
    pipeline.transcribe = lambda path, workdir, key, vocab_path=None: (
        TranscriptionResult(segments=segs, language="zh",
                            audio_duration_secs=duration))
    pipeline._finalize_display_title = lambda conn, settings, source_id: None


def fresh_db(data_dir: Path):
    st = settings_for(data_dir)
    conn = db.connect(st.db_path)
    db.init_schema(conn)
    stub = StubEmbedder()
    db.ensure_embedding_model(conn, stub.model_name, stub.dim)
    return st, conn, stub


# --- episode_id: stable and content-addressed ------------------------------
check("episode_id is stable",
      podcast.episode_id("guid-a") == podcast.episode_id("guid-a"))
check("different guids -> different ids",
      podcast.episode_id("guid-a") != podcast.episode_id("guid-b"))

# --- happy path -------------------------------------------------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    data_dir = Path(td)
    st, conn, stub = fresh_db(data_dir)
    install_stubs()

    out = pipeline.ingest_podcast(EPISODE, st, conn, stub)
    check("ingest ok", out.status == "ready" and out.chunk_count > 0,
          f"{out.status}/{out.chunk_count}")
    row = conn.execute("SELECT * FROM sources WHERE source_id = ?",
                       (out.source_id,)).fetchone()
    check("typed podcast/podcast",
          row["type"] == "podcast" and row["platform"] == "podcast",
          f"{row['type']}/{row['platform']}")
    check("feed title prefixes the episode title",
          row["title"].startswith("某個播客:"), row["title"])
    check("canonical url prefers the episode page",
          row["url_normalized"] == EPISODE["link"], row["url_normalized"])
    check("publish date kept (rule 13 citations need it)",
          row["published_at"] == EPISODE["published_at"], row["published_at"])
    check("status ready", row["status"] == "ready", row["status"])
    chunks = conn.execute("SELECT COUNT(*) FROM chunks WHERE source_id = ?",
                          (out.source_id,)).fetchone()[0]
    vecs = conn.execute(
        "SELECT COUNT(*) FROM chunk_vectors WHERE chunk_id IN"
        " (SELECT chunk_id FROM chunks WHERE source_id = ?)",
        (out.source_id,)).fetchone()[0]
    check("chunks and vectors written 1:1",
          chunks == out.chunk_count and vecs == chunks, f"{chunks}/{vecs}")
    check("chunks are audio modality",
          conn.execute("SELECT DISTINCT modality FROM chunks WHERE source_id = ?",
                       (out.source_id,)).fetchone()[0] == "audio")
    # 成本守則:轉錄一回來費用就是真的,必須記帳
    cost = conn.execute(
        "SELECT COUNT(*), SUM(cost_usd) FROM api_usage WHERE provider = 'groq'"
    ).fetchone()
    check("transcription cost recorded", cost[0] == 1 and cost[1] > 0, str(cost))

    # 同一集重收 → duplicate,不重轉
    out2 = pipeline.ingest_podcast(EPISODE, st, conn, stub)
    check("same guid -> duplicate",
          out2.status == "duplicate" and out2.source_id == out.source_id,
          f"{out2.status}/{out2.source_id}")
    check("duplicate does not re-bill",
          conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 1)
    conn.close()

# --- failure paths ----------------------------------------------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    data_dir = Path(td)
    st, conn, stub = fresh_db(data_dir)

    # 轉錄回空:source 標 failed,不留孤兒向量
    install_stubs(segments=[])
    try:
        pipeline.ingest_podcast(EPISODE, st, conn, stub)
        check("empty transcript raises", False, "no error")
    except RuntimeError as exc:
        check("empty transcript raises", "轉錄結果為空" in str(exc), str(exc)[:50])
    row = conn.execute("SELECT status FROM sources ORDER BY source_id DESC"
                       " LIMIT 1").fetchone()
    check("failed episode marked failed", row["status"] == "failed", row["status"])
    check("no orphan vectors after failure",
          conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0] == 0)
    check("temp workdir cleaned up (rule 17)",
          not any((data_dir / "tmp").glob("podcast_*")) if (data_dir / "tmp").exists()
          else True)

    # 失敗的那一集可以重收:去重不能把 failed 當成活的重複
    install_stubs()
    out = pipeline.ingest_podcast(EPISODE, st, conn, stub)
    check("a failed episode can be re-ingested", out.status == "ready", out.status)
    check("re-ingest leaves exactly one source row",
          conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1)
    conn.close()

# --- missing key: explicit, not a silent empty ingest -----------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    data_dir = Path(td)
    st = settings_for(data_dir, groq_key="")
    conn = db.connect(st.db_path)
    db.init_schema(conn)
    stub = StubEmbedder()
    db.ensure_embedding_model(conn, stub.model_name, stub.dim)
    install_stubs()
    try:
        pipeline.ingest_podcast(EPISODE, st, conn, stub)
        check("missing GROQ key raises", False, "no error")
    except RuntimeError as exc:
        check("missing GROQ key raises", "GROQ_API_KEY" in str(exc), str(exc)[:50])
    from app.errors import is_permanent, translate
    check("missing key is translated, not 'unexpected error'",
          translate("Podcast 需要 GROQ_API_KEY 進行轉錄").category == "missing_api_key")
    check("missing key is permanent",
          is_permanent("Podcast 需要 GROQ_API_KEY 進行轉錄"))
    conn.close()

# --- 失敗的 job 必須連得回它建立的 source -----------------------------------
# 這是 2026-08-13 盤點抓到的缺陷:jobs.source_id 只在成功時寫,失敗全是 NULL,
# 於是 /api/videos 查不到失敗原因,一律顯示「處理時發生預期外的錯誤」
# (當時 55 筆失敗 job 有 53 筆如此)。走真實 worker,不是只測 pipeline。
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td, patch("app.config.load_settings") as reload_settings:
    from app.worker import Worker, enqueue_ingest_podcast

    data_dir = Path(td)
    st, conn, stub = fresh_db(data_dir)
    reload_settings.return_value = st
    install_stubs(segments=[])          # 轉錄回空 → 一定失敗
    job_id = enqueue_ingest_podcast(conn, EPISODE)

    w = Worker(st)
    w._embedder = stub
    job = conn.execute("SELECT job_id, kind, payload, source_id, retries,"
                       " max_retries FROM jobs WHERE job_id = ?",
                       (job_id,)).fetchone()
    conn.execute("UPDATE jobs SET status = 'processing' WHERE job_id = ?",
                 (job_id,))
    conn.commit()
    try:
        w._process(conn, job)
    except Exception as exc:            # noqa: BLE001 — 正是要測失敗路徑
        from app.worker import _fail_or_retry
        _fail_or_retry(conn, job, exc)

    row = conn.execute("SELECT status, source_id, error FROM jobs"
                       " WHERE job_id = ?", (job_id,)).fetchone()
    check("failed job is linked to the source it created",
          row["source_id"] is not None, f"source_id={row['source_id']}")
    check("failed job keeps the real reason",
          "轉錄結果為空" in (row["error"] or ""), (row["error"] or "")[:50])
    # 消費端的實際查詢:/api/videos 就是這樣找失敗原因的
    src = conn.execute("SELECT source_id FROM sources WHERE status = 'failed'"
                       " ORDER BY source_id DESC LIMIT 1").fetchone()
    found = conn.execute(
        "SELECT error FROM jobs WHERE source_id = ? AND error IS NOT NULL"
        " ORDER BY job_id DESC LIMIT 1", (src["source_id"],)).fetchone()
    check("the consumer query now finds a reason (not the generic fallback)",
          found is not None and "轉錄結果為空" in found["error"],
          (found["error"] if found else "(仍然查不到)")[:50])

    # **第二次嘗試**:一旦 jobs.source_id 有值,重收會呼叫 db.delete_source,
    # 而它原本會連「正在執行的這一列 job」一起刪掉——job 在自己執行到一半時
    # 消滅自己,後續 UPDATE 命中 0 列,失敗原因與 retries 全部消失
    # (2026-08-13 審查抓到,是 source_id 修復本身引入的迴圈)
    job2 = conn.execute("SELECT job_id, kind, payload, source_id, retries,"
                        " max_retries FROM jobs WHERE job_id = ?",
                        (job_id,)).fetchone()
    check("the job row survives its own retry", job2 is not None,
          "job 列在重試前就被刪掉了" if job2 is None else "still there")
    if job2 is not None:
        conn.execute("UPDATE jobs SET status = 'processing' WHERE job_id = ?",
                     (job_id,))
        conn.commit()
        try:
            w._process(conn, job2)
        except Exception as exc:                     # noqa: BLE001
            _fail_or_retry(conn, job2, exc)
        again = conn.execute("SELECT status, source_id, error, retries FROM jobs"
                             " WHERE job_id = ?", (job_id,)).fetchone()
        check("a second failure is still recorded",
              again is not None and again["error"],
              (again["error"][:32] if again and again["error"]
               else "(第二次的失敗沒被記下來)"))
        check("retries actually advanced",
              again is not None and again["retries"] >= 2,
              f"retries={again['retries'] if again else 'n/a'}")
        check("and it still points at a source",
              again is not None and again["source_id"] is not None,
              f"source_id={again['source_id'] if again else 'n/a'}")
    # 成本一旦記帳就不得被 rollback 掉(_transcribe_and_bill 的核心承諾)
    check("the transcription cost survives the failure",
          conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] >= 1)
    conn.close()

print()
if failures:
    print("FAILED:", failures)
    sys.exit(1)
print("ALL CHECKS PASSED")
