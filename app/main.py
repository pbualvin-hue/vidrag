"""FastAPI entry point: API + PWA static shell + in-process worker/backup.

Run: uvicorn app.main:app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from . import db
from .api import (routes_admin, routes_chat, routes_collections,
                  routes_ingest, routes_mcp, routes_notes)
from .backup import BackupScheduler
from .config import load_settings
from .worker import Worker

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")

# APP_TOKEN 會出現在網址參數裡,因為有兩個客戶端沒辦法送 header:PWA 的
# 縮圖 <img> 標籤,以及 iOS 捷徑(產生的網址就是 /api/ingest?token=…)。
# uvicorn 的存取日誌記整條請求行 → token 明文落到 docker log 且永不輪替
# (2026-08-12 在 Pi 上實測到 82 行)。這裡不動請求處理(動了會弄壞捷徑),
# 只在寫入日誌的最後一刻遮蔽。
_TOKEN_IN_QUERY = re.compile(r"([?&](?:token|app_token)=)[^&\s\"]+", re.I)


class RedactQueryToken(logging.Filter):
    """把存取日誌裡的 ?token=… 換成 ?token=REDACTED。

    uvicorn.access 用 %s 參數化記錄,請求路徑在 args 裡而不是在訊息字串裡,
    所以要改 args;另外仍處理已格式化的 msg,避免其他 logger 漏網。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        def scrub(v):
            return _TOKEN_IN_QUERY.sub(r"\1REDACTED", v) if isinstance(v, str) else v

        # dict 與 tuple 要分開處理:logging 允許 %(name)s 形式的 args,
        # 把 dict 包成 (dict,) 會讓 getMessage() 炸 "format requires a mapping"
        # ——而這個 filter 掛在 uvicorn 廣域 logger 上,第三方送 dict 就會壞
        if isinstance(record.args, dict):
            record.args = {k: scrub(v) for k, v in record.args.items()}
        elif record.args:
            record.args = tuple(scrub(a) for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _TOKEN_IN_QUERY.sub(r"\1REDACTED", record.msg)
        return True


for _name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
    logging.getLogger(_name).addFilter(RedactQueryToken())

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class NoCacheStatic(StaticFiles):
    """Serve the PWA shell with `Cache-Control: no-cache` so every load
    revalidates against the ETag. Without it, Starlette sends only ETag +
    Last-Modified; browsers then apply *heuristic* caching and keep serving a
    stale app.js after a deploy — which silently drops new API fields the old
    JS never reads (the gap-3 「這則回答的依據」 panel was invisible for exactly
    this reason). Revalidation is cheap: unchanged assets return 304."""

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings(require_keys=False)
    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    conn.close()
    app.state.worker = Worker(settings)
    app.state.worker.start()
    app.state.backup_scheduler = BackupScheduler(settings)
    app.state.backup_scheduler.start()
    yield
    app.state.worker.stop()
    app.state.backup_scheduler.stop()


app = FastAPI(title="vidrag", lifespan=lifespan)
app.include_router(routes_admin.setup_router, prefix="/api")
app.include_router(routes_ingest.router, prefix="/api")
app.include_router(routes_chat.router, prefix="/api")
app.include_router(routes_admin.router, prefix="/api")
app.include_router(routes_mcp.router, prefix="/api")
app.include_router(routes_notes.router, prefix="/api")
app.include_router(routes_collections.router, prefix="/api")
app.mount("/", NoCacheStatic(directory=WEB_DIR, html=True), name="web")
