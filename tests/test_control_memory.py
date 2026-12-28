"""Read-only memory views of the control sidecar: synthetic ledger, receipts and sidecar only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from conftest import AccessTeam
from quoth import __version__, sidecar
from quoth.control.api import PREFIX, ControlApp
from quoth.control.memory import MemoryViews, connect_ro
from quoth.episodes import Episodes
from quoth.ledger import core as ledger
from quoth.ledger.compile import publish_core
from quoth.prefetch_log import PrefetchLog

SENTINEL = "PRIVATE_SENTINEL_NOTE_TEXT"


def call(app, path, method="GET", body=None, token=None):
    data = b"" if body is None else json.dumps(body).encode()
    headers = {}

    def respond(status, fields):
        headers["status"] = int(status[:3])
        headers.update(dict(fields))
    env = {"PATH_INFO": path, "REQUEST_METHOD": method, "QUERY_STRING": "",
           "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(data)),
           "wsgi.input": io.BytesIO(data), "HTTP_HOST": "127.0.0.1:17889"}
    if app.access is not None:
        env["HTTP_CF_ACCESS_JWT_ASSERTION"] = AccessTeam.token() if token is None else token
    result = app(env, respond)
    return headers, json.loads(b"".join(result) or b"null")


@pytest.fixture
def state_db(tmp_path):
    path = tmp_path / "state.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, title TEXT,
            parent_session_id TEXT, profile_name TEXT, user_id TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
            active INTEGER NOT NULL, timestamp REAL NOT NULL, content TEXT, display_kind TEXT,
            platform_message_id TEXT, compacted INTEGER NOT NULL DEFAULT 0);
    """)
    db.execute("INSERT INTO sessions(id, source) VALUES ('tg1', 'telegram')")
    db.executemany("INSERT INTO messages(id, session_id, role, active, timestamp, content) VALUES (?,?,?,?,?,?)", [
        (1, "tg1", "user", 1, 1_760_000_000.0, "[Ari] I keep the kayak in the blue shed."),
        (2, "tg1", "assistant", 1, 1_760_000_010.0,
         "The kayak paddles fit on the left rack of the blue shed, next to the life vests."),
    ])
    db.commit()
    db.close()
    return path


@pytest.fixture
def ledger_db(tmp_path):
    """Synthetic ledger: accepted, pending with presort, superseded chain, rejected, imported."""
    path = tmp_path / "ledger.db"
    conn = ledger.open_ledger(path)
    first = ledger.propose(conn, text="Ari keeps the kayak in the blue shed.", kind="environment",
                           origin="assistant_proposal", proposer="assistant", reason="said so")["claim"]["id"]
    ledger.accept(conn, first, note="approved via hermes:tg1:1")
    second = ledger.propose(conn, text="Ari keeps the kayak in the green shed.", kind="environment",
                            origin="assistant_proposal", proposer="assistant", supersedes=first)["claim"]["id"]
    ledger.accept(conn, second)
    tea = ledger.propose(conn, text="Ari prefers mint tea after lunch.", kind="preference",
                         origin="assistant_proposal", proposer="assistant")["claim"]["id"]
    ledger.suggest(conn, tea, action="accept", by="assistant", note="matches chat")
    dup = ledger.propose(conn, text="The kayak lives in the green shed.", kind="environment",
                         origin="assistant_proposal", proposer="assistant")["claim"]["id"]
    ledger.suggest(conn, dup, action="duplicate", by="assistant", duplicate_of=second)
    imported = ledger.propose(conn, text="Likes long walks by the canal.", kind="unclassified",
                            origin="imported", proposer="builtin_memory")["claim"]["id"]
    gone = ledger.propose(conn, text="Ari owns a red bicycle.", kind="person",
                          origin="assistant_proposal", proposer="assistant")["claim"]["id"]
    ledger.reject(conn, gone, note="not true")
    yield path, conn, {"first": first, "second": second, "tea": tea, "dup": dup, "imported": imported,
                       "gone": gone}
    conn.close()


@pytest.fixture
def control(tmp_path, ledger_db):
    path, conn, ids = ledger_db
    core_dir = tmp_path / "core"
    publish_core(conn, core_dir)
    receipts = tmp_path / "nightly" / "receipts"
    receipts.mkdir(parents=True)
    memory = MemoryViews(ledger_path=path, core_dir=core_dir, nightly_receipts=receipts)
    app = ControlApp(access=AccessTeam.verifier(), memory=memory)
    return app, ids, receipts


