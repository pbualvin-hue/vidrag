"""Synchronous ingest pipeline: URL -> transcript -> chunks -> vectors -> db.

Used by the Phase 1 CLI directly and by the Phase 3 background worker.
Audio files are temporary: deleted after transcription or on failure
(CLAUDE.md rule 17). Duplicate shares return instantly without re-fetching
(rule 11).
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .. import db
from ..config import Settings
from ..errors import is_permanent
from ..textnorm import s2twp
from ..rag.chunker import chunk_transcript
from ..rag.embedder import Embedder, vector_to_blob
from . import article, dispatcher
from .base import AdapterError, TranscriptSegment, VideoTooLongError
from .normalize import classify
from .transcribe import has_audio_stream, probe_duration, transcribe

logger = logging.getLogger(__name__)

# Groq whisper-large-v3 list price per hour of audio; free tier bills $0
# but we record the reference cost for /stats transparency.
GROQ_WHISPER_USD_PER_HOUR = 0.111


@dataclass(frozen=True)
class IngestOutcome:
    source_id: int
    status: str            # ready / duplicate
    chunk_count: int = 0


def resolve_embedding_model(conn: sqlite3.Connection, settings: Settings) -> str:
    """meta-recorded model wins over config default (rule 14); an explicit
    EMBEDDING_MODEL override that mismatches meta will refuse startup in
    ensure_embedding_model."""
    return db.get_meta(conn, "embedding_model") or settings.embedding_model


def _finalize_display_title(conn, settings, source_id) -> None:
    """Best-effort AI topic name for the library card. The source is already
    ready — a naming failure must never fail the ingest; the startup backfill
    retries anything left unnamed."""
    try:
        from ..rag.summarize import generate_display_title
        generate_display_title(conn, settings, source_id)
    except Exception as exc:  # noqa: BLE001 — cosmetic, never fatal
        logger.warning("display-title failed for source %s: %s", source_id, exc)


def _write_chunks(
    conn: sqlite3.Connection,
    source_id: int,
    title: str,
    embedder: Embedder,
    chunks: list,
    modality: str,
    out_ids: list[int],
) -> int:
    """Embed `chunks` and store them together with their vectors.

    Appends each chunk id to `out_ids` **as it is written**, and returns how
    many were written. The out-param is not style — it is the whole point: if
    the loop dies partway (disk full, busy timeout, vec0 refusing a row), the
    caller still needs the ids of the rows that did land, because
    _mark_source_failed purges those vectors explicitly. Returning a list at
    the end would hand back nothing on exactly the failure it exists for.

    Embedding input is prefixed with the source title (CLAUDE.md 切塊規格);
    the stored `text` stays the bare chunk body.
    """
    vectors = embedder.embed_chunks(title, [c.text for c in chunks])
    # strict:少回幾個向量就炸,不要靜默只寫前幾塊(不靜默失敗)
    for chunk, vec in zip(chunks, vectors, strict=True):
        cur = conn.execute(
            "INSERT INTO chunks (source_id, modality, text, start_sec, end_sec)"
            " VALUES (?, ?, ?, ?, ?)",
            (source_id, modality, chunk.text, chunk.start_sec, chunk.end_sec),
        )
        conn.execute(
            "INSERT INTO chunk_vectors (chunk_id, embedding) VALUES (?, ?)",
            (cur.lastrowid, vector_to_blob(vec)),
        )
        out_ids.append(cur.lastrowid)
    return len(chunks)


def _mark_source_failed(conn: sqlite3.Connection, source_id: int,
                        chunk_ids: list[int], exc: BaseException | None = None) -> None:
    """Roll back the in-flight work and leave the source visibly failed.

    The explicit vector purge is the reason this is a function and not two
    lines inline: vec0 tables may survive the host rollback, and a reused
    chunk rowid would then collide with a stale vector.

    `exc` gets the source id stamped on it so the worker can link the job to
    the row it created. Without that link the failure reason is unreachable:
    jobs.source_id was only written on success, so /api/videos could not find
    the job that explains a failed source and fell back to "unexpected error"
    for every one of them (2026-08-13 inventory: 53 of 55 failed jobs).
    """
    if exc is not None:
        with suppress(AttributeError):
            exc.vidrag_source_id = source_id
    conn.rollback()
    if chunk_ids:
        placeholders = ",".join("?" * len(chunk_ids))
        conn.execute(
            f"DELETE FROM chunk_vectors WHERE chunk_id IN ({placeholders})"
            " AND chunk_id NOT IN (SELECT chunk_id FROM chunks)",
            chunk_ids,
        )
    conn.execute(
        "UPDATE sources SET status = 'failed' WHERE source_id = ?", (source_id,)
    )
    conn.commit()


def _transcribe_and_bill(
    conn: sqlite3.Connection,
    media_path,
    workdir,
    settings: Settings,
    empty_msg: str,
):
    """Transcribe, record the cost immediately, and refuse an empty result.

    Accounting is committed before anything downstream can fail: the Groq cost
    is real the moment transcription returns, so a later chunk/embed failure
    must not be able to roll it back (成本守則). `empty_msg` is the caller's
    wording for "nothing was said" — a podcast episode and an uploaded movie
    deserve different sentences.
    """
    result = transcribe(media_path, workdir, settings.groq_api_key,
                        vocab_path=settings.vocabulary_path)
    conn.execute(
        "INSERT INTO api_usage (ts, provider, model, cost_usd)"
        " VALUES (?, 'groq', 'whisper-large-v3', ?)",
        (db.utcnow_iso(),
         result.audio_duration_secs / 3600 * GROQ_WHISPER_USD_PER_HOUR),
    )
    conn.commit()
    if not result.segments:
        raise RuntimeError(empty_msg)
    return result


def ingest_url(
    url: str,
    settings: Settings,
    conn: sqlite3.Connection,
    embedder: Embedder | None = None,
) -> IngestOutcome:
    norm = classify(url)
    is_article = norm.platform == "web"

    existing = conn.execute(
        "SELECT source_id, status FROM sources WHERE platform = ? AND video_id = ?",
        (norm.platform, norm.video_id),
    ).fetchone()
    if existing and existing["status"] != "failed":
        logger.info("duplicate share: source_id=%s", existing["source_id"])
        return IngestOutcome(existing["source_id"], "duplicate")
    if existing:
        # A failed record must not block a retry (dedup is for content,
        # not for failures); purge it and ingest fresh.
        logger.info("re-ingesting failed source_id=%s", existing["source_id"])
        db.delete_source(conn, existing["source_id"])

    # Embedder is created only after the dedup check so duplicates return
    # instantly without touching the (potentially cold) model cache.
    if embedder is None:
        embedder = Embedder(resolve_embedding_model(conn, settings))
    db.ensure_embedding_model(conn, embedder.model_name, embedder.dim)

    src_type = "article" if is_article else "video"
    cur = conn.execute(
        "INSERT INTO sources (type, platform, video_id, url_original,"
        " url_normalized, ingested_at, status)"
        " VALUES (?, ?, ?, ?, ?, ?, 'processing')",
        (src_type, norm.platform, norm.video_id, url, norm.canonical_url,
         db.utcnow_iso()),
    )
    source_id = cur.lastrowid
    conn.commit()

    modality = "article" if is_article else "audio"
    # Filesystem-safe workdir key (article ids contain slashes).
    safe_key = norm.video_id.replace("/", "_").replace(":", "_")
    workdir = settings.data_dir / "tmp" / f"{norm.platform}_{safe_key}"
    inserted_vector_ids: list[int] = []
    try:
        if is_article:
            try:
                media = article.fetch(norm.canonical_url)
            except article.AdapterError as exc:
                # Cloud-render retry (rule 2 amendment, user-toggled) for:
                # (a) extract-stage: JS-only pages leave no server-side body;
                # (b) fetch-stage HTTP 403: bot walls that reject our client
                #     but serve a real browser (小修 2026-07-17,實例
                #     sounds.spriters-resource.com)。SSRF/dns/scheme stages
                #     never reach here with these markers.
                retryable = exc.stage == "extract" or (
                    exc.stage == "fetch" and "HTTP 403" in exc.original)
                if settings.jina_fallback and retryable:
                    # 用轉址解析後的最終網址,不是使用者貼進來的那一個:
                    # 分享短連結(Threads /share/XXXX)對雲端渲染一律 403,
                    # 但它 302 指向的永久連結可以正常渲染(實測 2026-08-13)
                    target = getattr(exc, "final_url", None) or norm.canonical_url
                    # log 不帶 query:轉址推導出來的網址可能夾帶簽章或 token
                    # (presigned URL、SSO handoff),而容器日誌是留存的
                    _p = urlsplit(target)
                    logger.info("article %s failed; retrying via jina: %s://%s%s",
                                exc.stage, _p.scheme, _p.hostname or "", _p.path)
                    media = article.fetch_via_jina(target)
                else:
                    raise
        else:
            media = dispatcher.fetch(
                norm, workdir, settings.max_video_duration_secs
            )
        title = s2twp.convert(media.metadata.title)

        if media.has_images:
            # IG image/carousel post (rule 1: type=image). No audio/transcript
            # path applies — caption + vision produce the chunks.
            n = _ingest_image_post(conn, settings, embedder, source_id,
                                   title, media, workdir, inserted_vector_ids)
            conn.execute(
                "UPDATE sources SET type = 'image', title = ?,"
                " published_at = ?, status = 'ready' WHERE source_id = ?",
                (title, media.metadata.published_at, source_id),
            )
            conn.commit()
            _finalize_display_title(conn, settings, source_id)
            logger.info("image source %s ready: %d chunks", source_id, n)
            return IngestOutcome(source_id, "ready", n)

        if media.audio_path and not has_audio_stream(media.audio_path):
            # Silent video (no audio stream, e.g. an IG slideshow reel): rule 3
            # says on-screen content ⇒ vision. Read the local file's frames
            # directly instead of hard-failing the audio preprocess.
            n = _ingest_silent_video(conn, settings, embedder, source_id,
                                     title, media, workdir, inserted_vector_ids)
            conn.execute(
                "UPDATE sources SET title = ?, published_at = ?,"
                " duration_secs = ?, status = 'ready' WHERE source_id = ?",
                (title, media.metadata.published_at,
                 media.metadata.duration_secs, source_id),
            )
            conn.commit()
            _finalize_display_title(conn, settings, source_id)
            logger.info("silent-video source %s ready: %d visual chunks",
                        source_id, n)
            return IngestOutcome(source_id, "ready", n)

        if media.has_transcript:
            # Official captions and article text bypass transcribe.py, which
            # is where s2twp normally runs — convert here so simplified-Chinese
            # captions/articles still land as Taiwan Traditional (rule 3).
            segments = [
                TranscriptSegment(text=s2twp.convert(seg.text),
                                  start_sec=seg.start_sec, end_sec=seg.end_sec)
                for seg in media.transcript
            ]
        else:
            if not settings.groq_api_key:
                raise RuntimeError(
                    "此影片沒有官方字幕,需要 GROQ_API_KEY 進行轉錄:"
                    "請在 data/.env 填入後重試"
                )
            segments = _transcribe_and_bill(
                conn, media.audio_path, workdir, settings,
                "轉錄結果為空:影片可能沒有可辨識的語音內容",
            ).segments

        # 官方字幕那條分支沒有經過 _transcribe_and_bill,仍要自己擋空
        if not segments:
            raise RuntimeError("轉錄結果為空:影片可能沒有可辨識的語音內容")

        chunks = chunk_transcript(segments)
        _write_chunks(conn, source_id, title, embedder, chunks, modality,
                      inserted_vector_ids)
        conn.execute(
            "UPDATE sources SET title = ?, published_at = ?, duration_secs = ?,"
            " status = 'ready' WHERE source_id = ?",
            (title, media.metadata.published_at, media.metadata.duration_secs,
             source_id),
        )
        conn.commit()

        _finalize_display_title(conn, settings, source_id)

        # Cosmetic cover thumbnail for the library card (best-effort).
        if not is_article and media.metadata.thumbnail_url:
            from ..thumbnails import download_thumbnail
            download_thumbnail(settings, source_id, media.metadata.thumbnail_url)

        # Vision is supplementary (補充制): a hollow transcript means the
        # content is on-screen, not spoken. Add visual chunks alongside the
        # audio ones. Failure here must not fail the (already-ready) source.
        if not is_article and not media.has_transcript:
            try:
                _maybe_run_vision(
                    conn, settings, embedder, source_id, norm, title,
                    segments, media.metadata.duration_secs, workdir,
                )
            except Exception as exc:  # noqa: BLE001 — supplementary, never fatal
                logger.warning("vision pass failed for source %s: %s",
                               source_id, exc)

        logger.info("source %s ready: %d chunks", source_id, len(chunks))
        return IngestOutcome(source_id, "ready", len(chunks))
    except Exception as exc:
        _mark_source_failed(conn, source_id, inserted_vector_ids, exc)
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# Hard cap on a manual paste. Enforced at the API boundary too; this copy
# keeps the invariant local so no future enqueue path can bypass it.
MAX_TEXT_CHARS = 100_000
MAX_TITLE_CHARS = 200
MAX_ORIGIN_CHARS = 500

# Active-content schemes only. A whitelist was wrong here: an origin is a
# free-form provenance label ("conversation:示範專案設計討論"), not a URL
# to visit, so unknown prefixes must pass while script-bearing ones must not.
_ORIGIN_BLOCKED_SCHEMES = frozenset(
    ("javascript", "data", "vbscript", "blob", "filesystem", "about"))


def clean_origin(origin: str) -> str:
    """Validate a provenance label for a text source (local doc path or URL).

    What this guarantees: the returned label is single-line printable text
    carrying no active-content scheme, safe to render **as escaped text**.
    What it does NOT guarantee: link safety. Nothing may ever put this value
    in an href or fetch it — it is caller-supplied provenance, not a vetted
    URL (the PWA prints it via esc(), and there is no fetch anywhere).

    Raises ValueError when invalid.
    """
    label = " ".join(origin.split())
    # Drop C0/C1 controls and bidi overrides: they survive whitespace folding
    # and would let a label lie about what it says (review 2026-08-06 M2).
    label = "".join(ch for ch in label if ch.isprintable())
    if not label:
        raise ValueError("origin 不可為空白")
    if len(label) > MAX_ORIGIN_CHARS:
        raise ValueError(f"origin 超過 {MAX_ORIGIN_CHARS} 字上限")
    # Judge the scheme on the whitespace-stripped form: browsers ignore blanks
    # inside a scheme, so "java script:" must be read as "javascript:".
    compact = re.sub(r"\s+", "", label).lower()
    if compact.split(":", 1)[0] in _ORIGIN_BLOCKED_SCHEMES:
        raise ValueError(f"origin 不接受 {compact.split(':', 1)[0]}: 這類可執行內容的 scheme")
    return label


def clean_published_at(value: str) -> str:
    """Normalize a caller-supplied document date to UTC ISO-8601 (rule 5).

    Accepts `YYYY-MM-DD` or a full ISO-8601 timestamp (an offset is converted,
    not truncated). Anything outside [2000-01-01, tomorrow] is rejected: rule
    13 quotes this value in every citation, so a bogus date must fail loudly
    instead of silently misleading.
    """
    raw = value.strip()
    if not raw:
        raise ValueError("published_at 不可為空白")
    try:
        if len(raw) == 10:
            dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(
                tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(
            f"published_at 需為 YYYY-MM-DD 或 ISO-8601,收到 {raw!r}") from exc
    if dt > datetime.now(timezone.utc) + timedelta(days=1):
        raise ValueError(f"published_at 不可是未來日期:{raw}")
    if dt < datetime(2000, 1, 1, tzinfo=timezone.utc):
        raise ValueError(f"published_at 早於 2000-01-01,不像真實文件日期:{raw}")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def text_content_id(body: str) -> str:
    """Stable dedup id for manually pasted text (rule 11 analog: no URL to
    normalize, so the id is a content hash). Callers must pass the body
    AFTER s2twp conversion so 簡/繁 variants of the same text dedup."""
    return "txt_" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def ingest_text(
    text: str,
    settings: Settings,
    conn: sqlite3.Connection,
    embedder: Embedder | None = None,
    title: str | None = None,
    origin: str | None = None,
    published_at: str | None = None,
) -> IngestOutcome:
    """Manual text ingest (rule 1 手動文字, 2026-07-13): content pasted into
    the PWA that has no URL — creator DMs, Threads posts, etc. Mirrors the
    article path: one whole-document segment, modality='article', no
    timeline. `title` is the optional user-supplied title; when absent the
    first line stands in until the AI display title lands.

    `origin` and `published_at` serve the MCP add_source path (2026-08-06):
    an archived external document (a project DECISIONS.md, a chat conclusion)
    knows where it came from and when it was written, and rule 13 citations
    are only honest if both are stored instead of being flattened to "now".
    """
    body = s2twp.convert(text.strip())
    if not body:
        raise ValueError("文字內容為空")
    if len(body) > MAX_TEXT_CHARS:
        raise ValueError(f"文字超過 {MAX_TEXT_CHARS:,} 字上限")
    # Validate metadata before touching the db so bad input can never leave a
    # half-created source behind.
    origin_label = clean_origin(origin) if origin else None
    dated_at = clean_published_at(published_at) if published_at else None
    content_id = text_content_id(body)

    existing = conn.execute(
        "SELECT source_id, status FROM sources WHERE platform = 'manual'"
        " AND video_id = ?", (content_id,),
    ).fetchone()
    if existing and existing["status"] != "failed":
        logger.info("duplicate text paste: source_id=%s", existing["source_id"])
        return IngestOutcome(existing["source_id"], "duplicate")
    if existing:
        logger.info("re-ingesting failed source_id=%s", existing["source_id"])
        db.delete_source(conn, existing["source_id"])

    if embedder is None:
        embedder = Embedder(resolve_embedding_model(conn, settings))
    db.ensure_embedding_model(conn, embedder.model_name, embedder.dim)

    # Collapse the title to one line: it is echoed into the MCP tools' output
    # as a structure line ("source_id=…|title|platform…"), and an embedded
    # newline would forge a whole extra row there (audit 2026-08-06 M3).
    src_title = " ".join(s2twp.convert(title).split())[:MAX_TITLE_CHARS] \
        if title and title.strip() else body.splitlines()[0].strip()[:80]
    # Pasted text has no native publish date; the paste moment is the best
    # available anchor for rule-13 citations (noted as such in the UI). An
    # archived document overrides it with its own date via `published_at`.
    now = db.utcnow_iso()
    synthetic_url = f"manual:{content_id}"
    # url_normalized stays the synthetic id (dedup + "no external link" UI
    # branch depend on it); the provenance label rides url_original.
    cur = conn.execute(
        "INSERT INTO sources (type, platform, video_id, title, url_original,"
        " url_normalized, published_at, ingested_at, status)"
        " VALUES ('text', 'manual', ?, ?, ?, ?, ?, ?, 'processing')",
        (content_id, src_title, origin_label or synthetic_url,
         synthetic_url, dated_at or now, now),
    )
    source_id = cur.lastrowid
    conn.commit()

    inserted_vector_ids: list[int] = []
    try:
        segment = TranscriptSegment(text=body, start_sec=0.0, end_sec=0.0)
        chunks = chunk_transcript([segment])
        if not chunks:
            raise RuntimeError("文字內容切塊後為空")
        _write_chunks(conn, source_id, src_title, embedder, chunks,
                      "article", inserted_vector_ids)
        conn.execute(
            "UPDATE sources SET status = 'ready' WHERE source_id = ?",
            (source_id,),
        )
        conn.commit()

        _finalize_display_title(conn, settings, source_id)

        logger.info("text source %s ready: %d chunks", source_id, len(chunks))
        return IngestOutcome(source_id, "ready", len(chunks))
    except Exception as exc:
        _mark_source_failed(conn, source_id, inserted_vector_ids, exc)
        raise


def ingest_podcast(
    episode: dict,
    settings: Settings,
    conn: sqlite3.Connection,
    embedder: Embedder | None = None,
) -> IngestOutcome:
    """Podcast 單集入庫(rule 1 新型態 podcast, 2026-07-17):下載 enclosure
    音訊 → 既有 Groq 轉錄管線 → chunks。episode 來自 podcast.fetch_feed 的
    集數 dict(guid/title/audio_url/link/published_at/duration_secs)+
    feed_title。"""
    from . import podcast

    content_id = podcast.episode_id(episode["guid"])
    existing = conn.execute(
        "SELECT source_id, status FROM sources WHERE platform = 'podcast'"
        " AND video_id = ?", (content_id,),
    ).fetchone()
    if existing and existing["status"] != "failed":
        logger.info("duplicate episode: source_id=%s", existing["source_id"])
        return IngestOutcome(existing["source_id"], "duplicate")
    if existing:
        db.delete_source(conn, existing["source_id"])

    if embedder is None:
        embedder = Embedder(resolve_embedding_model(conn, settings))
    db.ensure_embedding_model(conn, embedder.model_name, embedder.dim)

    title = s2twp.convert(
        f"{episode.get('feed_title', '')}:{episode['title']}".strip(":"))[:120]
    # 開原片連結:優先集數網頁,沒有就音訊檔本身(仍是可開的 URL)
    canonical = episode.get("link") or episode["audio_url"]
    cur = conn.execute(
        "INSERT INTO sources (type, platform, video_id, title, url_original,"
        " url_normalized, published_at, duration_secs, ingested_at, status)"
        " VALUES ('podcast', 'podcast', ?, ?, ?, ?, ?, ?, ?, 'processing')",
        (content_id, title, episode["audio_url"], canonical,
         episode.get("published_at"), episode.get("duration_secs"),
         db.utcnow_iso()),
    )
    source_id = cur.lastrowid
    conn.commit()

    workdir = settings.data_dir / "tmp" / f"podcast_{content_id}"
    inserted_vector_ids: list[int] = []
    try:
        audio_path = podcast.download_episode(
            episode["audio_url"], workdir,
            settings.max_video_duration_secs,
            episode.get("duration_secs"),
        )
        if not settings.groq_api_key:
            raise RuntimeError(
                "Podcast 需要 GROQ_API_KEY 進行轉錄:請在管理頁填入後重試")
        result = _transcribe_and_bill(
            conn, audio_path, workdir, settings,
            "轉錄結果為空:這集可能沒有可辨識的語音內容",
        )
        chunks = chunk_transcript(result.segments)
        _write_chunks(conn, source_id, title, embedder, chunks, "audio",
                      inserted_vector_ids)
        conn.execute(
            "UPDATE sources SET duration_secs = COALESCE(duration_secs, ?),"
            " status = 'ready' WHERE source_id = ?",
            (int(result.audio_duration_secs), source_id),
        )
        conn.commit()

        _finalize_display_title(conn, settings, source_id)
        logger.info("podcast source %s ready: %d chunks", source_id, len(chunks))
        return IngestOutcome(source_id, "ready", len(chunks))
    except Exception as exc:
        _mark_source_failed(conn, source_id, inserted_vector_ids, exc)
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def local_file_id(path: Path) -> str:
    """Dedup key for an uploaded file: a hash of its bytes, not its name.

    Re-uploading the same movie under a different filename must resolve to the
    existing source (rule 11 去重), and a local file has no platform-native
    video_id to key on. Streamed in blocks — a 3-hour MP4 is gigabytes and
    must never be read into memory on a 4 GB Pi.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()[:32]


