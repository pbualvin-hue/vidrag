# Checks that the cloud-render fallback retries the RESOLVED url, not the one
# the user pasted (2026-08-13: Threads /share/XXXX 302s to the permalink, and
# the renderer 403s the wrapper but reads the permalink fine), and that a
# redirect-derived url cannot leak credentials into logs or to the third party.
# Runs a real loopback HTTP server — the defect lives in how the layers hand a
# url to each other, which a stubbed fetch would not exercise.
# Run: .venv/Scripts/python -X utf8 scripts/verify_redirect_target.py
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from app.ingest import article

failures = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        failures.append(name)


BODY_JS_ONLY = b"<html><body><div id=root>Loading...</div></body></html>"
BODY_REAL = ("<html><body><article>" + ("real article body. " * 40)
             + "</article></body></html>").encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):                                   # noqa: N802
        if self.path.startswith("/share/"):
            self.send_response(302)
            self.send_header("Location", "/@user/post/ABC?xmt=tok")
            self.end_headers()
        elif self.path.startswith("/@user/post/"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(BODY_JS_ONLY)              # JS-only → extract 失敗
        elif self.path.startswith("/botwall/"):
            self.send_response(302)
            self.send_header("Location", "/blocked?sig=SECRET")
            self.end_headers()
        elif self.path.startswith("/blocked"):
            self.send_response(403)
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(BODY_REAL)

    def log_message(self, *a):                          # 靜音
        pass


srv = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"

# loopback 對 SSRF 守衛而言是私有位址;只中性化 IP 判定,scheme 檢查維持受測
article._ip_blocked = lambda ip: False

try:
    # --- extract 失敗(JS-only 頁):錯誤要帶著轉址後的最終網址 -----------
    try:
        article.fetch(f"{BASE}/share/XYZ")
        check("share link raises (JS-only page)", False, "no error")
    except article.AdapterError as exc:
        check("share link raises at extract stage", exc.stage == "extract",
              exc.stage)
        final = getattr(exc, "final_url", None)
        check("error carries the resolved permalink, not the wrapper",
              final is not None and "/@user/post/ABC" in final, str(final))

    # --- fetch 階段 403(bot wall):同樣要帶最終網址(稽核 M1) ------------
    try:
        article.fetch(f"{BASE}/botwall/1")
        check("bot wall raises", False, "no error")
    except article.AdapterError as exc:
        check("bot wall raises at fetch stage with 403",
              exc.stage == "fetch" and "403" in exc.original, exc.original)
        final = getattr(exc, "final_url", None)
        check("403 error also carries the resolved url",
              final is not None and "/blocked" in final, str(final))

    # --- 送給第三方之前必須剝掉憑證(稽核 M2) ---------------------------
    sent = {}

    def fake_stream(method, url, **kw):
        sent["url"] = url
        sent["headers"] = kw.get("headers") or {}
        raise httpx.ConnectError("stop here")

    real_stream = httpx.stream
    httpx.stream = fake_stream
    try:
        article.fetch_via_jina("https://u:p@example.com/a?token=abc")
    except Exception:                                   # noqa: BLE001
        pass
    finally:
        httpx.stream = real_stream
    check("credentials stripped before the url leaves the process",
          "u:p@" not in sent.get("url", ""), sent.get("url", ""))
    check("the page path still reaches the renderer",
          "example.com/a" in sent.get("url", ""), sent.get("url", ""))
    # 隔離實測(2026-08-13):同一網址、同一台機器,無 header→200、
    # 只加 X-Timeout→200、只加 Chrome UA→**403**。Jina 擋偽裝成瀏覽器的
    # 請求,而直連路徑又非要那個 UA 不可——兩邊共用一個常數就會壞掉
    check("no browser User-Agent is sent to the renderer",
          "User-Agent" not in sent.get("headers", {}),
          str(sent.get("headers", {}).get("User-Agent", "(無,正確)")))

    # --- 一般網址不受影響 -----------------------------------------------
    media = article.fetch(f"{BASE}/plain")
    check("a normal article still extracts", bool(media.transcript[0].text))
finally:
    srv.shutdown()

print()
if failures:
    print("FAILED:", failures)
    sys.exit(1)
print("ALL CHECKS PASSED")