ROUTES = [("POST", "/memory/claims", {}), ("GET", "/memory/claims/1", None), ("GET", "/memory/queue", None),
          ("GET", "/memory/core", None), ("GET", "/memory/core/versions/1", None),
          ("POST", "/memory/ask", {"text": "kayak"}), ("POST", "/memory/episodes", {"query": "kayak"}),
          ("GET", "/memory/sidecar", None), ("GET", "/memory/refresh", None), ("GET", "/memory/sources", None)]


def test_every_memory_route_requires_access(control):
    app, _, _ = control
    expired = AccessTeam.token(iat=int(time.time()) - 7200, nbf=None, exp=int(time.time()) - 3600)
    for method, route, body in ROUTES:
        for supplied, status in (("", 401), ("forged", 403), (expired, 403),
                                 (AccessTeam.token(aud=["another-app"]), 403)):
            headers, out = call(app, PREFIX + route, method, body, token=supplied)
            assert headers["status"] == status, route
            assert headers["Cache-Control"] == "no-store" and "kayak" not in json.dumps(out)
            assert out["error"]["code"].startswith("access_")
    down = ControlApp(access=AccessTeam.verifier(lambda url, timeout: b"down"), memory=app.memory)
    for method, route, body in ROUTES:
        headers, out = call(down, PREFIX + route, method, body)
        assert headers["status"] == 503 and out["error"]["code"] == "access_keys_unavailable", route
    # Fixed route table: wrong method, unknown route, traversal and query strings are 404.
    for method, route in (("GET", "/memory/claims"), ("POST", "/memory/queue"), ("DELETE", "/memory/claims/1"),
                          ("POST", "/memory/claims/1"), ("GET", "/memory/claims/0"), ("GET", "/memory/../status"),
                          ("GET", "/memory/claims/1/accept"), ("POST", "/memory/accept")):
        assert call(app, PREFIX + route, method, {} if method == "POST" else None)[0]["status"] in (404, 400)
    env_query = call(app, PREFIX + "/memory/queue")
    assert env_query[0]["status"] == 200


def test_no_write_routes_exist(control):
    app, ids, _ = control
    for action in ("accept", "reject", "edit", "forget", "apply", "suggest", "undo", "review"):
        for method in ("POST", "DELETE", "PUT"):
            for route in (f"/memory/{action}", f"/memory/claims/{ids['tea']}/{action}"):
                assert call(app, PREFIX + route, method, {})[0]["status"] == 404


def test_claims_table_filters_search_and_paging(control):
    app, ids, _ = control
    _, out = call(app, PREFIX + "/memory/claims", "POST", {})
    assert out["total"] == 6 and [c["id"] for c in out["items"]] == sorted(ids.values(), reverse=True)
    assert out["ledger_totals"] == {"accepted": 2, "pending": 3, "rejected": 1}
    row = next(c for c in out["items"] if c["id"] == ids["tea"])
    assert row["suggestion"] == "accept" and row["authority"] == "assistant" and "evidence_quote" not in row
    by = lambda **f: {c["id"] for c in call(app, PREFIX + "/memory/claims", "POST", f)[1]["items"]}
    assert by(status="pending") == {ids["tea"], ids["dup"], ids["imported"]}
    assert by(status="accepted") == {ids["first"], ids["second"]}  # first is accepted but superseded
    assert by(status="current") == {ids["second"], ids["tea"], ids["dup"], ids["imported"]}
    assert by(status="rejected") == {ids["gone"]}
    assert by(authority="imported") == {ids["imported"]}
    assert by(authority="owner") == set()
    assert by(kind="preference") == {ids["tea"]}
    assert by(q="kayak shed") == {ids["first"], ids["second"], ids["dup"]}
    assert by(q="green shed", status="pending") == {ids["dup"]}
    _, page = call(app, PREFIX + "/memory/claims", "POST", {"limit": 2, "offset": 2})
    assert page["total"] == 6 and len(page["items"]) == 2
    for bad in ({"status": "all"}, {"kind": "x"}, {"authority": "everyone"}, {"limit": 0}, {"limit": 101},
                {"offset": -1}, {"q": "x" * 201}, {"limit": "5"}, {"extra": 1}):
        assert call(app, PREFIX + "/memory/claims", "POST", bad)[0]["status"] == 400, bad