def ingest_local_file(
    file_path: str,
    filename: str,
    settings: Settings,
    conn: sqlite3.Connection,
    embedder: Embedder | None = None,
    title: str | None = None,
    published_at: str | None = None,
) -> IngestOutcome:
    """本機影片檔入庫(rule 1 新型態 local, 2026-08-12)。

    `file_path` 是已經上傳落地的暫存檔;轉錄走與 podcast 完全相同的既有管線
    (降 16kHz 單聲道 → 超過 Groq 25MB 自動切段 → 幻覺過濾 → s2twp),
    差別只在來源是本機檔而不是下載回來的。`filename` 是使用者原本的檔名,
    當作溯源標籤;`published_at` 是選填的內容日期——投資類內容的引用必須
    帶日期(rule 13),而本機檔沒有平台發布日可抓,只能由使用者告訴我們。
    轉錄結束或失敗都刪除暫存檔(rule 17)。
    """
    path = Path(file_path)
    if not path.exists():
        raise RuntimeError(
            "上傳的檔案已不存在(可能因服務重啟被清理),請重新上傳")

    src_title = " ".join(s2twp.convert(title).split())[:MAX_TITLE_CHARS] \
        if title and title.strip() else s2twp.convert(filename)[:MAX_TITLE_CHARS]
    try:
        # 日期解析放在 try 內:它會拋 ValueError,擺在外面的話終局失敗判定
        # 管不到它,壞日期就變成「留著 8 GB 檔案重試三次,每次死在同一行」
        dated_at = clean_published_at(published_at) if published_at else None
        # 時長與音軌都在動資料庫之前驗完:失敗時不留半成品 source,
        # 而且使用者立刻知道是「太長」還是「沒有聲音」而不是通用錯誤
        duration = probe_duration(path)
        if duration > settings.max_video_duration_secs:
            raise VideoTooLongError(
                "local", filename, "duration_check",
                f"duration {int(duration)}s > limit "
                f"{settings.max_video_duration_secs}s")
        if not has_audio_stream(path):
            raise AdapterError("local", filename, "probe",
                               "這個檔案沒有音軌,無法轉錄")

        content_id = local_file_id(path)
        existing = conn.execute(
            "SELECT source_id, status FROM sources WHERE platform = 'local'"
            " AND video_id = ?", (content_id,),
        ).fetchone()
        if existing and existing["status"] != "failed":
            # 內容已經在庫裡,這份位元組沒有任何用途(rule 17)。漏了這行的話
            # 「以為失敗而重傳三次」= 三份 6 GB 常駐 SD 卡,而 .db 與備份
            # 都在同一張卡上(稽核 2026-08-12 抓到)
            path.unlink(missing_ok=True)
            logger.info("duplicate local file: source_id=%s", existing["source_id"])
            return IngestOutcome(existing["source_id"], "duplicate")
        if existing:
            db.delete_source(conn, existing["source_id"])

        if embedder is None:
            embedder = Embedder(resolve_embedding_model(conn, settings))
        db.ensure_embedding_model(conn, embedder.model_name, embedder.dim)

        now = db.utcnow_iso()
        cur = conn.execute(
            "INSERT INTO sources (type, platform, video_id, title, url_original,"
            " url_normalized, published_at, duration_secs, ingested_at, status)"
            " VALUES ('video', 'local', ?, ?, ?, ?, ?, ?, ?, 'processing')",
            (content_id, src_title, filename[:500], f"local:{content_id}",
             dated_at or now, int(duration), now),
        )
        source_id = cur.lastrowid
        conn.commit()
    except Exception as exc:
        # 還沒建 source 就失敗:暫存檔仍是我們的責任(rule 17),但只在
        # 「重試也不會變」時才刪——理由見下方 except 區的註解
        if is_permanent(str(exc)):
            path.unlink(missing_ok=True)
        raise

    workdir = settings.data_dir / "tmp" / f"local_{content_id}"
    # **必須自己建**:其他路徑的 workdir 是下載步驟順手建的(yt-dlp／podcast
    # 下載都會 mkdir),本機檔沒有下載步驟,漏了這行 ffmpeg 前處理會失敗在
    # 「Error opening output …: No such file or directory」(2026-08-12 在 Pi
    # 實測抓到;我一度誤判成 Windows 的 ffmpeg 問題)
    workdir.mkdir(parents=True, exist_ok=True)
    inserted_vector_ids: list[int] = []
    try:
        if not settings.groq_api_key:
            raise RuntimeError(
                "本機影片需要 GROQ_API_KEY 進行轉錄:請在管理頁填入後重試")
        result = _transcribe_and_bill(
            conn, path, workdir, settings,
            "轉錄結果為空:這支影片可能沒有可辨識的語音內容",
        )
        chunks = chunk_transcript(result.segments)
        _write_chunks(conn, source_id, src_title, embedder, chunks,
                      "audio", inserted_vector_ids)
        conn.execute(
            "UPDATE sources SET status = 'ready' WHERE source_id = ?",
            (source_id,),
        )
        conn.commit()

        _finalize_display_title(conn, settings, source_id)
        # 成功了才是真的用完(rule 17)
        path.unlink(missing_ok=True)
        logger.info("local source %s ready: %d chunks", source_id, len(chunks))
        return IngestOutcome(source_id, "ready", len(chunks))
    except Exception as exc:
        _mark_source_failed(conn, source_id, inserted_vector_ids, exc)
        # **只有終局失敗才刪來源檔**。實測踩到(2026-08-12):原本無條件刪,
        # 於是第一次失敗(Groq 抽風)就把檔案毀了,worker 接下來的重試必然
        # 撞上「檔案不存在」——使用者等 20 分鐘上傳的檔沒了,而且 jobs.error
        # 記的是最後一次的假原因,真正的根因被蓋掉。可重試的失敗要留著檔案;
        # 重試耗盡後留下的孤兒由 worker 啟動時的 sweep_orphan_tmp 清掉
        if is_permanent(str(exc)):
            path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _record_vision_usage(conn: sqlite3.Connection):
    from ..rag.chat import _record_llm_usage

    def record(model: str, usage: object) -> None:
        _record_llm_usage(conn, model, usage)

    return record


