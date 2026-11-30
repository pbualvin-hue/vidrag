"""Phase C distilled-notes store (PLAN-DISTILL.md).

Notes are AI output and live only in notes/note_vectors (rule 12);
the source RAG (chunks/chunk_vectors) never sees them, and search_knowledge
never mixes them in. Every note carries source_ids provenance. Since
2026-07-17 (盤點流程) notes are written as kept+embedded directly — writes
only happen in interactive conversations with the user consenting in-loop;
the legacy candidate branch remains only to drain pre-existing candidates.
"""

from __future__ import annotations

import json
import logging
import sqlite3

from .. import db
from ..textnorm import (build_fts_query, fts_cjk_terms, fts_latin_terms,
                        genuine_fts_rank)
from .embedder import Embedder, vector_to_blob

log = logging.getLogger(__name__)

NOTE_KINDS = ("skill", "rule", "project", "money", "insight")
MAX_TITLE_CHARS = 100
MAX_CONTENT_CHARS = 2000
MAX_APPLICATION_CHARS = 1000
MAX_SOURCE_IDS = 50
MAX_MERGE_NOTES = 10
# Spam bound: injected transcript content could mass-produce candidates; the
# queue is human-reviewed, so cap how much junk can pile up unreviewed.
MAX_PENDING_CANDIDATES = 100

TOP_K = 5
RRF_K = 60
MAX_VECTOR_DISTANCE = 1.0  # same calibration as chunk retrieval (bge-small-zh)


class NoteError(ValueError):
    """Invalid note input — message is user/model facing."""


def save_note(
    conn: sqlite3.Connection,
    kind: str,
    title: str,
    content: str,
    application: str,
    source_ids: list[int],
    embedder: "Embedder | None" = None,
    commit: bool = True,
) -> int:
    """Insert a note. Returns note_id.

    `commit=False` leaves the transaction open so a caller can make the insert
    part of a larger atomic step — merge_notes needs "new note created AND
    originals demoted" to be all-or-nothing, otherwise a failure halfway leaves
    the library holding both copies.

    With `embedder` the note is written as KEPT and embedded immediately
    (盤點流程 2026-07-17:寫入只發生在使用者在場的互動討論中,候選層
    失去存在意義——原無頭週報已取消);without it, legacy candidate flow.
    Raises NoteError on invalid input or when the pending queue is full.
    """
    if kind not in NOTE_KINDS:
        raise NoteError(f"kind 必須是 {'/'.join(NOTE_KINDS)} 之一,收到 {kind!r}")
    title = (title or "").strip()[:MAX_TITLE_CHARS]
    content = (content or "").strip()[:MAX_CONTENT_CHARS]
    application = (application or "").strip()[:MAX_APPLICATION_CHARS]
    if not title or not content:
        raise NoteError("title 與 content 不可為空")
    # Both mandatory (review W2): application is the user's explicit ask
    # (適用情境/應用方式/build-now), and PLAN-DISTILL red line #2 requires
    # provenance — a note with no source isn't KB distillation and doesn't
    # belong in this store.
    if not application:
        raise NoteError("application 不可為空:必答適用情境/應用方式/build-now")
    try:
        ids = sorted({int(s) for s in (source_ids or [])})
    except (TypeError, ValueError) as exc:
        raise NoteError(f"source_ids 必須是整數陣列:{exc}") from exc
    # Fail instead of truncating (was `[:MAX_SOURCE_IDS]`): a merged note's
    # provenance is a red line (PLAN-DISTILL 紅線 2), and silently dropping the
    # tail of it is exactly the failure that red line exists to prevent.
    if len(ids) > MAX_SOURCE_IDS:
        raise NoteError(
            f"source_ids 有 {len(ids)} 筆,超過 {MAX_SOURCE_IDS} 上限:"
            "溯源不可截斷,請拆成多筆筆記")
    if not ids:
        raise NoteError("source_ids 不可為空:筆記必附溯源(紅線 2)")
    known = {r["source_id"] for r in conn.execute(
        f"SELECT source_id FROM sources WHERE source_id IN"
        f" ({','.join('?' * len(ids))})", ids)}
    if not known:
        raise NoteError(f"source_ids {ids} 都不存在於庫內,溯源無效")

    if embedder is None:
        pending = conn.execute(
            "SELECT COUNT(*) FROM notes WHERE status = 'candidate'"
        ).fetchone()[0]
        if pending >= MAX_PENDING_CANDIDATES:
            raise NoteError(
                f"待確認筆記已達 {MAX_PENDING_CANDIDATES} 筆上限,"
                "請先到 PWA 管理頁「精煉筆記」處理"
            )
        cur = conn.execute(
            "INSERT INTO notes (kind, title, content, application, source_ids,"
            " status, created_at) VALUES (?, ?, ?, ?, ?, 'candidate', ?)",
            (kind, title, content, application, json.dumps(ids),
             db.utcnow_iso()),
        )
        conn.commit()
        return cur.lastrowid

    # 直寫 kept 的節流(audit 🔵,與 delete 的 20/call 對稱):一小時 30 筆
    # 遠超正常盤點節奏,只擋注入誘導的大量灌入
    recent = conn.execute(
        "SELECT COUNT(*) FROM notes WHERE status = 'kept'"
        " AND created_at > ?", (db.hours_ago_iso(1),),
    ).fetchone()[0]
    if recent >= 30:
        raise NoteError("一小時內已收錄 30 筆,先消化再繼續(防大量灌入)")

    now = db.utcnow_iso()
    cur = conn.execute(
        "INSERT INTO notes (kind, title, content, application, source_ids,"
        " status, created_at, decided_at) VALUES (?, ?, ?, ?, ?, 'kept', ?, ?)",
        (kind, title, content, application, json.dumps(ids), now, now),
    )
    note_id = cur.lastrowid
    vec = embedder.embed_query(f"{title}\n{content}")
    conn.execute(
        "INSERT OR REPLACE INTO note_vectors (note_id, embedding) VALUES (?, ?)",
        (note_id, vector_to_blob(vec)),
    )
    if commit:
        conn.commit()
    return note_id


