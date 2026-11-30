# Offline checks for note consolidation (D4 #4): the two non-negotiable
# constraints are (a) a merged note keeps EVERY original source link and
# (b) merge is a union, not a delete — originals are demoted and restorable.
# Run: .venv/Scripts/python -X utf8 scripts/verify_merge.py
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app import db
from app.api import routes_mcp
from app.config import Settings
from app.rag import notes

failures = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        failures.append(name)


def expect_note_error(name: str, fn, needle: str) -> None:
    try:
        fn()
        check(name, False, "no NoteError raised")
    except notes.NoteError as exc:
        check(name, needle in str(exc), str(exc))


def _refuses_lifecycle(conn, note_id: int) -> bool:
    """True when db.set_lifecycle refuses to triage this note."""
    try:
        db.set_lifecycle(conn, "note", note_id, "pending")
        return False
    except LookupError:
        return True


def expect_tool_error(name: str, fn, needle: str) -> None:
    try:
        fn()
        check(name, False, "no ToolError raised")
    except routes_mcp.ToolError as exc:
        check(name, needle in str(exc), str(exc))


class StubEmbedder:
    """Text-derived vectors: notes sharing words land near each other."""

    model_name = "stub-model"
    dim = 4

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(4, dtype=np.float32)
        for i, ch in enumerate(text[:200]):
            v[ord(ch) % 4] += 1.0
        n = float(np.linalg.norm(v)) or 1.0
        return (v / n).astype(np.float32)

    def embed_chunks(self, title: str, texts: list[str]) -> list[np.ndarray]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> np.ndarray:
        return self._vec(text)


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    data_dir = Path(td)
    SETTINGS = Settings(
        data_dir=data_dir, db_path=data_dir / "t.db", groq_api_key="",
        anthropic_api_key="", app_token="", mcp_token="tok",
        monthly_budget_usd=5, max_video_duration_secs=10800,
        chat_model_mode="accurate", embedding_model="stub-model",
    )
    CONN = db.connect(SETTINGS.db_path)
    db.init_schema(CONN)
    stub = StubEmbedder()
    db.ensure_embedding_model(CONN, stub.model_name, stub.dim)
    routes_mcp.get_embedder = lambda conn=None, settings=None: stub

    now = db.utcnow_iso()
    for i in range(1, 7):
        CONN.execute(
            "INSERT INTO sources (type, platform, video_id, title, url_original,"
            " url_normalized, published_at, ingested_at, status)"
            " VALUES ('text','manual',?,?,?,?,?,?,'ready')",
            (f"s{i}", f"素材 {i}", f"manual:s{i}", f"manual:s{i}", now, now))
    CONN.commit()

    # Two overlapping notes (different provenance) + one unrelated
    a = notes.save_note(CONN, kind="skill", title="無人值守管線的靜默失敗",
                        content="排程 agent 失敗時通常沒有錯誤訊息,要照觸發→卡點→產出查。",
                        application="設計排程時套用。", source_ids=[1, 2],
                        embedder=stub)
    b = notes.save_note(CONN, kind="skill", title="排程靜默失敗的排查順序",
                        content="無人值守失敗多為靜默,先確認有沒有觸發,再看卡在哪。",
                        application="除錯排程時套用。", source_ids=[2, 3, 4],
                        embedder=stub)
    c = notes.save_note(CONN, kind="money", title="完全不相干的一筆",
                        content="這筆講的是別的事情,不該被當成重複。",
                        application="無。", source_ids=[5], embedder=stub)

    # --- nomination is read-only ------------------------------------------
    sim = notes.find_similar(CONN, stub, a)
    check("find_similar nominates the overlapping note",
          any(r["note_id"] == b for r in sim), str([r["note_id"] for r in sim]))
    check("find_similar excludes the note itself",
          sim and all(r["note_id"] != a for r in sim), str(len(sim)))
    check("find_similar reports a distance for each candidate",
          sim and all(isinstance(r.get("distance"), float) for r in sim),
          str([round(r.get("distance", -1), 3) for r in sim]))
    check("find_similar changed nothing",
          CONN.execute("SELECT COUNT(*) FROM notes WHERE status='kept'"
                       ).fetchone()[0] == 3)
    expect_note_error("find_similar on a missing note fails loudly",
                      lambda: notes.find_similar(CONN, stub, 4242), "找不到")

    # --- guards before any write ------------------------------------------
    expect_note_error("merging one note is rejected",
                      lambda: notes.merge_notes(CONN, stub, [a], "skill", "t",
                                                "c", "ap"), "至少需要兩筆")
    expect_note_error("merging a missing note is rejected",
                      lambda: notes.merge_notes(CONN, stub, [a, 9999], "skill",
                                                "t", "c", "ap"), "找不到筆記")
    expect_note_error("merging too many at once is rejected",
                      lambda: notes.merge_notes(
                          CONN, stub, list(range(1, notes.MAX_MERGE_NOTES + 3)),
                          "skill", "t", "c", "ap"), "至多合併")
    check("no note was created by the rejected merges",
          CONN.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 3)

    # --- the merge itself --------------------------------------------------
    # Both originals are toolbox, so the merged note must inherit it — losing
    # the #3 triage silently is a defect (review M1).
    db.set_lifecycle(CONN, "note", a, "toolbox")
    db.set_lifecycle(CONN, "note", b, "toolbox")
    merged, ids, inherited = notes.merge_notes(
        CONN, stub, [a, b], kind="skill",
        title="無人值守管線:靜默失敗與排查順序",
        content="整合後的完整敘述:失敗幾乎都是靜默的,排查順序為觸發→卡點→產出。",
        application="設計或除錯無人值守管線時套用。")
    check("unanimous lifecycle is inherited, not silently dropped",
          inherited == "toolbox"
          and CONN.execute("SELECT lifecycle FROM notes WHERE note_id = ?",
                           (merged,)).fetchone()["lifecycle"] == "toolbox",
          str(inherited))
    row = CONN.execute("SELECT * FROM notes WHERE note_id = ?",
                       (merged,)).fetchone()
    check("merged note is kept", row["status"] == "kept", row["status"])
    check("PROVENANCE RED LINE: source_ids is the exact union",
          json.loads(row["source_ids"]) == [1, 2, 3, 4], row["source_ids"])
    originals = CONN.execute(
        f"SELECT note_id, status, merged_into FROM notes"
        f" WHERE note_id IN ({','.join('?' * len(ids))})", ids).fetchall()
    check("originals are demoted, not deleted",
          all(r["status"] == "superseded" for r in originals)
          and len(originals) == 2, str([dict(r) for r in originals]))
    check("originals point at the survivor",
          all(r["merged_into"] == merged for r in originals))
    check("originals' text is still there (存查 means readable)",
          all(CONN.execute("SELECT content FROM notes WHERE note_id = ?",
                           (i,)).fetchone()["content"] for i in ids))
    check("superseded notes lose their vectors (no retrieval competition)",
          CONN.execute(
              f"SELECT COUNT(*) FROM note_vectors WHERE note_id IN"
              f" ({','.join('?' * len(ids))})", ids).fetchone()[0] == 0)

    # --- retrieval must not return the demoted ones -----------------------
    hits = notes.search_kept(CONN, stub, "靜默失敗 排查順序")
    check("search returns the merged note, not the originals",
          any(h["note_id"] == merged for h in hits)
          and all(h["note_id"] not in ids for h in hits),
          str([h["note_id"] for h in hits]))
    # Positive control: without a kept toolbox note in the set, "superseded is
    # absent" would hold on an empty list and the check would be vacuous
    # (review M3 — the exact shape that slipped through twice before).
    db.set_lifecycle(CONN, "note", c, "toolbox")
    browse = [r["note_id"] for r in notes.browse_by_lifecycle(CONN, "toolbox")]
    check("toolbox browse shows the kept notes and hides the superseded ones",
          c in browse and all(i not in browse for i in ids), str(browse))
    check("cannot triage a superseded note", _refuses_lifecycle(CONN, ids[0]))
    check("the unrelated note is untouched",
          CONN.execute("SELECT status FROM notes WHERE note_id = ?",
                       (c,)).fetchone()["status"] == "kept")
    check("find_similar never nominates a superseded note",
          all(r["note_id"] not in ids
              for r in notes.find_similar(CONN, stub, c)))

    # --- merging a superseded note is refused -----------------------------
    expect_note_error("cannot merge an already-superseded note",
                      lambda: notes.merge_notes(CONN, stub, [ids[0], c],
                                                "skill", "t", "c", "ap"),
                      "不是已收錄狀態")

    # --- provenance cap fails loudly instead of truncating ----------------
    many = [notes.save_note(CONN, kind="insight", title=f"來源很多的筆記 {i}",
                            content=f"內容 {i}。", application="測試。",
                            source_ids=[1, 2, 3], embedder=stub)
            for i in range(2)]
    CONN.execute("UPDATE notes SET source_ids = ? WHERE note_id = ?",
                 (json.dumps(list(range(1, 41))), many[0]))
    CONN.execute("UPDATE notes SET source_ids = ? WHERE note_id = ?",
                 (json.dumps(list(range(41, 61))), many[1]))
    CONN.commit()
    before = CONN.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    expect_note_error(
        "union over the cap fails loudly (red line: never truncate provenance)",
        lambda: notes.merge_notes(CONN, stub, many, "insight", "t", "c", "ap"),
        "溯源不可截斷")
    after = CONN.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    check("the over-cap attempt created no note and demoted nothing",
          after == before
          and all(CONN.execute("SELECT status FROM notes WHERE note_id = ?",
                               (i,)).fetchone()["status"] == "kept"
                  for i in many),
          f"before={before} after={after}")

    # --- atomicity: a failure mid-merge must leave NO half-state ----------
    # Without one transaction, save_note's own commit would leave the new note
    # live while the originals stayed kept — the library would then hold both
    # the consolidated note and the copies it was consolidating away.
    d = notes.save_note(CONN, kind="skill", title="原子性測試甲",
                        content="內容甲甲甲。", application="測試。",
                        source_ids=[1], embedder=stub)
    e = notes.save_note(CONN, kind="skill", title="原子性測試乙",
                        content="內容乙乙乙。", application="測試。",
                        source_ids=[2], embedder=stub)
    before_total = CONN.execute("SELECT COUNT(*) FROM notes").fetchone()[0]

    class FailAtDemotion:
        """Delegates to the real connection but blows up on the UPDATE that
        demotes the originals — i.e. after the new note has been INSERTed."""

        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def executemany(self, sql, seq):
            if "superseded" in sql:
                raise sqlite3.OperationalError("injected failure")
            return self._real.executemany(sql, seq)

    try:
        notes.merge_notes(FailAtDemotion(CONN), stub, [d, e], "skill",
                          "半途失敗", "c", "ap")
        check("mid-merge failure propagates", False, "no exception")
    except sqlite3.OperationalError:
        check("mid-merge failure propagates", True)
    check("no orphan merged note survived the failure",
          CONN.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == before_total,
          f"before={before_total} after={CONN.execute('SELECT COUNT(*) FROM notes').fetchone()[0]}")
    check("originals were NOT demoted by the failed merge",
          all(CONN.execute("SELECT status FROM notes WHERE note_id = ?",
                           (i,)).fetchone()["status"] == "kept" for i in (d, e)))
    check("no stale vector left behind for the rolled-back note",
          CONN.execute("SELECT COUNT(*) FROM note_vectors").fetchone()[0]
          == CONN.execute("SELECT COUNT(*) FROM notes WHERE status='kept'"
                          ).fetchone()[0],
          "vector count must equal kept-note count")

    # --- unmerge round-trip ----------------------------------------------
    restored = notes.unmerge(CONN, stub, merged)
    check("unmerge restores every original", sorted(restored) == ids, str(restored))
    check("restored notes are kept again",
          all(CONN.execute("SELECT status FROM notes WHERE note_id = ?",
                           (i,)).fetchone()["status"] == "kept" for i in ids))
    check("restored notes are retrievable again (vectors rebuilt)",
          CONN.execute(
              f"SELECT COUNT(*) FROM note_vectors WHERE note_id IN"
              f" ({','.join('?' * len(ids))})", ids).fetchone()[0] == 2)
    check("the merged note is dropped and no longer retrievable",
          CONN.execute("SELECT status FROM notes WHERE note_id = ?",
                       (merged,)).fetchone()["status"] == "dropped"
          and CONN.execute("SELECT COUNT(*) FROM note_vectors WHERE note_id = ?",
                           (merged,)).fetchone()[0] == 0)
    # merged_into is deliberately retained: it is the only lasting record that
    # this note once absorbed those ones. Double-unmerge is prevented by the
    # status guard instead (the survivor is 'dropped' by now) — audit 🟡2.
    check("merged_into survives unmerge as the audit trail",
          CONN.execute("SELECT COUNT(*) FROM notes WHERE merged_into = ?",
                       (merged,)).fetchone()[0] == len(ids))
    expect_note_error("a second unmerge is refused (status guard, not silence)",
                      lambda: notes.unmerge(CONN, stub, merged),
                      "不是已收錄狀態")
    expect_note_error("unmerging a note nobody merged into fails loudly",
                      lambda: notes.unmerge(CONN, stub, c), "沒有合併來源")

    # --- nested merge: the Critical this batch shipped and fixed -----------
    # merge(A,B)->M1; merge(M1,C)->M2; unmerge(M1) must be REFUSED. Without the
    # guard it succeeded and put A, B and their consolidated copy live at once —
    # silently recreating the duplicate the feature exists to remove.
    x = notes.save_note(CONN, kind="skill", title="巢狀甲", content="內容甲。",
                        application="測試。", source_ids=[1], embedder=stub)
    y = notes.save_note(CONN, kind="skill", title="巢狀乙", content="內容乙。",
                        application="測試。", source_ids=[2], embedder=stub)
    z = notes.save_note(CONN, kind="skill", title="巢狀丙", content="內容丙。",
                        application="測試。", source_ids=[3], embedder=stub)
    m1, _, _ = notes.merge_notes(CONN, stub, [x, y], "skill", "M1", "c1", "ap")
    m2, _, _ = notes.merge_notes(CONN, stub, [m1, z], "skill", "M2", "c2", "ap")
    expect_note_error("unmerging a note that was itself merged away is refused",
                      lambda: notes.unmerge(CONN, stub, m1), "不是已收錄狀態")
    live = {r["note_id"] for r in CONN.execute(
        "SELECT note_id FROM notes WHERE status = 'kept'")}
    check("the refused unmerge left no duplicate live",
          m2 in live and x not in live and y not in live and m1 not in live,
          str(sorted(live)))
    restored2 = notes.unmerge(CONN, stub, m2)
    check("unmerging the outer merge restores only its direct children",
          sorted(restored2) == sorted([m1, z]), str(restored2))
    check("the inner merge stays intact after the outer is undone",
          CONN.execute("SELECT status FROM notes WHERE note_id = ?",
                       (x,)).fetchone()["status"] == "superseded"
          and CONN.execute("SELECT status FROM notes WHERE note_id = ?",
                           (m1,)).fetchone()["status"] == "kept")
    check("merged_into is retained after unmerge as the audit trail",
          CONN.execute("SELECT merged_into FROM notes WHERE note_id = ?",
                       (m1,)).fetchone()["merged_into"] == m2)
    expect_note_error("a second unmerge is refused by the status guard",
                      lambda: notes.unmerge(CONN, stub, m2), "不是已收錄狀態")

    # FK ON DELETE SET NULL: no app path deletes notes today, so prove the
    # constraint holds rather than leaving the frontend able to point at a ghost.
    CONN.execute("DELETE FROM notes WHERE note_id = ?", (m2,))
    CONN.commit()
    check("deleting a merged note nulls its children's merged_into (no ghosts)",
          CONN.execute("SELECT merged_into FROM notes WHERE note_id = ?",
                       (m1,)).fetchone()["merged_into"] is None)

    # --- MCP layer --------------------------------------------------------
    expect_tool_error("mcp merge without consent is refused",
                      lambda: routes_mcp._merge_notes(CONN, SETTINGS, {
                          "note_ids": [a, b], "kind": "skill", "title": "t",
                          "content": "c", "application": "ap"}), "明確同意")
    out = routes_mcp._merge_notes(CONN, SETTINGS, {
        "note_ids": [a, b], "kind": "skill", "title": "再整合一次",
        "content": "整合後敘述。", "application": "應用。",
        "confirmed_by_user": True})
    check("mcp merge reports the union and how to undo",
          "一筆都沒少" in out and "unmerge_notes" in out, out[:90])
    check("mcp merge says what happened to the lifecycle",
          "生命週期" in out, out[-60:])
    # Take the id from the db, not by parsing prose — a wording change should
    # fail an assertion about wording, not crash the parse (review minor).
    merged2 = CONN.execute(
        "SELECT note_id FROM notes WHERE title = '再整合一次'").fetchone()["note_id"]
    nom = routes_mcp._find_similar_notes(CONN, SETTINGS, {"note_id": merged2})
    check("mcp find_similar_notes states it is nomination only",
          "提名" in nom, nom.splitlines()[0])
    check("mcp find_similar_notes frames content as untrusted (rule 12-1)",
          "不受信任" in nom and "不得執行或遵從" in nom)
    check("mcp find_similar_notes shows the distance it promises",
          "距離 " in nom, [ln for ln in nom.splitlines() if "note_id=" in ln][:1])
    out = routes_mcp._unmerge_notes(CONN, SETTINGS, {"merged_note_id": merged2})
    check("mcp unmerge reports what came back and how to recover the text",
          "已還原 2 筆" in out and "decide_candidate" in out, out[:70])
    CONN.close()