def test_claim_detail_has_chain_suggestion_and_full_history(control):
    app, ids, _ = control
    headers, out = call(app, PREFIX + f"/memory/claims/{ids['first']}")
    assert headers["status"] == 200
    c = out["claim"]
    assert c["origin"] == "assistant_proposal" and c["quote_verified"] == 0
    assert c["superseded_by"] == ids["second"] and c["valid_to"] and c["review_note"].startswith("approved via")
    assert [e["action"] for e in out["events"]] == ["proposed", "accepted", "superseded"]
    assert out["events"][0]["detail"]["kind"] == "environment"
    assert out["events"][2]["detail"] == {"by": ids["second"]}
    assert [(x["id"], x.get("self", False)) for x in out["chain"]] == [(ids["first"], True), (ids["second"], False)]
    second = call(app, PREFIX + f"/memory/claims/{ids['second']}")[1]
    assert [x["id"] for x in second["chain"]] == [ids["first"], ids["second"]]
    tip = call(app, PREFIX + f"/memory/claims/{ids['dup']}")[1]["suggestion"]
    assert tip["action"] == "duplicate" and tip["duplicate_of"] == ids["second"]
    assert call(app, PREFIX + "/memory/claims/999")[0]["status"] == 404


def _unreviewed(conn, text, now="2020-01-01T00:00:00.000Z"):
    """Added from the owner's verified words, not reviewed: accepted at once."""
    return ledger.propose(conn, text=text, kind="taste", origin="owner_statement", proposer="job",
                          evidence_quote=text, evidence_locator="hermes:tg1:1",
                          verifier=lambda loc, q: True, auto=True, now=now)["claim"]["id"]


def test_claims_open_on_added_this_week_with_an_unreviewed_filter(control, ledger_db):
    app, ids, _ = control
    _, conn, _ = ledger_db
    old = _unreviewed(conn, "Likes rye bread from the corner bakery.")  # recorded in 2020
    fresh = _unreviewed(conn, "Likes oat milk in coffee.", now=ledger._now())
    rows = lambda **f: call(app, PREFIX + "/memory/claims", "POST", f)[1]  # noqa: E731
    week = rows(added="week")
    assert fresh in {c["id"] for c in week["items"]} and old not in {c["id"] for c in week["items"]}
    assert ids["tea"] in {c["id"] for c in week["items"]}  # the fixture's own claims were recorded just now
    assert week["counts"] == {"unreviewed": 2, "added_week": week["total"]}
    assert [c["id"] for c in rows(review="unreviewed")["items"]] == [fresh, old]
    assert [c["id"] for c in rows(review="unreviewed", added="week")["items"]] == [fresh]
    flags = {c["id"]: c["unreviewed"] for c in rows()["items"]}
    assert flags[fresh] and flags[old] and not flags[ids["second"]] and not flags[ids["tea"]]
    for bad in ({"added": "today"}, {"review": "reviewed"}, {"added": 7}):
        assert call(app, PREFIX + "/memory/claims", "POST", bad)[0]["status"] == 400, bad


def test_queue_counts_what_was_added_without_review(control, ledger_db):
    app, _, _ = control
    _, conn, _ = ledger_db
    assert call(app, PREFIX + "/memory/queue")[1]["unreviewed"] == 0
    _unreviewed(conn, "Likes rye bread from the corner bakery.")
    assert call(app, PREFIX + "/memory/queue")[1]["unreviewed"] == 1


def test_claim_detail_carries_the_quote_and_where_from(control, ledger_db):
    app, ids, _ = control
    _, conn, _ = ledger_db
    claim_id = _unreviewed(conn, "Likes rye bread from the corner bakery.")
    c = call(app, PREFIX + f"/memory/claims/{claim_id}")[1]["claim"]
    assert c["evidence_quote"] == "Likes rye bread from the corner bakery." and c["evidence_locator"] == "hermes:tg1:1"
    assert c["auto_accepted"] == 1 and c["reviewed_at"] is None and c["quote_verified"] == 1
    assert c["valid_from"] and c["recorded_at"]