def _ingest_image_post(
    conn, settings, embedder, source_id, title, media, workdir,
    inserted_vector_ids: list,
) -> int:
    """Ingest an IG image/carousel post (rule 1: type=image). The caption
    becomes article chunks and the images are read via the vision path; both
    are source content and ARE embedded (rule 12 bars only AI-generated
    answers). Raises if nothing at all could be extracted."""
    from ..rag import vision

    vchunks = []
    # Usage callbacks commit. Finish the paid reads before indexing the caption.
    if settings.anthropic_api_key:
        try:
            vchunks = vision.analyze_images(
                media.image_paths, workdir, settings,
                _record_vision_usage(conn))
        except Exception as exc:  # noqa: BLE001 — supplementary, never fatal
            logger.warning("image vision failed for source %s: %s", source_id, exc)
    else:
        logger.info("image vision skipped (no ANTHROPIC_API_KEY)")

    def write_caption() -> int:
        if not media.caption:
            return 0
        chunks = chunk_transcript([TranscriptSegment(
            text=s2twp.convert(media.caption), start_sec=0.0, end_sec=0.0)])
        return _write_chunks(conn, source_id, title, embedder, chunks, "article", inserted_vector_ids)

    total = write_caption()
    if vchunks:
        try:
            total += _write_chunks(conn, source_id, title, embedder, vchunks,
                                   "visual", inserted_vector_ids)
        except Exception:
            if not media.caption:
                raise
            logger.exception("Could not index image descriptions for source %s", source_id)
            conn.rollback()
            inserted_vector_ids.clear()
            total = write_caption()
    if total == 0:
        raise RuntimeError(
            "圖片貼文無可擷取內容:無貼文文字,且未設定 ANTHROPIC_API_KEY 讀圖")

    covers = settings.data_dir / "thumbnails"
    covers.mkdir(parents=True, exist_ok=True)
    vision._to_jpeg(media.image_paths[0], covers / f"{source_id}.jpg")
    return total


