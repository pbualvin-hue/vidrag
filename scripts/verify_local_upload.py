# Offline checks for local video-file upload (rule 1 local, 2026-08-12),
# the notes page's 找相似 endpoint (D5), and the access-log token redaction.
# Covers the upload HTTP surface (path traversal, size cap, empty body),
# the ingest_local_file pipeline (duration gate, audio gate, dedup by content,
# rule-17 temp deletion), and GET /api/notes/{id}/similar.
# Run: .venv/Scripts/python -X utf8 scripts/verify_local_upload.py
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app import db
from app.config import Settings
from app.ingest import pipeline
from app.ingest.base import AdapterError, VideoTooLongError
from app.ingest.transcribe import TranscriptionResult
from app.ingest.base import TranscriptSegment
from app.rag import notes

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
        v[0] += 0.01 * (len(text) % 7)
        return v

    def embed_chunks(self, title: str, texts: list[str]) -> list[np.ndarray]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> np.ndarray:
        return self._vec(text)


def settings_for(data_dir: Path, max_duration: int = 14400,
                 groq_key: str = "gsk_test", app_token: str = "") -> Settings:
    return Settings(
        data_dir=data_dir, db_path=data_dir / "t.db", groq_api_key=groq_key,
        anthropic_api_key="", app_token=app_token, mcp_token="",
        monthly_budget_usd=5, max_video_duration_secs=max_duration,
        chat_model_mode="accurate", embedding_model="stub-model",
    )


seen_workdirs: list[tuple[Path, bool]] = []


def install_stubs(duration: float, has_audio: bool = True,
                  segments: list | None = None) -> None:
    """Replace the ffprobe/Groq boundary so these checks stay offline."""
    pipeline.probe_duration = lambda path: duration
    pipeline.has_audio_stream = lambda path: has_audio
    segs = segments if segments is not None else [
        TranscriptSegment(text="這是一段測試逐字稿的內容。", start_sec=0.0,
                          end_sec=12.0)]

    def fake_transcribe(path, workdir, key, vocab_path=None):
        # 真的 transcribe 第一件事就是 ffmpeg 寫檔到 workdir——目錄不存在
        # 就會失敗。stub 掉之後這個前提會靜默消失,所以在這裡記錄下來斷言
        seen_workdirs.append((Path(workdir), Path(workdir).is_dir()))
        return TranscriptionResult(segments=segs, language="zh",
                                   audio_duration_secs=duration)

    pipeline.transcribe = fake_transcribe
    # 摘要/顯示名要打 Anthropic,這裡不是受測範圍
    pipeline._finalize_display_title = lambda conn, settings, source_id: None