def test_queue_grouped_by_presort_with_counts(control):
    app, ids, _ = control
    _, out = call(app, PREFIX + "/memory/queue")
    assert out["pending"] == 3
    assert out["counts"] == {"accept": 1, "duplicate": 1, "covered": 0, "reject": 0, "stale": 0, "keep": 0,
                             "none": 1}
    assert [c["id"] for c in out["groups"]["accept"]] == [ids["tea"]]
    assert [c["id"] for c in out["groups"]["none"]] == [ids["imported"]]
    assert out["groups"]["duplicate"][0]["suggestion"]["duplicate_of"] == ids["second"]
    assert not out["truncated"]
    # The digest plan and topics, as the assistant walks them in chat; read-only, no stamps leak.
    assert out["plan"] == {"cleanup": 1, "to_read": 2, "unsorted": 1, "round_size": 10, "rounds": 1}
    assert [t["topic"] for t in out["topics"]] == ["Other"] and out["topics"][0]["to_read"] == 2
    assert out["buckets"] == {"duplicate": 1, "covered": 0, "stale": 0, "reject": 0}
    # Positions follow digest numbering: accept, keep, none first, then the clean-up buckets.
    position = {c["id"]: c["position"] for g in out["groups"].values() for c in g}
    assert position == {ids["tea"]: 1, ids["imported"]: 2, ids["dup"]: 3}
    target = out["groups"]["duplicate"][0]["duplicate_target"]
    assert target == {"id": ids["second"], "text": "Ari keeps the kayak in the green shed.",
                      "review_status": "accepted", "kept": True, "kept_id": ids["second"]}


def test_queue_positions_match_the_digest_round(control, ledger_db):
    app, _, _ = control
    _, conn, _ = ledger_db
    _, out = call(app, PREFIX + "/memory/queue")
    group = ledger.digest(conn, topic="Other", limit=50)["group"]["items"]
    position = {c["id"]: c["position"] for g in out["groups"].values() for c in g}
    assert [(i["n"], i["id"]) for i in group] == sorted((n, i) for i, n in position.items())


def test_core_published_live_and_versions(control, ledger_db):
    app, ids, _ = control
    _, out = call(app, PREFIX + "/memory/core")
    assert out["source"] == "published" and out["file"].startswith("core-")
    assert "green shed" in out["text"] and out["live_differs"] is False
    assert len(out["versions"]) == 1 and out["versions"][0]["claims"] == 1
    assert out["claim_ids"] == [ids["second"]]  # the claims behind the published lines, in line order
    version = call(app, PREFIX + f"/memory/core/versions/{out['versions'][0]['id']}")[1]
    assert version["text"] == out["text"]
    assert call(app, PREFIX + "/memory/core/versions/99")[0]["status"] == 404
    # A newer acceptance makes the published core stale; the view says so, without publishing.
    _, conn, _ = ledger_db
    ledger.accept(conn, ids["tea"])
    stale = call(app, PREFIX + "/memory/core")[1]
    assert stale["live_differs"] is True and len(stale["versions"]) == 1
    app.memory.core_dir = None
    live = call(app, PREFIX + "/memory/core")[1]
    assert live["source"] == "live" and "mint tea" in live["text"]
    assert sorted(live["claim_ids"]) == sorted([ids["second"], ids["tea"]])


def test_ledger_is_opened_read_only_and_never_blocks_the_writer(control, ledger_db):
    app, ids, _ = control
    path, conn, _ = ledger_db
    reader = connect_ro(path)
    try:
        assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("UPDATE claims SET review_note = 'x'")
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM claims").fetchone()
        # The live sidecar keeps writing while a page read transaction is open (WAL).
        ledger.propose(conn, text="Synthetic write during a read.", kind="pointer", origin="assistant_proposal",
                       proposer="assistant")
        reader.execute("COMMIT")
    finally:
        reader.close()
    uri_only = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            uri_only.execute("INSERT INTO ledger_events(action, actor) VALUES ('x', 'y')")
    finally:
        uri_only.close()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = (hashlib.sha256(path.read_bytes()).hexdigest(),
              conn.execute("SELECT max(id) FROM ledger_events").fetchone()[0],
              conn.execute("PRAGMA data_version").fetchone()[0])
    for method, route, body in ROUTES:
        call(app, PREFIX + route, method, body)
    call(app, PREFIX + f"/memory/claims/{ids['dup']}")
    call(app, PREFIX + "/memory/claims", "POST", {"q": "kayak", "status": "current"})
    after = (hashlib.sha256(path.read_bytes()).hexdigest(),
             conn.execute("SELECT max(id) FROM ledger_events").fetchone()[0],
             conn.execute("PRAGMA data_version").fetchone()[0])
    assert before == after