def decide(
    conn: sqlite3.Connection,
    embedder: Embedder,
    note_id: int,
    keep: bool,
) -> str:
    """User verdict on a candidate: keep (embed, becomes retrievable) or drop
    (vector removed if any, row kept for audit). Returns the new status."""
    row = conn.execute(
        "SELECT note_id, title, content, status FROM notes WHERE note_id = ?",
        (note_id,),
    ).fetchone()
    if row is None:
        raise NoteError(f"找不到筆記 {note_id}")
    status = "kept" if keep else "dropped"
    if keep:
        vec = embedder.embed_query(f"{row['title']}\n{row['content']}")
        conn.execute(
            "INSERT OR REPLACE INTO note_vectors (note_id, embedding)"
            " VALUES (?, ?)",
            (note_id, vector_to_blob(vec)),
        )
    else:
        conn.execute("DELETE FROM note_vectors WHERE note_id = ?", (note_id,))
    conn.execute(
        "UPDATE notes SET status = ?, decided_at = ? WHERE note_id = ?",
        (status, db.utcnow_iso(), note_id),
    )
    conn.commit()
    return status


# Shared with chat retrieval so note search and source search tokenize
# identically (code review 2026-07-18).
_fts_query = build_fts_query


def find_similar(
    conn: sqlite3.Connection,
    embedder: Embedder,
    note_id: int,
    top_k: int = 5,
    max_distance: float = MAX_VECTOR_DISTANCE,
) -> list[dict]:
    """Nominate kept notes that look like near-duplicates of `note_id`.

    Nomination only — the merge itself needs the user's explicit consent. An
    automatic distance-threshold merge is precisely the over-aggressive culling
    that Library Drift warns destroys useful knowledge; a human deciding
    without nomination misses candidates nobody thought to search for.
    Returns rows with a `distance` column, nearest first, excluding itself.
    """
    row = conn.execute(
        "SELECT title, content FROM notes WHERE note_id = ? AND status = 'kept'",
        (note_id,),
    ).fetchone()
    if row is None:
        raise NoteError(f"找不到已收錄的筆記 {note_id}")
    qvec = vector_to_blob(embedder.embed_query(f"{row['title']}\n{row['content']}"))
    # k = top_k + 1 is provably enough: note_vectors stores embed_query of the
    # same "title\ncontent" string, so this note's own distance is 0 and it
    # always occupies one slot — the +1 buys that slot back, nothing more.
    hits = conn.execute(
        "SELECT note_id, distance FROM note_vectors WHERE embedding MATCH ?"
        " AND k = ? AND distance <= ? ORDER BY distance",
        (qvec, top_k + 1, max_distance),
    ).fetchall()
    ids = [h["note_id"] for h in hits if h["note_id"] != note_id]
    if not ids:
        return []
    dist = {h["note_id"]: h["distance"] for h in hits}
    rows = conn.execute(
        f"""SELECT note_id, kind, title, content, source_ids, lifecycle
            FROM notes WHERE note_id IN ({','.join('?' * len(ids))})
            AND status = 'kept'""",
        ids,
    ).fetchall()
    # Carry the distance out: the caller has to decide whether these are real
    # duplicates, and "how alike" is the whole basis for that call (review M2).
    return [dict(r) | {"distance": dist[r["note_id"]]}
            for r in sorted(rows, key=lambda r: dist[r["note_id"]])]