def make_file(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


# --- local_file_id: content-addressed, not name-addressed -------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    d = Path(td)
    a = make_file(d / "movie.mp4", b"same-bytes" * 1000)
    b = make_file(d / "renamed-copy.mp4", b"same-bytes" * 1000)
    c = make_file(d / "other.mp4", b"different" * 1000)
    check("same bytes -> same id",
          pipeline.local_file_id(a) == pipeline.local_file_id(b))
    check("different bytes -> different id",
          pipeline.local_file_id(a) != pipeline.local_file_id(c))
    check("id is a bounded hex string",
          len(pipeline.local_file_id(a)) == 32
          and all(ch in "0123456789abcdef" for ch in pipeline.local_file_id(a)))

# --- pipeline: happy path, dedup, rule-17 deletion --------------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    data_dir = Path(td)
    st = settings_for(data_dir)
    conn = db.connect(st.db_path)
    db.init_schema(conn)
    stub = StubEmbedder()
    db.ensure_embedding_model(conn, stub.model_name, stub.dim)
    install_stubs(duration=7200.0)

    up = make_file(data_dir / "upload.bin", b"movie-bytes" * 5000)
    out = pipeline.ingest_local_file(str(up), "我的投資影片.mp4", st, conn, stub,
                                     published_at="2026-05-04")
    check("ingest ok", out.status == "ready" and out.chunk_count > 0,
          f"status={out.status} chunks={out.chunk_count}")
    # 這條在 Pi 上是真的壞過:本機檔沒有下載步驟去建 workdir,ffmpeg 前處理
    # 就寫不出檔("Error opening output …: No such file or directory")
    check("workdir exists when transcribe is called",
          bool(seen_workdirs) and seen_workdirs[-1][1],
          str(seen_workdirs[-1]) if seen_workdirs else "transcribe not called")
    # rule 17:轉錄完成即刪除影片檔
    check("uploaded file deleted after success", not up.exists())
    row = conn.execute("SELECT * FROM sources WHERE source_id = ?",
                       (out.source_id,)).fetchone()
    check("source typed video/local",
          row["type"] == "video" and row["platform"] == "local",
          f"{row['type']}/{row['platform']}")
    check("url_normalized is synthetic local id",
          row["url_normalized"] == f"local:{row['video_id']}",
          row["url_normalized"])
    check("filename kept as provenance label",
          row["url_original"] == "我的投資影片.mp4", row["url_original"])
    check("user-supplied content date wins over ingest time",
          row["published_at"].startswith("2026-05-04"), row["published_at"])
    check("duration stored", row["duration_secs"] == 7200, row["duration_secs"])
    check("status ready", row["status"] == "ready", row["status"])
    chunks = conn.execute("SELECT COUNT(*) FROM chunks WHERE source_id = ?",
                          (out.source_id,)).fetchone()[0]
    check("chunks written", chunks == out.chunk_count, f"{chunks}")
    vecs = conn.execute(
        "SELECT COUNT(*) FROM chunk_vectors WHERE chunk_id IN"
        " (SELECT chunk_id FROM chunks WHERE source_id = ?)",
        (out.source_id,)).fetchone()[0]
    check("vectors written", vecs == chunks, f"{vecs}")

    # 同一支影片重傳(不同檔名)→ duplicate,不重轉
    up2 = make_file(data_dir / "again.bin", b"movie-bytes" * 5000)
    out2 = pipeline.ingest_local_file(str(up2), "副本.mp4", st, conn, stub)
    check("re-upload of same bytes -> duplicate",
          out2.status == "duplicate" and out2.source_id == out.source_id,
          f"{out2.status}/{out2.source_id}")
    # duplicate 也必須刪檔:內容已經在庫裡,這份位元組沒有用途。漏掉的話
    # 「以為失敗而重傳三次」= 三份 6 GB 常駐 SD 卡(稽核 2026-08-12)
    check("duplicate deletes the upload", not up2.exists())
    conn.close()

# --- pipeline: the gates ----------------------------------------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    data_dir = Path(td)
    st = settings_for(data_dir, max_duration=14400)
    conn = db.connect(st.db_path)
    db.init_schema(conn)
    stub = StubEmbedder()
    db.ensure_embedding_model(conn, stub.model_name, stub.dim)

    # 缺檔:人話訊息,而不是裸 FileNotFoundError
    install_stubs(duration=60.0)
    try:
        pipeline.ingest_local_file(str(data_dir / "gone.bin"), "gone.mp4",
                                   st, conn, stub)
        check("missing file raises", False, "no error")
    except RuntimeError as exc:
        check("missing file raises human message", "重新上傳" in str(exc), str(exc))

    # 超時長:VideoTooLongError,且訊息帶 duration_check 供 errors.translate 命中
    install_stubs(duration=20000.0)
    too_long = make_file(data_dir / "long.bin", b"x" * 100)
    try:
        pipeline.ingest_local_file(str(too_long), "long.mp4", st, conn, stub)
        check("too-long rejected", False, "no error")
    except VideoTooLongError as exc:
        from app.errors import translate
        human = translate(str(exc))
        check("too-long rejected with translatable error",
              "duration_check" in str(exc) and human.category == "too_long",
              human.message)
        # 訊息不得複述一個寫死的時數:上限可調,複述就會在調整後說謊
        check("too-long message states no hardcoded hour count",
              "3 小時" not in human.message, human.message)
    check("too-long upload deleted (rule 17)", not too_long.exists())
    check("too-long leaves no source row",
          conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0)

    # 沒有音軌:明確拒絕,不是空轉錄
    install_stubs(duration=60.0, has_audio=False)
    silent = make_file(data_dir / "silent.bin", b"y" * 100)
    try:
        pipeline.ingest_local_file(str(silent), "silent.mp4", st, conn, stub)
        check("no-audio rejected", False, "no error")
    except AdapterError as exc:
        check("no-audio rejected", "沒有音軌" in str(exc), str(exc))
    # 沒有音軌是檔案的確定性性質(重試一百次一樣),算終局失敗 → 刪檔
    check("no-audio upload deleted (permanent, rule 17)", not silent.exists())

    # 轉錄回空:source 標 failed、不留孤兒向量。**但檔案要留著**——
    # 這是可重試的失敗,刪了的話 worker 的重試必然撞「檔案不存在」
    # (2026-08-12 在預覽實測踩到:Groq key 是假的 → 首次失敗刪檔 →
    #  後兩次重試都報「檔案不存在」,真正的根因被蓋掉)
    install_stubs(duration=60.0, segments=[])
    empty = make_file(data_dir / "empty.bin", b"z" * 100)
    try:
        pipeline.ingest_local_file(str(empty), "empty.mp4", st, conn, stub)
        check("empty transcript raises", False, "no error")
    except RuntimeError as exc:
        check("empty transcript raises", "轉錄結果為空" in str(exc), str(exc))
    check("retryable failure KEEPS the upload for the retry", empty.exists())
    failed = conn.execute(
        "SELECT status FROM sources ORDER BY source_id DESC LIMIT 1").fetchone()
    check("failed run marks source failed", failed["status"] == "failed",
          failed["status"])
    orphan = conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0]
    check("no orphan vectors after failure", orphan == 0, f"{orphan}")

    # 而且重試要能真的成功:同一支檔案第二次跑(這次轉錄有結果)必須入庫,
    # 否則「留著檔案」只是留了一個沒人用得到的檔
    install_stubs(duration=60.0)
    retry_out = pipeline.ingest_local_file(str(empty), "empty.mp4", st, conn, stub)
    check("retry after a transient failure succeeds",
          retry_out.status == "ready", retry_out.status)
    check("successful retry deletes the upload", not empty.exists())

    # 暫時性失敗(網路)同樣留檔
    install_stubs(duration=60.0)
    def boom(*a, **k):
        raise RuntimeError("transcribe upload failed: connection reset by peer")
    pipeline.transcribe = boom
    transient = make_file(data_dir / "transient.bin", b"w" * 100)
    try:
        pipeline.ingest_local_file(str(transient), "t.mp4", st, conn, stub)
        check("transient failure raises", False, "no error")
    except RuntimeError:
        check("transient failure raises", True)
    check("transient failure KEEPS the upload", transient.exists())

    # 壞日期:不能等到傳完 8 GB 才在 worker 裡爆,而且要是終局失敗
    install_stubs(duration=60.0)
    bad = make_file(data_dir / "baddate.bin", b"v" * 100)
    try:
        pipeline.ingest_local_file(str(bad), "d.mp4", st, conn, stub,
                                   published_at="not-a-date")
        check("bad date raises", False, "no error")
    except ValueError as exc:
        check("bad date raises", True, str(exc)[:60])
    check("bad date is a terminal failure -> upload deleted", not bad.exists())
    conn.close()