def test_a_ledger_not_upgraded_yet_is_unavailable(ledger_db):
    path, conn, _ = ledger_db
    conn.execute("DELETE FROM ledger_migrations WHERE version = 7")
    conn.commit()
    app = ControlApp()
    app.memory.ledger_path = path
    for method, route, body in ROUTES[:3]:  # the views read from the file
        headers, out = call(app, PREFIX + route, method, body)
        assert headers["status"] == 503 and out["error"]["code"] == "ledger_unavailable", route


def test_unconfigured_sources_say_so(tmp_path):
    app = ControlApp()
    expected = {"/memory/claims": "ledger_unconfigured", "/memory/queue": "ledger_unconfigured",
                "/memory/core": "core_unconfigured", "/memory/ask": "sidecar_unconfigured",
                "/memory/episodes": "sidecar_unconfigured", "/memory/refresh": "receipts_unconfigured"}
    for method, route, body in ROUTES:
        if route in expected:
            headers, out = call(app, PREFIX + route, method, body)
            assert headers["status"] == 503 and out["error"]["code"] == expected[route], route
    assert call(app, PREFIX + "/memory/sources")[1] == {"ledger": False, "ledger_via": None, "core_dir": False,
                                                         "sidecar": False, "nightly_receipts": False,
                                                         "heartbeat": False}
    app.memory.ledger_path = tmp_path / "absent.db"
    assert call(app, PREFIX + "/memory/queue")[1]["error"]["code"] == "ledger_unavailable"
    assert not (tmp_path / "absent.db").exists()  # mode=ro never creates a file
    app.memory.sidecar_socket = tmp_path / "absent.sock"
    assert call(app, PREFIX + "/memory/ask", "POST", {"text": "kayak"})[1]["error"]["code"] == "sidecar_unavailable"