def _ingest_silent_video(
    conn, settings, embedder, source_id, title, media, workdir, inserted_vector_ids,
) -> int:
    """Ingest a silent video (no audio stream) via vision on its frames
    (rule 3). Reuses the already-downloaded file — no re-download. Raises if
    the frames yield nothing so the source isn't left empty."""
    from ..rag import vision

    if not settings.anthropic_api_key:
        raise RuntimeError("無聲影片需要 ANTHROPIC_API_KEY 讀取畫面內容")
    frames = vision.extract_keyframes(media.audio_path, workdir / "frames")
    if not frames:
        raise RuntimeError("無聲影片無法擷取任何畫面")
    vchunks = vision.analyze_frames(frames, settings, _record_vision_usage(conn))
    if not vchunks:
        raise RuntimeError("無聲影片畫面無可擷取內容")
    covers = settings.data_dir / "thumbnails"
    covers.mkdir(parents=True, exist_ok=True)
    vision.save_cover_thumbnail(frames, covers / f"{source_id}.jpg")
    return _write_chunks(conn, source_id, title, embedder, vchunks, "visual",
                         inserted_vector_ids)


def _maybe_run_vision(
    conn, settings, embedder, source_id, norm, title,
    segments, duration_secs, workdir,
) -> None:
    from ..rag import vision

    if not vision.should_run_vision(False, segments, duration_secs):
        return
    if not settings.anthropic_api_key:
        logger.info("vision skipped (no ANTHROPIC_API_KEY)")
        return
    run_vision(conn, settings, embedder, source_id, norm, title, workdir)


