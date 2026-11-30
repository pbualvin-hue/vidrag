"""Shared API dependencies: per-request DB connection, settings, embedder."""

from __future__ import annotations

import secrets
import sqlite3
import threading
from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .. import db
from ..config import Settings, load_settings
from ..rag.embedder import Embedder

_embedder_lock = threading.Lock()
_embedder: Embedder | None = None


def get_settings() -> Settings:
    # Re-reads os.environ so admin-page key updates apply without restart.
    return load_settings(require_keys=False)


def get_conn(settings: Settings = Depends(get_settings)) -> Iterator[sqlite3.Connection]:
    from ..backup import restore_lock

    # Hold new API connections until an active restore finishes.
    with restore_lock:
        conn = db.connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def get_embedder(
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> Embedder:
    global _embedder
    with _embedder_lock:
        if _embedder is None:
            model = db.get_meta(conn, "embedding_model") or settings.embedding_model
            _embedder = Embedder(model)
        db.ensure_embedding_model(conn, _embedder.model_name, _embedder.dim)
        return _embedder


class LifecycleRequest(BaseModel):
    """PATCH body for both lifecycle endpoints (notes + sources).

    Shared on purpose: `extra="forbid"` plus a required field is what stops a
    misspelled field name from returning 200 with the status silently cleared,
    and a copy in each router is a copy that can lose that setting (review m4).
    """

    model_config = ConfigDict(extra="forbid")
    lifecycle: str | None = Field(...)   # None = 清除分流


def lifecycle_http_error(exc: Exception) -> HTTPException:
    """Map db.set_lifecycle's failures onto HTTP: bad input 400, missing 404."""
    return HTTPException(400 if isinstance(exc, ValueError) else 404, str(exc))


def require_token(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """Second auth layer on top of Tailscale (CLAUDE.md 安全).

    While APP_TOKEN is unset the system is in first-run setup mode and
    requests are allowed (reachable only inside the tailnet by design).
    """
    if not settings.app_token:
        return
    # Header only. The query-string form was removed 2026-08-12: uvicorn logs
    # the full request line, so every token-bearing URL wrote the secret into
    # the container log verbatim, forever. Both clients that could not send a
    # header were converted — thumbnails fetch via JS, and the iOS shortcut now
    # carries X-App-Token — so nothing legitimate needs the URL form.
    supplied = request.headers.get("x-app-token") or ""
    # Constant-time compare to avoid a token timing side-channel.
    if not secrets.compare_digest(supplied, settings.app_token):
        raise HTTPException(status_code=401, detail="無效或缺少 APP_TOKEN")