# --- HTTP: the upload endpoint the PWA actually calls -----------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    import app.api.deps as deps
    from fastapi.testclient import TestClient

    data_dir = Path(td)
    st = settings_for(data_dir)
    c = db.connect(st.db_path)
    db.init_schema(c)
    db.ensure_embedding_model(c, "stub-model", 4)
    c.close()

    from app.main import app as fastapi_app
    fastapi_app.dependency_overrides[deps.get_settings] = lambda: st
    deps._embedder = StubEmbedder()

    upload_dir = data_dir / "uploads"
    with TestClient(fastapi_app) as client:
        def up(content: bytes, filename: str = "clip.mp4", **hdr):
            headers = {"X-Upload-Filename": filename, **hdr}
            return client.post("/api/ingest/file", content=content,
                               headers=headers)

        r = up(b"abc123")
        check("upload queues a job", r.status_code == 200
              and r.json()["results"][0]["status"] == "queued", r.text[:120])
        job_id = r.json()["results"][0]["job_id"]

        conn = db.connect(st.db_path)
        job = conn.execute("SELECT kind, payload FROM jobs WHERE job_id = ?",
                           (job_id,)).fetchone()
        check("job kind is ingest_file", job["kind"] == "ingest_file", job["kind"])
        import json as _json
        payload = _json.loads(job["payload"])
        stored = Path(payload["file_path"])
        # **不在 data/tmp 底下**:那棵樹每次 worker 啟動就被整個 rmtree,
        # 而 worker 重啟是管理頁的正常操作(還原、更新 yt-dlp)
        check("stored under data_dir/uploads (outside the swept tmp tree)",
              stored.parent == upload_dir, str(stored))
        check("stored bytes match", stored.read_bytes() == b"abc123")

        # metadata 走 header,不進 URL(access log 會逐字記下 URL,檔名帶個資)
        r = up(b"xyz", filename="%E6%8A%95%E8%B3%87%E5%BD%B1%E7%89%87.mp4")
        check("percent-encoded non-ascii filename decoded",
              r.json()["results"][0]["filename"] == "投資影片.mp4",
              r.json()["results"][0]["filename"])

        # 路徑穿越:檔名只是標籤,絕不參與落地路徑
        r = up(b"evil", filename="..%2F..%2F..%2Fetc%2Fpasswd")
        check("traversal filename accepted as label only", r.status_code == 200,
              r.text[:120])
        label = r.json()["results"][0]["filename"]
        check("traversal stripped to basename", label == "passwd", label)
        job2 = conn.execute(
            "SELECT payload FROM jobs ORDER BY job_id DESC LIMIT 1").fetchone()
        p2 = Path(_json.loads(job2["payload"])["file_path"]).resolve()
        check("traversal file still inside upload dir",
              p2.is_relative_to(upload_dir.resolve()), str(p2))

        # 空 body:400,而且不留空檔
        before = len(list(upload_dir.iterdir()))
        r = up(b"", filename="empty.mp4")
        check("empty upload -> 400", r.status_code == 400, r.text[:80])
        check("empty upload leaves no file",
              len(list(upload_dir.iterdir())) == before, "")

        # 宣告過大:在傳輸開始前就擋掉(不必先收 8 GB 才拒絕)
        r = up(b"x", filename="huge.mp4",
               **{"content-length": str(9 * 1024**3)})
        check("oversize content-length -> 413", r.status_code == 413,
              f"{r.status_code} {r.text[:80]}")

        # 壞日期在收 body 之前就擋掉(否則傳完 30 分鐘才說日期打錯)
        before = len(list(upload_dir.iterdir()))
        r = up(b"data", **{"X-Upload-Date": "13-13-2026"})
        check("bad date rejected before streaming -> 400",
              r.status_code == 400, f"{r.status_code} {r.text[:90]}")
        check("rejected upload wrote no file",
              len(list(upload_dir.iterdir())) == before, "")

        # 沒設 GROQ key 也一樣先擋:讓使用者白傳 8 GB 才失敗是不能接受的
        no_key = settings_for(data_dir, groq_key="")
        fastapi_app.dependency_overrides[deps.get_settings] = lambda: no_key
        r = up(b"data", filename="nokey.mp4")
        check("missing GROQ key rejected before streaming -> 400",
              r.status_code == 400 and "GROQ_API_KEY" in r.text, r.text[:90])
        fastapi_app.dependency_overrides[deps.get_settings] = lambda: st

        # 刪除來源要級聯到還躺著的上傳檔(rule 12-2 明列暫存檔)
        from app.worker import sweep_orphan_uploads
        orphan_before = len(list(upload_dir.iterdir()))
        swept = sweep_orphan_uploads(conn, st)
        check("sweep keeps files claimed by pending jobs",
              swept == 0 and len(list(upload_dir.iterdir())) == orphan_before,
              f"swept={swept}")
        conn.execute("UPDATE jobs SET status = 'failed'")
        conn.commit()
        swept = sweep_orphan_uploads(conn, st)
        check("sweep reclaims files no live job claims",
              swept == orphan_before and not any(upload_dir.iterdir()),
              f"swept={swept}/{orphan_before}")
        conn.close()

        # 網址參數形式的 token 已移除(2026-08-12):它是 token 進日誌的根因。
        # 兩個沒辦法送 header 的客戶端都改造了(縮圖走 fetch、捷徑送 header)
        tokened = settings_for(data_dir, app_token="sekret")
        fastapi_app.dependency_overrides[deps.get_settings] = lambda: tokened
        r = client.get("/api/notes?status=kept&token=sekret")
        check("query-string token no longer authenticates",
              r.status_code == 401, f"{r.status_code} {r.text[:60]}")
        r = client.get("/api/notes?status=kept",
                       headers={"X-App-Token": "sekret"})
        check("header token still authenticates", r.status_code == 200,
              f"{r.status_code} {r.text[:60]}")
        fastapi_app.dependency_overrides[deps.get_settings] = lambda: st

        # 找相似(D5 筆記分頁):唯讀提名
        conn = db.connect(st.db_path)
        now = db.utcnow_iso()
        conn.execute(
            "INSERT INTO sources (type, platform, video_id, title, url_original,"
            " url_normalized, published_at, ingested_at, status)"
            " VALUES ('text','manual','t1','素材','manual:t1','manual:t1',?,?,'ready')",
            (now, now))
        stub = StubEmbedder()
        # StubEmbedder 的向量只看字串長度,所以「相似」= 等長、「不相似」=
        # 不等長。n1/n2 等長(應被提名),n3 明顯不等長(必須落在門檻外)——
        # 沒有 n3 的話「排除不相似的」這件事就是空過的斷言
        n1 = notes.save_note(conn, kind="skill", title="靜默失敗閘門",
                             content="排查順序是觸發→卡點→產出。",
                             application="應用。", source_ids=[1], embedder=stub)
        n2 = notes.save_note(conn, kind="skill", title="靜默失敗排查",
                             content="排查順序是觸發→卡點→產出。",
                             application="應用。", source_ids=[1], embedder=stub)
        n3 = notes.save_note(conn, kind="money", title="完全不相干的一筆",
                             content="這段內容的長度刻意與前兩筆差很多,"
                                     "所以它的向量落在門檻之外。",
                             application="應用。", source_ids=[1], embedder=stub)
        conn.close()
        r = client.get(f"/api/notes/{n1}/similar")
        check("similar 200", r.status_code == 200, r.text[:120])
        hits = r.json()["similar"]
        check("similar nominates the near-duplicate",
              any(h["note_id"] == n2 for h in hits), str([h["note_id"] for h in hits]))
        check("similar excludes itself",
              all(h["note_id"] != n1 for h in hits))
        check("similar excludes the far note",
              all(h["note_id"] != n3 for h in hits),
              str([h["note_id"] for h in hits]))
        check("similar carries distance",
              bool(hits) and "distance" in hits[0], str(hits[:1])[:100])
        r = client.get("/api/notes/999999/similar")
        check("similar on missing note -> 404", r.status_code == 404, r.text[:80])

    fastapi_app.dependency_overrides.clear()