def run_vision(
    conn, settings, embedder, source_id, norm, title, workdir,
    purge_existing: bool = False,
) -> int:
    """Download the full video, extract keyframes, read them, store visual
    chunks, keep a cover thumbnail. Returns the visual-chunk count. Used by
    the inline fallback and the PWA reanalyze button.

    purge_existing drops prior visual chunks — but only *after* the new read
    succeeds, so a transient download/read failure never loses existing
    visual content (review #6)."""
    from ..rag import vision
    from . import videofile

    video_path = videofile.download_video(
        norm, workdir, settings.max_video_duration_secs
    )
    frames = vision.extract_keyframes(video_path, workdir / "frames")
    if not frames:
        return 0
    chunks = vision.analyze_frames(frames, settings, _record_vision_usage(conn))
    if not chunks:
        return 0
    covers = settings.data_dir / "thumbnails"
    covers.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=covers) as staging:
        cover = Path(staging) / "cover.jpg"
        vision.save_cover_thumbnail(frames, cover)
        # Write the full replacement before retiring older visual rows.
        with conn:
            new_ids: list[int] = []
            n = _write_chunks(conn, source_id, title, embedder, chunks, "visual", new_ids)
            if purge_existing:
                _purge_prior_visual_chunks(conn, source_id, new_ids[0])
            cover.replace(covers / f"{source_id}.jpg")
    logger.info("vision added %d visual chunks to source %s", n, source_id)
    return n


