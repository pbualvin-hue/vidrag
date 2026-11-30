"""Error translation layer (CLAUDE.md rule 18 / UX.md 第五節).

Every user-facing error is classified into a category with a plain-language
description and a next action. The raw error string is stored only in
jobs.error for debugging — users never see a stack trace.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class HumanError:
    category: str
    message: str          # what happened, in plain language
    action: str           # what to press / do next
    # PWA hook — 每個值在 web/app.js 的 fixButton() 都必須有對應分支,
    # 沒有的話卡片只剩文字、按鈕靜默消失(2026-08-12 加 settings 時踩過)
    action_kind: str      # retry / cookie / settings / billing / remove /
    #                       update_ytdlp / paste / none


_RULES: list[tuple[str, re.Pattern, HumanError]] = [
    # Must precede ig_cookie_expired: a wall page is a content problem, not a
    # cookie problem. Retrying re-fetches the same wall, so it is permanent.
    ("login_wall",
     re.compile(r"疑似登入牆|無法從此網頁擷取正文內容|正文僅"),
     HumanError("login_wall", "這個頁面是動態載入(表單/商店頁)或需要登入,抓不到正文",
                "開啟該頁面全選複製內文,回研究庫貼上區以文字入庫", "paste")),
    # 雲端渲染被目標站擋下(實測:Threads 的 /share/ 短連結一律 403)。
    # 重試只會再撞一次同樣的 403,而且是打第三方服務,所以列為終局失敗;
    # 唯一有效的出路與 login_wall 相同——把內文貼進來
    ("render_blocked",
     # 只認 401/403(拒絕存取)。**不要寫成 `HTTP 4`**:那會把 429(rate limit)
     # 與 408 也判成永久失敗,而它們正是重試會成功的那一類,歸因也錯
     re.compile(r"雲端渲染服務回應 HTTP 40[13]|jina.*\b40[13]\b", re.I),
     HumanError("render_blocked", "這個頁面擋住了雲端渲染服務,抓不到內容",
                "開啟該頁面全選複製內文,回研究庫貼上區以文字入庫", "paste")),
    ("ig_cookie_expired",
     re.compile(r"login|cookie|authenticate|rate-?limit reached.*instagram|"
                r"requested content is not available", re.I),
     HumanError("ig_cookie_expired", "IG 需要重新登入才能讀取",
                "到管理頁更新 Instagram cookie", "cookie")),
    ("provider_quota",
     re.compile(r"rate.?limit|429|quota|too many requests", re.I),
     HumanError("provider_quota", "今日轉錄額度已滿,稍後會自動重試",
                "可改天再試,或等系統自動排程", "retry")),
    ("llm_billing",
     re.compile(r"billing|credit balance|payment|insufficient.*(funds|credit)|"
                r"purchase", re.I),
     HumanError("llm_billing", "AI 服務餘額不足",
                "前往 console.anthropic.com 或 console.groq.com 儲值", "billing")),
    # Tightened (小修 2026-07-17): the old broad "unavailable" would also
    # swallow transient "Service Unavailable" — now that this category is
    # permanent (no retry), markers must be definitively terminal.
    ("content_gone",
     # 裸數字限定在 HTTP 狀態語境(review S4):permanent 類別誤中
     # 內文碰巧出現的 404/410 代價太高
     re.compile(r"video unavailable|is private|no longer available|"
                r"has been (removed|deleted)|account.*terminated|video.*not exist|"
                r"http (error )?\s*4(04|10)\b|\b4(04|10) (not found|gone)\b",
                re.I),
     HumanError("content_gone", "這個內容已被下架、刪除或設為私人",
                "可將這筆記錄移除", "remove")),
    ("too_long",
     re.compile(r"duration.*>.*limit|too_long|duration_check", re.I),
     # 不寫死時數:上限是 MAX_VIDEO_DURATION_SECS,可調(2026-08-12 由 3 小時
     # 改為 4 小時),訊息若複述一個數字就會在下次調整時默默說謊
     HumanError("too_long", "影片長度超過設定上限,系統不收錄",
                "要收錄的話,到管理頁→進階設定→影片時長上限調高後重新收錄",
                "settings")),
    # 缺 API key 是設定問題,不是故障:必須指向「去哪裡補」而不是「重試」。
    # 2026-08-12 實測發現:管線本來就會拋「需要 GROQ_API_KEY…請在管理頁填入」
    # 這種完全可讀的訊息,但沒有規則命中,消費端一律顯示「處理時發生預期外的
    # 錯誤」——寫得再好的訊息沒被翻譯到就等於沒寫
    # 上傳的暫存檔沒了(服務重啟清掃、或重試耗盡後被回收):重試只會一直
    # 撞同一個不存在的檔,唯一的出路是使用者重新上傳
    ("upload_gone",
     re.compile(r"上傳的檔案已不存在"),
     HumanError("upload_gone", "上傳的檔案已被清理",
                "請重新上傳這支影片", "none")),
    # 日期格式錯誤是輸入問題,重試同一份 payload 必然同樣失敗
    ("bad_date",
     re.compile(r"published_at 需為|日期格式|不是合法的日期"),
     HumanError("bad_date", "內容日期的格式不正確",
                "重新上傳並填寫 YYYY-MM-DD 格式的日期", "none")),
    # 檔案本身沒有音軌是檔案的確定性性質,重試一百次結果一樣
    ("no_audio",
     re.compile(r"沒有音軌|no audio stream", re.I),
     HumanError("no_audio", "這個檔案沒有可轉錄的聲音",
                "確認檔案有音軌後重新上傳", "none")),
    ("missing_api_key",
     re.compile(r"需要 \w*_?API_KEY|尚未設定 \w*_?API_KEY|"
                r"(api[_ ]key).{0,20}(missing|not set|required)|"
                r"no api[_ ]key", re.I),
     HumanError("missing_api_key", "還沒設定轉錄/對話用的 API key",
                "到管理頁填入 API key 後重試這一筆", "settings")),
    ("network",
     re.compile(r"timed? ?out|connection|network|dns|unreachable|refused", re.I),
     HumanError("network", "網路連線不穩,抓取中斷",
                "稍後重試", "retry")),
    ("extractor_broken",
     re.compile(r"unable to extract|unsupported url|extractor|signature|"
                r"403: forbidden|http error 403", re.I),
     HumanError("extractor_broken", "平台改版導致抓取失敗",
                "到管理頁一鍵更新 yt-dlp 後重試", "update_ytdlp")),
]

_FALLBACK = HumanError(
    "unknown", "處理時發生預期外的錯誤", "重試一次;若持續失敗請看管理頁健康狀態", "retry"
)


def translate(raw_error: str) -> HumanError:
    """Map a raw provider/library error to a human-readable one."""
    for _, pattern, human in _RULES:
        if pattern.search(raw_error or ""):
            return human
    return _FALLBACK


# Retrying these cannot change the outcome — the page will still demand a
# login / the content is still gone. Burning max_retries just re-hits the
# remote site (content_gone added 小修 2026-07-17: 404/410 重試無意義).
# missing_api_key／too_long 同理:重試前必須有人去改設定,自動重試只是把
# max_retries 燒光,然後使用者拿到一個更沒資訊的最終失敗(2026-08-12)
_PERMANENT_CATEGORIES = frozenset({"login_wall", "content_gone",
                                   "missing_api_key", "too_long", "no_audio",
                                   "upload_gone", "bad_date", "render_blocked"})


def is_permanent(raw_error: str) -> bool:
    """True when a retry is futile, so the worker should fail the job at once."""
    return translate(raw_error).category in _PERMANENT_CATEGORIES