# --- 錯誤翻譯:管線寫得再清楚,沒被翻譯到消費端就等於沒寫 ------------------
from app.errors import is_permanent, translate  # noqa: E402

for raw, want_cat in [
    ("本機影片需要 GROQ_API_KEY 進行轉錄:請在管理頁填入後重試", "missing_api_key"),
    ("Podcast 需要 GROQ_API_KEY 進行轉錄:請在管理頁填入後重試", "missing_api_key"),
    ("[local] duration_check failed for x.mp4: duration 20000s > limit 14400s",
     "too_long"),
    ("上傳的檔案已不存在(可能因服務重啟被清理),請重新上傳", "upload_gone"),
    ("published_at 需為 YYYY-MM-DD 或 ISO-8601", "bad_date"),
]:
    got = translate(raw)
    check(f"translate -> {want_cat}", got.category == want_cat,
          f"{got.category}: {got.message}")
check("missing key is permanent (retrying without the key is futile)",
      is_permanent("本機影片需要 GROQ_API_KEY 進行轉錄:請在管理頁填入後重試"))
check("no-audio is permanent", is_permanent("[local] probe failed: 這個檔案沒有音軌"))
check("upload_gone is permanent (the file is gone; retrying can't find it)",
      is_permanent("上傳的檔案已不存在(可能因服務重啟被清理),請重新上傳"))