def reanalyze_vision(
    source_id: int, settings: Settings, conn: sqlite3.Connection,
    embedder: Embedder | None = None,
) -> int:
    """PWA 兜底 (rule 3): force a vision pass on an existing source, merging
    visual chunks without touching audio chunks. Removes prior visual chunks
    first so a repeat press doesn't duplicate them."""
    src = conn.execute(
        "SELECT platform, video_id, url_normalized, url_original, title"
        " FROM sources WHERE source_id = ?", (source_id,),
    ).fetchone()
    if src is None:
        raise ValueError(f"source {source_id} 不存在")
    if embedder is None:
        embedder = Embedder(resolve_embedding_model(conn, settings))
    db.ensure_embedding_model(conn, embedder.model_name, embedder.dim)

    # Prefer the canonical URL (no network re-expansion of short links).
    norm = classify(src["url_normalized"] or src["url_original"])
    tmp = settings.data_dir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="vision_", dir=tmp) as workdir:
        return run_vision(conn, settings, embedder, source_id, norm,
                          src["title"] or norm.video_id, Path(workdir),
                          purge_existing=True)


def _purge_prior_visual_chunks(conn: sqlite3.Connection, source_id: int, first_new_id: int) -> None:
    old = [r["chunk_id"] for r in conn.execute(
        "SELECT chunk_id FROM chunks WHERE source_id = ? AND modality = 'visual' AND chunk_id < ?",
        (source_id, first_new_id))]
    if old:
        ph = ",".join("?" * len(old))
        conn.execute(f"DELETE FROM chunk_vectors WHERE chunk_id IN ({ph})", old)
        conn.execute(f"DELETE FROM chunks WHERE chunk_id IN ({ph})", old)