def _union_source_ids(rows: list[sqlite3.Row]) -> list[int]:
    """Union of every merged note's provenance — red line: nothing may be lost."""
    out: set[int] = set()
    for r in rows:
        try:
            got = [int(s) for s in json.loads(r["source_ids"] or "[]")]
        except (TypeError, ValueError) as exc:
            raise NoteError(
                f"筆記 {r['note_id']} 的 source_ids 壞損,無法安全合併:{exc}") from exc
        # An empty provenance would contribute nothing and the merged note would
        # then attribute this note's content to the OTHER notes' sources — a
        # misattribution, which is worse than refusing (audit 🟡3).
        if not got:
            raise NoteError(
                f"筆記 {r['note_id']} 沒有溯源,合併後它的內容會被誤掛到其他來源;"
                "請先補上溯源再整合")
        out.update(got)
    return sorted(out)


def merge_notes(
    conn: sqlite3.Connection,
    embedder: Embedder,
    note_ids: list[int],
    kind: str,
    title: str,
    content: str,
    application: str,
) -> tuple[int, list[int], str | None]:
    """Consolidate kept notes into one new note; demote the originals.

    Returns (new_note_id, merged_ids, inherited_lifecycle). The originals become
    status='superseded' with merged_into=<new id> — they stay searchable for
    audit and can be restored by `unmerge` (D4 #4 約束 b:併不是刪). The new
    note inherits the UNION of every original's source_ids (約束 a) — that
    union is never truncated; save_note raises when it exceeds the cap.
    """
    try:
        ids = sorted({int(n) for n in (note_ids or [])})
    except (TypeError, ValueError) as exc:
        raise NoteError(f"note_ids 必須是整數陣列:{exc}") from exc
    if len(ids) < 2:
        raise NoteError("合併至少需要兩筆筆記")
    if len(ids) > MAX_MERGE_NOTES:
        raise NoteError(f"單次至多合併 {MAX_MERGE_NOTES} 筆,請分批")
    rows = conn.execute(
        f"""SELECT note_id, source_ids, status, lifecycle FROM notes
            WHERE note_id IN ({','.join('?' * len(ids))})""",
        ids,
    ).fetchall()
    found = {r["note_id"] for r in rows}
    if missing := [i for i in ids if i not in found]:
        raise NoteError(f"找不到筆記 {missing}")
    if not_kept := [r["note_id"] for r in rows if r["status"] != "kept"]:
        raise NoteError(
            f"筆記 {not_kept} 不是已收錄狀態,只能合併 kept 筆記")

    # Check the union size BEFORE writing anything: hitting the cap inside
    # save_note would reject the merge only after the caller had already agreed
    # and written the consolidated text (review M).
    union = _union_source_ids(rows)
    if len(union) > MAX_SOURCE_IDS:
        raise NoteError(
            f"這 {len(ids)} 筆的溯源聯集有 {len(union)} 筆,超過 {MAX_SOURCE_IDS} "
            "上限;溯源不可截斷,請改成分兩次合併較少的筆數")
    # Lifecycle survives a merge when the originals agree — otherwise the #3
    # triage would silently vanish and nobody would know to redo it (review M1).
    lifes = {r["lifecycle"] for r in rows}
    inherited = lifes.pop() if len(lifes) == 1 else None

    # One transaction: "new note exists" and "originals demoted" must be
    # all-or-nothing, or a failure between them leaves BOTH copies live and the
    # library silently holds the duplicate it was consolidating away.
    merged_id = None
    try:
        merged_id = save_note(
            conn, kind=kind, title=title, content=content,
            application=application, source_ids=union,
            embedder=embedder, commit=False,
        )
        if inherited:
            conn.execute("UPDATE notes SET lifecycle = ? WHERE note_id = ?",
                         (inherited, merged_id))
        now = db.utcnow_iso()
        conn.executemany(
            "UPDATE notes SET status = 'superseded', merged_into = ?,"
            " decided_at = ? WHERE note_id = ?",
            [(merged_id, now, i) for i in ids],
        )
        # Their vectors go: a superseded note must not compete in retrieval,
        # and status-filtering alone would leave them eating the KNN k budget.
        conn.executemany("DELETE FROM note_vectors WHERE note_id = ?",
                         [(i,) for i in ids])
        conn.commit()
    except Exception:
        conn.rollback()
        # vec0 tables are not guaranteed to join the host rollback (same caveat
        # the ingest pipeline documents) — purge explicitly, or a later note
        # reusing this rowid inherits a stale vector.
        if merged_id is not None:
            try:
                conn.execute("DELETE FROM note_vectors WHERE note_id = ?",
                             (merged_id,))
                conn.commit()
            except Exception:   # noqa: BLE001 — must not mask the real error
                log.exception("merge rollback could not purge vector for %s",
                              merged_id)
        raise
    return merged_id, ids, inherited