# Threads 的 /share/ 連結實測一律讓雲端渲染吃 403;重試只會再撞一次
_jina403 = ("[web] jina failed for https://www.threads.com/share/BAZrIc2NKO/:"
            " 雲端渲染服務回應 HTTP 403")
check("jina 403 is translated (was falling through to 'unexpected error')",
      translate(_jina403).category == "render_blocked",
      f"{translate(_jina403).category}: {translate(_jina403).message}")
check("jina 403 tells the user to paste instead",
      translate(_jina403).action_kind == "paste")
check("jina 403 is permanent", is_permanent(_jina403))
check("a real transcription failure still retries",
      not is_permanent("transcribe upload failed: connection reset"))
# 每個 action_kind 在 PWA 都要有按鈕分支,否則卡片只剩文字、修復入口消失
_APP_JS = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(
    encoding="utf-8")
_kinds = {h.action_kind for _, _, h in __import__(
    "app.errors", fromlist=["_RULES"])._RULES} - {"none"}
for kind in sorted(_kinds):
    check(f"fixButton handles action_kind={kind}", f'"{kind}"' in _APP_JS
          or f"'{kind}'" in _APP_JS, kind)

# --- 存取日誌不得寫出 APP_TOKEN ---------------------------------------------
# 真正的驗證是部署後在 Pi 上打一次帶 token 的網址、再 grep docker log
# (設定類的東西「語法對」不等於「有生效」)。這裡只擋回歸:遮蔽規則本身。
import logging  # noqa: E402

from app.main import RedactQueryToken  # noqa: E402

_f = RedactQueryToken()
for raw, want_gone in [
    ('GET /api/videos/1/thumbnail?token=SECRETVALUE HTTP/1.1', "SECRETVALUE"),
    ('POST /api/ingest?token=SECRETVALUE HTTP/1.1', "SECRETVALUE"),
    ('GET /api/x?a=1&token=SECRETVALUE&b=2 HTTP/1.1', "SECRETVALUE"),
]:
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                            '%s - "%s" %d', ("1.2.3.4", raw, 200), None)
    _f.filter(rec)
    line = rec.getMessage()
    check(f"token redacted in: {raw[:28]}…",
          want_gone not in line and "REDACTED" in line, line[:70])
# 反向對照:沒有 token 的請求行不能被動到,否則日誌會失真
rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                        '%s - "%s" %d', ("1.2.3.4", "GET /api/notes HTTP/1.1", 200),
                        None)
_f.filter(rec)
check("non-token request lines are untouched",
      rec.getMessage() == '1.2.3.4 - "GET /api/notes HTTP/1.1" 200',
      rec.getMessage())

print()
if failures:
    print("FAILED:", failures)
    sys.exit(1)
print("ALL CHECKS PASSED")