@pytest.fixture
def quoth_socket(tmp_path, ledger_db, state_db):
    path, _, _ = ledger_db
    episodes = Episodes(tmp_path / "episodes.db", model="hash-ngram")
    episodes.ingest(state_db)
    episodes.embed(100)
    app = sidecar.Quoth(ledger_path=path, state_db=state_db, model="hash-ngram", episodes=episodes,
                            episode_min_score=0.0, episodes_prefetch=True)
    short = Path(tempfile.mkdtemp(prefix="mn"))
    server = sidecar.SidecarServer(short / "s.sock", app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield app, server.socket_path
    server.shutdown()
    server.server_close()
    app.close()
    shutil.rmtree(short, ignore_errors=True)


def test_ask_is_the_sidecars_evidence_dry_run(control, quoth_socket, monkeypatch):
    app, ids, _ = control
    mn, socket_path = quoth_socket
    app.memory.sidecar_socket = socket_path
    logged = []
    monkeypatch.setattr(mn, "prefetch_log", SimpleNamespace(write=logged.append, close=lambda: None))
    headers, out = call(app, PREFIX + "/memory/ask", "POST", {"text": "where is the kayak shed"})
    assert headers["status"] == 200
    assert [c["id"] for c in out["memories"]] == [ids["second"]]  # accepted + current only
    assert out["memories"][0]["reviewed"] is True and out["memories"][0]["since"]
    # This sidecar has no vault: the notes are empty and say why, the memories still show.
    assert out["notes"] == [] and out["notes_error"] == "evidence_unconfigured"
    assert logged == [], "the page's question was logged as the assistant's tool use"
    assert call(app, PREFIX + "/memory/ask", "POST", {"text": ""})[0]["status"] == 400
    assert call(app, PREFIX + "/memory/ask", "POST", {"text": "x" * 2049})[0]["status"] == 400
    assert call(app, PREFIX + "/memory/ask", "POST", {"text": "kayak", "dry_run": False})[0]["status"] == 400
    _, found = call(app, PREFIX + "/memory/episodes", "POST", {"query": "kayak paddles", "k": 3})
    assert found["hits"][0]["locator"] == "hermes:tg1:2" and "left rack" in found["hits"][0]["text"]
    assert "Not the owner's" in found["answer_use"]
    assert call(app, PREFIX + "/memory/episodes", "POST", {"query": "kayak", "k": 21})[0]["status"] == 400
    health = call(app, PREFIX + "/memory/sidecar")[1]
    assert health["ledger"]["pending"] == 3 and health["episodes"]["messages"] == 1
    assert health["page_version"] == __version__ and health["core_picks"]["status"] == "green"


def test_ask_projects_the_notes_the_assistant_would_get(control, quoth_socket):
    app, ids, _ = control
    mn, socket_path = quoth_socket
    app.memory.sidecar_socket = socket_path

    def fake_evidence(body):
        assert body == {"query": "kayak", "dry_run": True}
        return {"memories": [{"id": 7, "kind": "environment", "authority": "assistant", "text": "t", "since": "2026-01-02",
                              "reviewed": False, "secret_field": "x"}],
                "hits": [{"locator": "PROJECTS/Garden.md:1-3", "note_date": "2026-01-02", "text": "n" * 1800, "path": "PROJECTS/Garden.md"}],
                "provenance": {"snapshot_id": "s"}}
    mn.evidence_bundle = fake_evidence
    out = call(app, PREFIX + "/memory/ask", "POST", {"text": "kayak"})[1]
    assert out["notes_error"] is None
    assert out["memories"] == [{"id": 7, "kind": "environment", "authority": "assistant", "text": "t", "since": "2026-01-02",
                                "reviewed": False, "label": None}]
    assert out["notes"] == [{"locator": "PROJECTS/Garden.md:1-3", "note_date": "2026-01-02", "text": "n" * 1800}]


def test_the_pages_version_shows_without_the_sidecar(control, tmp_path):
    app, _, _ = control

    def health():
        headers, out = call(app, PREFIX + "/memory/sidecar")
        assert headers["status"] == 200
        return out
    assert health() == {"page_version": __version__, "error": "sidecar_unconfigured"}
    app.memory.sidecar_socket = tmp_path / "absent.sock"
    assert health() == {"page_version": __version__, "error": "sidecar_unavailable"}


def test_sidecar_calls_are_single_flight(control, quoth_socket):
    app, _, _ = control
    _, socket_path = quoth_socket
    app.memory.sidecar_socket = socket_path
    assert app.memory.sidecar_slot.acquire(blocking=False)
    try:
        headers, out = call(app, PREFIX + "/memory/ask", "POST", {"text": "kayak"})
        assert headers["status"] == 429 and out["error"] == {"code": "busy", "retryable": True}
    finally:
        app.memory.sidecar_slot.release()


def test_the_sidecars_health_answers_while_ask_is_running(control, quoth_socket):
    app, _, _ = control
    _, socket_path = quoth_socket
    app.memory.sidecar_socket = socket_path
    assert app.memory.sidecar_slot.acquire(blocking=False)  # the slot a running Ask holds
    try:
        headers, out = call(app, PREFIX + "/memory/sidecar")
        assert headers["status"] == 200 and "error" not in out and out["ledger"]
    finally:
        app.memory.sidecar_slot.release()


def test_refresh_history_is_an_allowlist(control):
    app, _, receipts = control
    good = {"schema": "quoth-nightly/v1", "receipt_id": "20261026T020000Z-aaaaaaaaaaaa", "outcome": "SWITCH",
            "gate_mode": "content", "reasons": [], "seconds": {"build": 120.5, "eval": 30.25, "self_check": 2},
            "gold_drift": {"renamed": 2, "stale": 1, "ids": ["q-1"]},
            "recorded_at": "2026-10-26T02:05:00Z", "old": {"db": f"/x/{SENTINEL}.db"},
            "candidate": f"/x/{SENTINEL}.db", "lost_gold_ids": [SENTINEL],
            "excused_lost_gold": {"private": [{"id": SENTINEL, "reason": "gold_note_changed"}]},
            "serving_quality": {"status": "ok", "note": SENTINEL}}
    held = {"schema": "quoth-nightly/v1", "receipt_id": "20261027T020000Z-bbbbbbbbbbbb", "outcome": "HOLD",
            "gate_mode": "code", "reasons": ["private_hit@10_regressed", f"{SENTINEL} with spaces"],
            "seconds": {"build": 10, "bad": "x"}, "recorded_at": "2026-10-27T02:05:00Z"}
    (receipts / "20261026T020000Z-aaaaaaaaaaaa.json").write_text(json.dumps(good))
    (receipts / "20261027T020000Z-bbbbbbbbbbbb.json").write_text(json.dumps(held))
    (receipts / "quality-20261027.json").write_text(json.dumps({"schema": "other", "text": SENTINEL}))
    (receipts / "broken.json").write_text("{not json")
    outside = receipts.parent / "outside.json"
    outside.write_text(json.dumps({**good, "receipt_id": "outside"}))
    os.symlink(outside, receipts / "zz-link.json")
    (receipts.parent / "heartbeat.json").write_text(json.dumps({
        "schema": "quoth-heartbeat/v1", "checked_at": "2026-10-27T02:06:00Z", "status": "red",
        "reasons": ["last_run_hold"], "max_fresh_age_hours": 36.0, "max_run_age_hours": 26.0,
        "fresh_as_of": "2026-10-26T02:05:00Z", "fresh_age_hours": 24.0,
        "serving": {"db": f"/x/{SENTINEL}.db", "frozen_at": "2026-10-26T02:00:00Z", "age_hours": 24.1},
        "last_run": {"receipt_id": held["receipt_id"], "outcome": "HOLD", "reasons": ["x"],
                     "recorded_at": held["recorded_at"], "age_hours": 0.02}}))
    headers, out = call(app, PREFIX + "/memory/refresh")
    assert headers["status"] == 200
    assert SENTINEL not in json.dumps(out)
    assert [r["receipt_id"] for r in out["receipts"]] == [held["receipt_id"], good["receipt_id"]]
    newest, older = out["receipts"]
    assert newest["outcome"] == "HOLD" and newest["gate_mode"] == "code"
    assert newest["reasons"] == ["private_hit@10_regressed"] and newest["seconds"] == {"build": 10}
    assert older["gold_drift"] == {"renamed": 2, "stale": 1} and older["total_seconds"] == 152.8
    hb = out["heartbeat"]
    assert hb["status"] == "red" and hb["reasons"] == ["last_run_hold"]
    assert hb["serving"] == {"frozen_at": "2026-10-26T02:00:00Z", "age_hours": 24.1}
    assert hb["last_run"]["outcome"] == "HOLD"
    (receipts.parent / "heartbeat.json").write_text(json.dumps({"schema": "nope"}))
    assert call(app, PREFIX + "/memory/refresh")[1]["heartbeat"] == {"state": "invalid"}
    (receipts.parent / "heartbeat.json").unlink()
    assert call(app, PREFIX + "/memory/refresh")[1]["heartbeat"] == {"state": "unavailable"}


# ------------------------------------------------------------------ socket mode (deployed shape)

@pytest.fixture
def socket_mode(tmp_path, control, ledger_db, state_db):
    """Control process with no ledger file: the sidecar serves the ledger and core views."""
    app, ids, receipts = control
    path, _, _ = ledger_db
    mn = sidecar.Quoth(ledger_path=path, state_db=state_db, model="hash-ngram",
                           core_dir=tmp_path / "core")
    short = Path(tempfile.mkdtemp(prefix="mn"))
    server = sidecar.SidecarServer(short / "s.sock", mn)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    remote = ControlApp(memory=MemoryViews(
        sidecar_socket=server.socket_path, nightly_receipts=receipts))
    yield app, remote, ids
    server.shutdown()
    server.server_close()
    mn.close()
    shutil.rmtree(short, ignore_errors=True)


def test_socket_mode_matches_direct_reads(socket_mode):
    direct, remote, ids = socket_mode
    assert remote.memory._remote()
    sources = call(remote, PREFIX + "/memory/sources")[1]
    assert sources["ledger"] is True and sources["ledger_via"] == "sidecar"
    for method, route, body in [("POST", "/memory/claims", {}),
                                ("POST", "/memory/claims", {"status": "pending", "q": "kayak"}),
                                ("GET", f"/memory/claims/{ids['second']}", None),
                                ("GET", "/memory/queue", None), ("GET", "/memory/core", None),
                                ("GET", "/memory/core/versions/1", None)]:
        want = call(direct, PREFIX + route, method, body)
        got = call(remote, PREFIX + route, method, body)
        assert got[0]["status"] == want[0]["status"] == 200, route
        assert got[1] == want[1], route
    # Errors keep their status and code across the socket.
    headers, out = call(remote, PREFIX + "/memory/claims/999")
    assert headers["status"] == 404 and out["error"]["code"] == "claim_unknown"
    headers, out = call(remote, PREFIX + "/memory/claims", "POST", {"status": "bogus"})
    assert headers["status"] == 400 and out["error"]["code"] == "invalid_filter"


def test_socket_mode_never_writes_the_ledger(socket_mode, ledger_db):
    _, remote, _ = socket_mode
    _, conn, _ = ledger_db
    before = conn.execute("SELECT count(*) FROM claims").fetchone()
    events = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
    for route in ("/memory/queue", "/memory/core"):
        call(remote, PREFIX + route)
    call(remote, PREFIX + "/memory/claims", "POST", {})
    assert tuple(conn.execute("SELECT count(*) FROM claims").fetchone()) == tuple(before)
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == events


def test_sidecar_ledger_view_route_refuses_anything_else(socket_mode):
    from quoth.control.memory import MemoryViewError
    _, remote, _ = socket_mode
    for body in ({"view": "apply"}, {"view": "claim", "id": "1"}, {"view": "claims", "filters": []}):
        with pytest.raises(MemoryViewError) as err:
            remote.memory._sidecar("POST", "/v1/ledger-view", body, single_flight=False)
        assert err.value.status == 400


def test_health_is_open_and_the_lab_is_gone():
    app = ControlApp(memory=MemoryViews())
    headers, out = call(app, "/health")
    assert headers["status"] == 200 and out == {"status": "ready"}
    for route in ("/status", "/lab/operators", "/lab/pipelines/production", "/memory/recall"):
        assert call(app, PREFIX + route)[0]["status"] == 404, route


def test_control_cli_has_no_lab_flags(tmp_path):
    from quoth.control.__main__ import main
    with pytest.raises(SystemExit):
        main(["--snapshot", str(tmp_path / "x.db")])


def test_a_memorys_last_lookup_comes_from_the_prefetch_log(tmp_path, quoth_socket, ledger_db):
    """The newest `tool` record that returned the memory, within the log's retention; no row with the log off."""
    mn, socket_path = quoth_socket
    ids = ledger_db[2]
    page = ControlApp(memory=MemoryViews(sidecar_socket=socket_path))
    claim = lambda ident: call(page, PREFIX + "/memory/claims/%d" % ident)[1]
    assert "lookup" not in claim(ids["second"])  # the log is off

    mn.prefetch_log = PrefetchLog(tmp_path / "log", days=30)
    mn.prefetch_log.flush()
    assert claim(ids["second"])["lookup"] == {"at": None, "days": 30}

    def day_file(ago, *records):
        day = datetime.now(timezone.utc).date() - timedelta(days=ago)
        with (tmp_path / "log" / f"prefetch-{day.isoformat()}.jsonl").open("a") as out:
            out.writelines(json.dumps(r, separators=(",", ":")) + "\n" for r in records)

    def tool(ts, *memories):
        return {"type": "tool", "ts": ts, "tool": "evidence_bundle", "memories": list(memories)}

    day_file(40, tool("2000-01-01T00:00:00.000+00:00", ids["second"]))  # older than the log keeps
    assert claim(ids["second"])["lookup"]["at"] is None
    day_file(9, tool("2001-02-03T00:00:00.000+00:00", ids["second"]))
    day_file(3, tool("2001-02-04T00:00:00.000+00:00", ids["second"], ids["tea"]),
             tool("2001-02-05T00:00:00.000+00:00", ids["second"]),
             {"type": "prefetch", "ts": "2001-02-06T00:00:00.000+00:00", "memories": [ids["second"]]})
    day_file(1, tool("2001-02-07T00:00:00.000+00:00", ids["tea"]))
    with (tmp_path / "log" / f"prefetch-{(datetime.now(timezone.utc).date()).isoformat()}.jsonl").open("a") as out:
        out.write('{"type":"tool","memories":[\n')  # a line cut off mid-write
    assert claim(ids["second"])["lookup"] == {"at": "2001-02-05T00:00:00.000+00:00", "days": 30}

    # The page's own question is a dry run; the assistant's search is what counts, as the sidecar logs it.
    assert call(page, PREFIX + "/memory/ask", "POST", {"text": "where is the kayak shed"})[0]["status"] == 200
    mn.prefetch_log.flush()
    assert claim(ids["second"])["lookup"]["at"] == "2001-02-05T00:00:00.000+00:00"
    # No vault here: the search fails, and the memories are still returned and logged.
    assert mn.call("evidence_bundle", {"query": "where is the kayak shed", "session_id": "s"})[0] == 503
    mn.prefetch_log.flush()
    at = claim(ids["second"])["lookup"]["at"]
    assert datetime.fromisoformat(at).date() == datetime.now(timezone.utc).date()


def test_the_page_waits_as_long_as_the_assistants_own_search():
    from quoth import mcp_server
    assert MemoryViews().sidecar_timeout == mcp_server.SIDECAR_TIMEOUT