def unmerge(
    conn: sqlite3.Connection,
    embedder: Embedder,
    merged_note_id: int,
) -> list[int]:
    """Undo a merge: restore the superseded originals, drop the merged note.

    Reversibility is the point (D4 #4): an irreversible merge destroys
    knowledge exactly the way an over-eager delete does. Returns restored ids.
    """
    # The survivor must still BE the survivor. Without this, unmerging a note
    # that was itself merged away resurrects its originals alongside the newer
    # consolidated note — the library ends up holding both copies, silently
    # (review C1, reproduced: merge(A,B)->M1; merge(M1,C)->M2; unmerge(M1)).
    row = conn.execute(
        "SELECT status, merged_into FROM notes WHERE note_id = ?",
        (merged_note_id,),
    ).fetchone()
    if row is None:
        raise NoteError(f"找不到筆記 {merged_note_id}")
    if row["status"] != "kept":
        extra = (f":它自己已被整合進 note #{row['merged_into']},請先還原那一筆"
                 if row["merged_into"] else "")
        raise NoteError(
            f"筆記 {merged_note_id} 目前不是已收錄狀態({row['status']}),"
            f"不能還原{extra}")
    ids = [r["note_id"] for r in conn.execute(
        "SELECT note_id FROM notes WHERE merged_into = ?", (merged_note_id,))]
    if not ids:
        raise NoteError(f"筆記 {merged_note_id} 沒有合併來源,無法還原")
    # Embed BEFORE opening the write transaction: on a Pi this loop can outlast
    # the 5s busy_timeout and starve the worker's writes (audit 🔵).
    vecs = [
        (nid, vector_to_blob(embedder.embed_query(
            "{}\n{}".format(*conn.execute(
                "SELECT title, content FROM notes WHERE note_id = ?", (nid,)
            ).fetchone()))))
        for nid in ids
    ]
    # Same all-or-nothing requirement as merge_notes, mirrored.
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO note_vectors (note_id, embedding)"
            " VALUES (?, ?)", vecs)
        # merged_into is deliberately KEPT: it is the only record that this note
        # once absorbed those ones, and the status guard above already prevents
        # a second unmerge (the survivor is 'dropped' by then) — audit 🟡2.
        conn.execute(
            "UPDATE notes SET status = 'kept' WHERE merged_into = ?",
            (merged_note_id,))
        conn.execute("DELETE FROM note_vectors WHERE note_id = ?",
                     (merged_note_id,))
        conn.execute("UPDATE notes SET status = 'dropped' WHERE note_id = ?",
                     (merged_note_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        # Rolled-back rows must not keep the vectors we just wrote: a still
        # superseded note carrying a vector would compete in the KNN arm.
        conn.executemany("DELETE FROM note_vectors WHERE note_id = ?",
                         [(i,) for i in ids])
        conn.commit()
        raise
    return ids


def browse_by_lifecycle(
    conn: sqlite3.Connection,
    lifecycle: str,
    limit: int = TOP_K * 4,
) -> list[sqlite3.Row]:
    """List kept notes carrying a lifecycle status, newest first.

    The toolbox browse (D4 #3): when picking a tool you often have no query
    yet — "show me everything parked in the toolbox" is the actual use — so
    this path skips embedding entirely instead of faking a query.
    """
    if not lifecycle:
        raise NoteError("browse 需要指定 lifecycle")
    try:
        db.check_lifecycle(lifecycle)
    except ValueError as exc:
        raise NoteError(str(exc)) from exc
    return conn.execute(
        """SELECT note_id, kind, title, content, application, source_ids,
                  created_at, lifecycle
           FROM notes WHERE status = 'kept' AND lifecycle = ?
           ORDER BY note_id DESC LIMIT ?""",
        (lifecycle, max(1, limit)),
    ).fetchall()


def search_kept(
    conn: sqlite3.Connection,
    embedder: Embedder,
    question: str,
    top_k: int = TOP_K,
    lifecycle: str | None = None,
) -> list[sqlite3.Row]:
    """Hybrid search over kept notes only (vector KNN + FTS5, RRF merge).

    Mirrors chunk retrieval but stays entirely inside the notes tables —
    the two stores never share a query path (rule 12). `lifecycle` narrows to
    one status (practiced/pending/toolbox); it widens the per-arm budget so a
    filtered search still has candidates left after the filter bites.
    """
    try:
        db.check_lifecycle(lifecycle)
    except ValueError as exc:
        raise NoteError(str(exc)) from exc
    # A filter drops most rows, and the KNN k applies BEFORE it — without the
    # widening, a filtered search returns almost nothing (same failure the
    # kept-inside-the-FTS-arm fix addressed).
    arm_k = top_k * (8 if lifecycle else 2)
    qvec = vector_to_blob(embedder.embed_query(question))
    vec_rank = {
        r["note_id"]: rank
        for rank, r in enumerate(conn.execute(
            "SELECT note_id FROM note_vectors WHERE embedding MATCH ?"
            " AND k = ? AND distance <= ? ORDER BY distance",
            (qvec, arm_k, MAX_VECTOR_DISTANCE),
        ))
    }
    fts_rank: dict[int, int] = {}
    fts = _fts_query(question)
    if fts:
        try:
            # Filter to kept INSIDE the FTS arm (review W1): the FTS index
            # holds candidates/dropped too, and without this they eat the
            # rank budget and crowd kept notes out of exact-keyword recall.
            # Lifecycle rides the same arm for the same reason.
            rows = conn.execute(
                "SELECT n.note_id, n.title, n.content, n.application"
                " FROM notes_fts f JOIN notes n ON n.note_id = f.rowid"
                " WHERE notes_fts MATCH ? AND n.status = 'kept'"
                + (" AND n.lifecycle = ?" if lifecycle else "")
                + " ORDER BY rank LIMIT ?",
                (fts, lifecycle, arm_k) if lifecycle else (fts, arm_k),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        # Same trigram substring guard as chat retrieval ('RAG' vs 'drag').
        # text_of covers all three notes_fts columns (title/content/application)
        # so a genuine hit on any indexed field isn't wrongly dropped.
        fts_rank = genuine_fts_rank(
            rows, fts_latin_terms(question), fts_cjk_terms(question), "note_id",
            lambda r: f"{r['title'] or ''} {r['content'] or ''} {r['application'] or ''}")

    scores: dict[int, float] = {}
    for nid, rank in vec_rank.items():
        scores[nid] = scores.get(nid, 0.0) + 1.0 / (RRF_K + rank)
    for nid, rank in fts_rank.items():
        scores[nid] = scores.get(nid, 0.0) + 1.0 / (RRF_K + rank)
    if not scores:
        return []

    placeholders = ",".join("?" * len(scores))
    # The final SELECT is the authoritative filter: the vector arm ranks on
    # note_vectors alone and cannot see lifecycle/status.
    rows = conn.execute(
        f"""SELECT note_id, kind, title, content, application, source_ids,
                   created_at, lifecycle
            FROM notes WHERE note_id IN ({placeholders})
            AND status = 'kept'"""
        + (" AND lifecycle = ?" if lifecycle else ""),
        [*scores, lifecycle] if lifecycle else list(scores),
    ).fetchall()
    ordered = sorted(rows, key=lambda r: scores[r["note_id"]], reverse=True)
    return ordered[:top_k]
