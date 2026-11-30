# Offline checks for the lifecycle status field (D4 #2) and the toolbox
# micro-browse built on it (D4 #3): the shared writer, the MCP filters and
# browse mode, and the PWA-facing HTTP endpoints.
# Run: .venv/Scripts/python -X utf8 scripts/verify_lifecycle.py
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


def expect_tool_error(name: str, fn, needle: str) -> None:
    try:
        fn()
        check(name, False, "no ToolError raised")
    except routes_mcp.ToolError as exc:
        check(name, needle in str(exc), str(exc))


class StubEmbedder:
    """Distinct-but-deterministic vectors so KNN ordering is stable."""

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


# (kind, title, content, lifecycle)
FIXTURES = [
    ("skill", "elkjs 正交路由佈局引擎", "用佈局引擎取代手刻座標的流程圖工具。", "toolbox"),
    ("rule", "選型前先翻工具庫", "工具庫是暫時用不到但可能會用的條目。", "toolbox"),
    ("insight", "雙邊可搜錨點抽查法", "產出保留兩邊都能搜到的錨點才可回溯。", "practiced"),
    ("money", "還沒分流的筆記", "沒有生命週期的一筆。", None),
]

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
    # vec0 tables (chunk_vectors/note_vectors) are created here, not by
    # init_schema — save_note writes note_vectors directly.
    db.ensure_embedding_model(CONN, stub.model_name, stub.dim)
    routes_mcp.get_embedder = lambda conn=None, settings=None: stub

    now = db.utcnow_iso()
    for i, life in enumerate(["toolbox", "practiced", None], start=1):
        CONN.execute(
            "INSERT INTO sources (type, platform, video_id, title, display_title,"
            " url_original, url_normalized, published_at, ingested_at, status,"
            " lifecycle) VALUES ('text','manual',?,?,?,?,?,?,?,'ready',?)",
            (f"txt{i}", f"素材 {i}", f"素材 {i}", f"manual:x{i}", f"manual:x{i}",
             now, now, life),
        )
    CONN.commit()
    note_ids = {}
    for kind, title, content, life in FIXTURES:
        nid = notes.save_note(CONN, kind=kind, title=title, content=content,
                              application="適用情境:測試。", source_ids=[1],
                              embedder=stub)
        note_ids[title] = nid
        if life:
            db.set_lifecycle(CONN, "note", nid, life)

    # --- shared writer (D4 #2, previously untested) -------------------------
    db.set_lifecycle(CONN, "source", 3, "pending")
    check("set_lifecycle writes a source",
          CONN.execute("SELECT lifecycle FROM sources WHERE source_id = 3"
                       ).fetchone()[0] == "pending")
    db.set_lifecycle(CONN, "source", 3, None)
    check("set_lifecycle(None) clears back to unset",
          CONN.execute("SELECT lifecycle FROM sources WHERE source_id = 3"
                       ).fetchone()[0] is None)
    for bad, why in [("archived", "無效值"), ("PRACTICED", "大小寫")]:
        try:
            db.set_lifecycle(CONN, "note", 1, bad)
            check(f"reject {why}", False, "no ValueError")
        except ValueError as exc:
            check(f"reject {why}", "lifecycle 必須是" in str(exc))
    try:
        db.set_lifecycle(CONN, "table", 1, "toolbox")
        check("reject bogus target", False, "no ValueError")
    except ValueError as exc:
        check("reject bogus target", "target" in str(exc))
    try:
        db.set_lifecycle(CONN, "note", 9999, "toolbox")
        check("missing row raises LookupError", False, "no LookupError")
    except LookupError as exc:
        check("missing row raises LookupError", "9999" in str(exc))
    # SQL injection through target is impossible (enum-checked), assert anyway
    try:
        db.set_lifecycle(CONN, "notes; DROP TABLE notes--", 1, None)
        check("target cannot inject SQL", False, "no ValueError")
    except ValueError:
        check("target cannot inject SQL",
              CONN.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 4)

    # --- MCP set_lifecycle maps errors to ToolError -------------------------
    out = routes_mcp._set_lifecycle(CONN, {"target": "note",
                                           "id": note_ids["還沒分流的筆記"],
                                           "lifecycle": "pending"})
    check("mcp set_lifecycle reports the label", "尚未實踐" in out, out)
    expect_tool_error("mcp rejects bad value", lambda: routes_mcp._set_lifecycle(
        CONN, {"target": "note", "id": 1, "lifecycle": "nope"}), "lifecycle 必須是")
    # Message is user-facing (reaches the PWA toast): human wording + an action,
    # no internal note/source jargon (review m6).
    expect_tool_error("mcp rejects missing row", lambda: routes_mcp._set_lifecycle(
        CONN, {"target": "source", "id": 4242, "lifecycle": None}), "找不到這筆素材")
    db.set_lifecycle(CONN, "note", note_ids["還沒分流的筆記"], None)  # restore

    # --- notes: browse mode (no query) --------------------------------------
    rows = notes.browse_by_lifecycle(CONN, "toolbox")
    titles = [r["title"] for r in rows]
    check("browse returns only the toolbox notes, newest first",
          titles == ["選型前先翻工具庫", "elkjs 正交路由佈局引擎"], str(titles))
    check("browse rows carry lifecycle",
          all(r["lifecycle"] == "toolbox" for r in rows))
    try:
        notes.browse_by_lifecycle(CONN, "nope")
        check("browse rejects bad value", False, "no NoteError")
    except notes.NoteError as exc:
        check("browse rejects bad value", "lifecycle 必須是" in str(exc))

    # --- notes: filtered search --------------------------------------------
    hits = notes.search_kept(CONN, stub, "工具庫 選型", lifecycle="toolbox")
    check("filtered search returns only toolbox notes",
          hits and all(h["lifecycle"] == "toolbox" for h in hits),
          str([h["title"] for h in hits]))
    # The unfiltered search must still see the practiced note; the filter is
    # what excludes it — not a ranking accident. NOTE: the query term must be
    # >=3 CJK chars, or the trigram FTS arm cannot match it at all and the
    # assertion would pass vacuously (bit once: "錨點" is 2 chars).
    unfiltered = {h["title"] for h in notes.search_kept(CONN, stub, "可回溯")}
    filtered = {h["title"] for h in
                notes.search_kept(CONN, stub, "可回溯", lifecycle="toolbox")}
    check("filter excludes a note the same query would otherwise return",
          "雙邊可搜錨點抽查法" in unfiltered
          and "雙邊可搜錨點抽查法" not in filtered,
          f"unfiltered={unfiltered} filtered={filtered}")
    try:
        notes.search_kept(CONN, stub, "x", lifecycle="nope")
        check("search rejects bad value", False, "no NoteError")
    except notes.NoteError:
        check("search rejects bad value", True)
    # Unapproved notes must not surface through the lifecycle path. A CANDIDATE
    # is the fixture that actually exercises the FTS arm's status guard: it has
    # an FTS row but no vector, so only that guard can stop it. (The earlier
    # 'dropped' fixture passed for two unrelated reasons — no vector after
    # decide(), and a 2-char query term the trigram arm cannot match: review m1.)
    cand = notes.save_note(CONN, kind="insight", title="候選中的工具庫筆記",
                           content="這筆停在候選層,不該被檢索到。",
                           application="測試。", source_ids=[1])   # no embedder
    # set_lifecycle refuses non-kept notes on purpose (a triage nothing displays
    # would quietly reappear later), so plant the value directly — this fixture
    # models legacy rows, and the check below is about the FTS status guard.
    try:
        db.set_lifecycle(CONN, "note", cand, "toolbox")
        check("candidates cannot be triaged via set_lifecycle", False,
              "no LookupError")
    except LookupError as exc:
        check("candidates cannot be triaged via set_lifecycle",
              "不是「已收錄」狀態" in str(exc), str(exc)[:40])
    CONN.execute("UPDATE notes SET lifecycle = 'toolbox' WHERE note_id = ?",
                 (cand,))
    CONN.commit()
    # The query must match BOTH the candidate and a kept note, or "candidate
    # absent" would just mean "nothing matched at all".
    fts_hits = notes.search_kept(CONN, stub, "工具庫", lifecycle="toolbox")
    check("candidate notes cannot leak through the FTS arm",
          fts_hits and all(h["note_id"] != cand for h in fts_hits),
          str([h["title"] for h in fts_hits]))
    check("candidate notes stay out of browse",
          all(r["note_id"] != cand for r in notes.browse_by_lifecycle(CONN, "toolbox")))
    dropped = notes.save_note(CONN, kind="insight", title="被捨棄的工具庫筆記",
                              content="這筆會被捨棄,不該出現在瀏覽結果。",
                              application="測試。", source_ids=[1], embedder=stub)
    db.set_lifecycle(CONN, "note", dropped, "toolbox")
    notes.decide(CONN, stub, dropped, keep=False)
    browse_after = notes.browse_by_lifecycle(CONN, "toolbox")
    check("dropped notes stay out of browse",
          browse_after and all(r["note_id"] != dropped for r in browse_after),
          str([r["title"] for r in browse_after]))

    # --- MCP search_notes: browse / filter / guards -------------------------
    browse = routes_mcp._search_notes(CONN, SETTINGS, {"lifecycle": "toolbox"})
    check("mcp browse mode lists the toolbox without a query",
          "整份列出" in browse and "elkjs" in browse, browse.splitlines()[0])
    filt = routes_mcp._search_notes(CONN, SETTINGS,
                                    {"query": "工具庫", "lifecycle": "toolbox"})
    check("mcp filtered search labels itself as filtered",
          "已過濾" in filt, filt.splitlines()[0])
    empty = routes_mcp._search_notes(CONN, SETTINGS, {"lifecycle": "pending"})
    check("mcp browse with no matches says which status was empty",
          "尚未實踐" in empty and "沒有" in empty, empty)
    expect_tool_error("mcp search_notes needs query or lifecycle",
                      lambda: routes_mcp._search_notes(CONN, SETTINGS, {}),
                      "query 不可為空")
    expect_tool_error("mcp search_notes rejects bad lifecycle",
                      lambda: routes_mcp._search_notes(
                          CONN, SETTINGS, {"lifecycle": "nope"}), "lifecycle 必須是")

    # --- MCP list_sources: filter + combination -----------------------------
    listing = routes_mcp._list_sources(CONN, {"lifecycle": "toolbox"})
    check("list_sources filters to one status",
          "素材 1" in listing and "素材 2" not in listing,
          listing.splitlines()[0])
    check("list_sources header names the filter", "工具庫" in listing.splitlines()[0])
    check("list_sources unfiltered still shows everything",
          all(f"素材 {i}" in routes_mcp._list_sources(CONN, {}) for i in (1, 2, 3)))
    combo = routes_mcp._list_sources(CONN, {"lifecycle": "toolbox",
                                            "since_days": 1})
    check("lifecycle combines with since_days", "素材 1" in combo, combo.splitlines()[0])
    # Deterministic boundary: 素材 2 (practiced) is aged 10 days, so the two
    # windows must disagree. The previous form was `A or not A` — it could only
    # fail by crashing (review M2a).
    CONN.execute("UPDATE sources SET ingested_at = datetime('now','-10 days')"
                 " WHERE source_id = 2")
    CONN.commit()
    check("since_days actually narrows within one lifecycle",
          "素材 2" not in routes_mcp._list_sources(
              CONN, {"lifecycle": "practiced", "since_days": 3})
          and "素材 2" in routes_mcp._list_sources(
              CONN, {"lifecycle": "practiced", "since_days": 30}))
    expect_tool_error("list_sources rejects bad lifecycle",
                      lambda: routes_mcp._list_sources(CONN, {"lifecycle": "x"}),
                      "lifecycle 必須是")
    CONN.close()