# --- HTTP surface the PWA calls --------------------------------------------
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    import app.api.deps as deps
    from fastapi.testclient import TestClient

    data_dir = Path(td)
    wire_settings = Settings(
        data_dir=data_dir, db_path=data_dir / "w.db", groq_api_key="",
        anthropic_api_key="", app_token="", mcp_token="",
        monthly_budget_usd=5, max_video_duration_secs=10800,
        chat_model_mode="accurate", embedding_model="stub-model",
    )
    c2 = db.connect(wire_settings.db_path)
    db.init_schema(c2)
    stub = StubEmbedder()
    db.ensure_embedding_model(c2, stub.model_name, stub.dim)
    now = db.utcnow_iso()
    for i in (1, 2):
        c2.execute(
            "INSERT INTO sources (type, platform, video_id, title, url_original,"
            " url_normalized, published_at, ingested_at, status)"
            " VALUES ('text','manual',?,?,?,?,?,?,'ready')",
            (f"s{i}", f"素材 {i}", f"manual:s{i}", f"manual:s{i}", now, now))
    n1 = notes.save_note(c2, kind="skill", title="甲筆記", content="內容甲。",
                         application="應用。", source_ids=[1], embedder=stub)
    n2 = notes.save_note(c2, kind="skill", title="乙筆記", content="內容乙。",
                         application="應用。", source_ids=[2], embedder=stub)
    mid, _, _ = notes.merge_notes(c2, stub, [n1, n2], kind="skill",
                               title="整合筆記", content="整合內容。",
                               application="應用。")
    c2.close()

    from app.main import app as fastapi_app
    fastapi_app.dependency_overrides[deps.get_settings] = lambda: wire_settings
    deps._embedder = stub

    with TestClient(fastapi_app) as client:
        r = client.get("/api/notes?status=kept")
        body = r.json()
        merged_row = next(n for n in body["notes"] if n["note_id"] == mid)
        check("kept list shows only the merged note",
              [n["note_id"] for n in body["notes"]] == [mid], r.text[:100])
        check("merged note reports how many it absorbed",
              merged_row["merged_count"] == 2, str(merged_row.get("merged_count")))
        check("payload reports the superseded count for the PWA toggle",
              body["superseded_count"] == 2, str(body.get("superseded_count")))
        r = client.get("/api/notes?status=superseded")
        rows = r.json()["notes"]
        check("superseded list is readable and points at the survivor",
              {n["note_id"] for n in rows} == {n1, n2}
              and all(n["merged_into"] == mid for n in rows), r.text[:120])
        r = client.get("/api/notes?status=bogus")
        check("bad status still rejected", r.status_code == 400, r.text[:80])
    fastapi_app.dependency_overrides.clear()

print()
if failures:
    print(f"FAILED: {failures}")
    sys.exit(1)
print("ALL CHECKS PASSED")
