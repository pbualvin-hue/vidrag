"""Seeded local preview server for looking at the PWA (frontend-loop L1).

Serves the real app against a THROWAWAY data dir seeded with fixtures that
cover the states worth looking at (here: every lifecycle value plus unset), on
its own port, with no APP_TOKEN — so the token wall never appears and no real
secret is involved. Nothing here touches data/.

    .venv/Scripts/python -X utf8 scripts/preview_ui.py [--port 8090]

Scope: LOOKING AT SCREENS only. The seeded notes/sources have no embeddings
(no ensure_embedding_model, no note_vectors), so anything that reaches the
embedder — chat, search, ingesting text — will try to download the real
fastembed model. Verify those paths with scripts/verify_*.py, not here.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SOURCES = [
    ("陽台的雨量計", "video", "youtube", "toolbox", "示範如何讀取刻度。"),
    ("校正量杯", "video", "youtube", "practiced", "記下量杯零點。"),
    ("本週量測流程", "article", "web", "pending", "練習使用相同單位。"),
    ("example-project/DECISIONS.md", "text", "manual", "practiced", None),
    ("刻度示範短片", "video", "tiktok", None, None),
    ("雨量計圖解", "image", "instagram", None, None),
]

NOTES = [
    ("skill", "讀刻度", "與水面平視讀取刻度。", "pending"),
    ("rule", "固定量測單位", "用毫米記錄雨量。", "toolbox"),
    ("insight", "量杯歸零", "先檢查量杯零點。", "practiced"),
    ("money", "添購量杯", "比較量杯價格。", None),
]


def seed(data_dir: Path) -> None:
    from app import db

    conn = db.connect(data_dir / "vidrag.db")
    db.init_schema(conn)
    now = db.utcnow_iso()
    for i, (title, typ, platform, life, summary) in enumerate(SOURCES, start=1):
        url = f"manual:txt_preview{i}" if platform == "manual" \
            else f"https://example.com/{platform}/{i}"
        conn.execute(
            "INSERT INTO sources (type, platform, video_id, title, display_title,"
            " url_original, url_normalized, published_at, ingested_at, status,"
            " summary, lifecycle) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (typ, platform, f"prev{i}", title, title,
             r"C:\path\to\example-project\DECISIONS.md"
             if platform == "manual" else url,
             url, now, now, "enriched" if summary else "ready", summary, life),
        )
    for kind, title, content, life in NOTES:
        conn.execute(
            "INSERT INTO notes (kind, title, content, application, source_ids,"
            " status, created_at, decided_at, lifecycle)"
            " VALUES (?,?,?,?,?,'kept',?,?,?)",
            (kind, title, content, "適用情境:預覽用假資料。", json.dumps([1]),
             now, now, life),
        )
    # A merge in every state the notes area has to render (D4 #4): the surviving
    # note with its "整合自 N 筆" badge, plus the demoted originals behind the
    # toggle. Written directly — merge_notes() would need a real embedder.
    cur = conn.execute(
        "INSERT INTO notes (kind, title, content, application, source_ids,"
        " status, created_at, decided_at, lifecycle)"
        " VALUES ('skill',?,?,?,?,'kept',?,?,'practiced')",
        ("雨量計讀數（整合版）",
         "先校正零點，再讀取水面刻度。",
         "量測雨量時使用。", json.dumps([1, 2, 3]), now, now))
    merged_id = cur.lastrowid
    for title, content in [
        ("檢查量杯零點", "放平量杯。"),
        ("讀取水面刻度", "平視水面後記錄。"),
    ]:
        conn.execute(
            "INSERT INTO notes (kind, title, content, application, source_ids,"
            " status, created_at, decided_at, merged_into)"
            " VALUES ('skill',?,?,?,?,'superseded',?,?,?)",
            (title, content, "原始應用敘述。", json.dumps([1]), now, now,
             merged_id))
    conn.commit()
    conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    args = ap.parse_args()

    data_dir = Path(tempfile.mkdtemp(prefix="vidrag_preview_"))
    # Generated per run, never written to a file and never committed — a token
    # literal in the repo would be a 四區 violation even for a dev script.
    # APP_TOKEN must be non-empty or the app shows the first-run wizard instead
    # of the screens we came to look at (setup/status keys `needs_setup` off
    # app_token). The API keys are obvious placeholders present for the same
    # reason, and they also mask any real key in the developer's shell.
    # BACKUP_REMOTE is cleared explicitly: the scheduler starts in lifespan and
    # a fresh db is immediately "backup due" — today the missing rclone.conf
    # happens to stop it, which is too indirect to rely on.
    preview_token = secrets.token_urlsafe(8)
    os.environ.update({
        "VIDRAG_DATA_DIR": str(data_dir), "APP_TOKEN": preview_token,
        "MCP_TOKEN": "", "BACKUP_REMOTE": "",
        "GROQ_API_KEY": "preview-placeholder-not-a-key",
        "ANTHROPIC_API_KEY": "preview-placeholder-not-a-key",
    })
    # app.config freezes DATA_DIR at import time, so serving the REAL data/
    # only takes someone hoisting an `app.config` import above this line —
    # silently, with a known token on an open port. Fail loudly instead.
    from app import config as _config
    if _config.DATA_DIR != data_dir:
        raise SystemExit(
            f"app.config already bound to {_config.DATA_DIR} — refusing to "
            "serve real data from the preview server")
    seed(data_dir)
    # Via logging, not print: the preview log reader only captures the logging
    # stream, and the per-run token has to be findable there to be usable.
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("preview").warning(
        "preview ready: http://127.0.0.1:%s/  APP_TOKEN=%s  data_dir=%s",
        args.port, preview_token, data_dir)

    import uvicorn
    try:
        uvicorn.run("app.main:app", host="127.0.0.1", port=args.port,
                    log_level="warning")
    finally:   # Ctrl-C lands here too — don't leave a db in %TEMP% per run.
        shutil.rmtree(data_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