# --- HTTP surface the PWA actually calls ------------------------------------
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
    c = db.connect(wire_settings.db_path)
    db.init_schema(c)
    db.ensure_embedding_model(c, "stub-model", 4)
    now = db.utcnow_iso()
    c.execute(
        "INSERT INTO sources (type, platform, video_id, title, url_original,"
        " url_normalized, published_at, ingested_at, status)"
        " VALUES ('text','manual','t1','素材','manual:t1','manual:t1',?,?,'ready')",
        (now, now))
    stub = StubEmbedder()
    nid = notes.save_note(c, kind="skill", title="HTTP 測試筆記",
                          content="內容。", application="應用。",
                          source_ids=[1], embedder=stub)
    # A second, never-triaged note: without it the `unset` assertion below is
    # [] == [] and would pass even if the IS NULL branch were broken (review M2b).
    nid_unset = notes.save_note(c, kind="rule", title="沒分流的筆記",
                                content="內容。", application="應用。",
                                source_ids=[1], embedder=stub)
    c.close()

    from app.main import app as fastapi_app
    fastapi_app.dependency_overrides[deps.get_settings] = lambda: wire_settings
    deps._embedder = stub

    with TestClient(fastapi_app) as client:
        r = client.patch(f"/api/notes/{nid}/lifecycle", json={"lifecycle": "toolbox"})
        check("PATCH note lifecycle 200",
              r.status_code == 200 and r.json()["lifecycle"] == "toolbox", r.text[:80])
        r = client.patch(f"/api/notes/{nid}/lifecycle", json={"lifecycle": "bogus"})
        check("PATCH note bad value -> 400", r.status_code == 400, r.text[:80])
        r = client.patch("/api/notes/4242/lifecycle", json={"lifecycle": None})
        check("PATCH missing note -> 404", r.status_code == 404, r.text[:60])
        r = client.patch("/api/videos/1/lifecycle", json={"lifecycle": "practiced"})
        check("PATCH source lifecycle 200", r.status_code == 200, r.text[:80])
        r = client.patch("/api/videos/999/lifecycle", json={"lifecycle": "practiced"})
        check("PATCH missing source -> 404", r.status_code == 404, r.text[:60])
        # A client that omits the field or misspells it must NOT get a 200 with
        # the status silently cleared (audit L1).
        r = client.patch(f"/api/notes/{nid}/lifecycle", json={})
        check("PATCH with empty body is rejected, not a silent clear",
              r.status_code == 422, r.text[:80])
        r = client.patch(f"/api/notes/{nid}/lifecycle", json={"lifecyle": "toolbox"})
        check("PATCH with a misspelled field is rejected",
              r.status_code == 422, r.text[:80])
        check("the silent-clear attempts left the status intact",
              {n["note_id"]: n["lifecycle"] for n in
               client.get("/api/notes?status=kept").json()["notes"]}[nid]
              == "toolbox")
        r = client.patch(f"/api/notes/{nid}/lifecycle", json={"lifecycle": None})
        check("explicit null still clears",
              r.status_code == 200 and r.json()["lifecycle"] is None, r.text[:80])
        client.patch(f"/api/notes/{nid}/lifecycle", json={"lifecycle": "toolbox"})

        r = client.get("/api/notes?status=kept&lifecycle=toolbox")
        check("GET notes filtered by lifecycle",
              [n["note_id"] for n in r.json()["notes"]] == [nid], r.text[:100])
        r = client.get("/api/notes?status=kept&lifecycle=practiced")
        check("GET notes filter excludes non-matching",
              r.json()["notes"] == [], r.text[:80])
        r = client.get("/api/notes?status=kept&lifecycle=unset")
        check("GET notes lifecycle=unset lists only the untriaged one",
              [n["note_id"] for n in r.json()["notes"]] == [nid_unset],
              r.text[:120])
        r = client.get("/api/notes?status=kept")
        check("no filter lists both",
              {n["note_id"] for n in r.json()["notes"]} == {nid, nid_unset},
              r.text[:120])
        r = client.get("/api/notes?status=kept&lifecycle=nope")
        check("GET notes bad lifecycle -> 400", r.status_code == 400, r.text[:80])
        r = client.get("/api/notes?status=kept")
        by_id = {n["note_id"]: n for n in r.json()["notes"]}
        check("GET notes payload carries lifecycle (PWA badge needs it)",
              by_id[nid].get("lifecycle") == "toolbox"
              and by_id[nid_unset].get("lifecycle") is None, r.text[:100])
        r = client.get("/api/videos")
        check("GET videos payload carries lifecycle",
              r.json()["sources"][0].get("lifecycle") == "practiced", r.text[:120])
    fastapi_app.dependency_overrides.clear()

print()
if failures:
    print(f"FAILED: {failures}")
    sys.exit(1)
print("ALL CHECKS PASSED")
