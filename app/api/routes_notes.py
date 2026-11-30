"""/api/notes — Phase C note approval for the PWA (PLAN-DISTILL.md).

The human decision lives here: candidates arrive via the MCP save_note tool,
and only this router (APP_TOKEN-protected) can promote them to `kept`
(embedded, retrievable) or `dropped`.
"""

from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import db
from ..rag import notes
from ..rag.embedder import Embedder
from .deps import (LifecycleRequest, get_conn, get_embedder,
                   lifecycle_http_error, require_token)

router = APIRouter(dependencies=[Depends(require_token)])


SOURCES_SHOWN = 8


def resolve_note_sources(conn: sqlite3.Connection,
                         source_ids_json: str | None) -> list[dict]:
    """溯源 id 轉成可讀標題;來源已刪除時 title=None(小修 O3:
    筆記存活期長於來源,裸 id 對使用者無意義且刪除後成懸空)。

    只解析前 SOURCES_SHOWN 筆——呼叫端要用 count_note_sources() 補上
    「另 N 筆」,否則整合筆記(聯集可達 50)的溯源會在顯示層被靜默截斷,
    等於在消費端違反溯源紅線(audit 🟡4)。"""
    try:
        ids = json.loads(source_ids_json or "[]")
    except (ValueError, TypeError):
        ids = []
    out = []
    for sid in ids[:SOURCES_SHOWN]:
        row = conn.execute(
            "SELECT display_title, title FROM sources WHERE source_id = ?",
            (sid,),
        ).fetchone()
        out.append({"source_id": sid,
                    "title": (row["display_title"] or row["title"]) if row else None})
    return out


def count_note_sources(source_ids_json: str | None) -> int:
    """溯源總數(含未顯示的),供渲染端標「另 N 筆」。"""
    try:
        return len(json.loads(source_ids_json or "[]"))
    except (ValueError, TypeError):
        return 0


@router.get("/notes")
def list_notes(
    status: str = "candidate",
    lifecycle: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """筆記清單。`lifecycle` 過濾生命週期(practiced/pending/toolbox),
    `unset` 表示只看還沒分流的(D4 #3 工具庫微瀏覽的 PWA 側);
    `status=superseded` 列出被整合降級的存查條目(D4 #4)。"""
    if status not in ("candidate", "kept", "dropped", "superseded"):
        raise HTTPException(400, "status 必須是 candidate/kept/dropped/superseded")
    try:
        db.check_lifecycle(lifecycle, extra=frozenset({"unset"}))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    life_sql, life_params = "", ()
    if lifecycle == "unset":
        life_sql = " AND lifecycle IS NULL"
    elif lifecycle:
        life_sql, life_params = " AND lifecycle = ?", (lifecycle,)
    rows = conn.execute(
        "SELECT note_id, kind, title, content, application, source_ids,"
        " status, created_at, decided_at, lifecycle, merged_into FROM notes"
        f" WHERE status = ?{life_sql}"
        " ORDER BY note_id DESC LIMIT 100",
        (status, *life_params),
    ).fetchall()
    # 被整合掉的來源數:整合筆記要顯示「整合自 N 筆」(D4 #4 存查可見)。
    # 只算目前仍是 superseded 的——還原過的筆記 merged_into 會留著當追溯紀錄,
    # 不該再被算成「現在被整合掉」(audit 🟡2)
    merged_counts = {r["merged_into"]: r["n"] for r in conn.execute(
        "SELECT merged_into, COUNT(*) AS n FROM notes"
        " WHERE merged_into IS NOT NULL AND status = 'superseded'"
        " GROUP BY merged_into")}
    pending = conn.execute(
        "SELECT COUNT(*) FROM notes WHERE status = 'candidate'"
    ).fetchone()[0]
    superseded = conn.execute(
        "SELECT COUNT(*) FROM notes WHERE status = 'superseded'"
    ).fetchone()[0]
    out = []
    for r in rows:
        d = dict(r)
        d["sources"] = resolve_note_sources(conn, r["source_ids"])
        d["source_total"] = count_note_sources(r["source_ids"])
        d["merged_count"] = merged_counts.get(r["note_id"], 0)
        out.append(d)
    return {"notes": out, "pending_count": pending,
            "superseded_count": superseded}


class DecideRequest(BaseModel):
    keep: bool


@router.post("/notes/{note_id}/decide")
def decide_note(
    note_id: int,
    req: DecideRequest,
    conn: sqlite3.Connection = Depends(get_conn),
    embedder: Embedder = Depends(get_embedder),
):
    try:
        status = notes.decide(conn, embedder, note_id, keep=req.keep)
    except notes.NoteError as exc:
        raise HTTPException(404, str(exc))
    return {"note_id": note_id, "status": status}


@router.get("/notes/{note_id}/similar")
def similar_notes(
    note_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
    embedder: Embedder = Depends(get_embedder),
):
    """筆記分頁的「找相似」(D5):提名內容重疊的其他已收錄筆記。

    只提名、不動資料——合併本身仍必須走對話(MCP merge_notes)取得使用者
    明確同意,理由見 notes.find_similar 的 docstring。回傳帶 distance,
    越小越像;工具說明承諾了距離就要給,否則使用者無從判斷「有多像」。
    """
    try:
        hits = notes.find_similar(conn, embedder, note_id)
    except notes.NoteError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"note_id": note_id, "similar": hits}


@router.patch("/notes/{note_id}/lifecycle")
def set_note_lifecycle(
    note_id: int,
    req: LifecycleRequest,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """PWA 端的生命週期分流(D4 #3);與 MCP set_lifecycle 共用 db.set_lifecycle。"""
    try:
        db.set_lifecycle(conn, "note", note_id, req.lifecycle)
    except (ValueError, LookupError) as exc:
        raise lifecycle_http_error(exc) from exc
    return {"note_id": note_id, "lifecycle": req.lifecycle}
