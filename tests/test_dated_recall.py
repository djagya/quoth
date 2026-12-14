"""Recall adds one bounded bonus to notes written on the dates a query names (`quoth.when` +
`quoth.dated`); it never names them, so the gate judges them as any other hit, and a query
without a date phrase ranks exactly as before. Synthetic vault, hash-ngram vectors."""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import time
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from quoth import recall_defaults, retrieval, serving_cache, sidecar, when
from quoth.db import open_db
from quoth.embed.backends import get_embedder
from quoth.embed.store import embed_chunks
from quoth.evals import InProcessTarget, load_set, run_set
from quoth.evals.format import EvalSet
from quoth.evals.gate import SnapshotScorer, gate_rows, score_dataset
from quoth.evals.format import write_set
from quoth.evidence_service import ReadOnlyEvidence
from quoth.ingest import ingest_vault
from quoth.refresh import sha
from quoth.relevance import Gate
from quoth.serving import ServingSnapshot

from conftest import NOTES, write_vault
from test_retrieval import BUILT_AT, EXTRA

# Morning pages: three with a validated note date (filename == frontmatter created), one without.
DATED = {
    "ME/mornings pages/2026-12-10.md": "---\ncreated: 2026-12-10\n---\n# Morning\n\nRain on the windows,"
                                       " coffee, a long list for the week.\n",
    "ME/mornings pages/2026-12-11.md": "---\ncreated: 2026-12-11\n---\n# Morning\n\nSlept badly; the bakery"
                                       " visit and the river walk.\n",
    "ME/mornings pages/2026-12-12.md": "---\ncreated: 2026-12-12T07:30\n---\n# Morning\n\nCalm start, three"
                                       " pages about the move.\n",
    "ME/mornings pages/2026-12-09.md": "# Morning\n\nNo frontmatter date here, a quiet page.\n",
}
PAGE = "ME/mornings pages/{}.md".format
NOW = datetime(2026, 12, 13, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))  # a Sunday
LATER = datetime(2026, 12, 17, 9, 0, tzinfo=ZoneInfo("Europe/Berlin"))  # "last week" is 7-13 December

# Captured before date ranking: "path:line_start via [named]" per hit, k=6. Dense: from main
# (a5e65b7). Hybrid: from the cosine-plus-bonus fusion with date resolution off.
MAIN_UNDATED = {
    "dense": {
        "tomatoes basil": [
            "PROJECTS/Garden.md:1 dense", "PROJECTS/Long.md:19 dense", "PROJECTS/Long.md:3 dense",
            "ME/mornings pages/2026-12-11.md:4 dense", "ME/mornings pages/2026-12-09.md:1 dense",
            "ME/mornings pages/2026-12-12.md:4 dense",
        ],
        "Voice guide exclamation": [
            "PROJECTS/Voice/Voice guide.md:4 dense", "PROJECTS/Voice/Overview.md:1 dense",
            "Vault Conventions.md:9 dense", "JOURNAL/Session 1.md:1 dense", "Vault Conventions.md:13 dense",
            "ME/mornings pages/2026-12-10.md:4 dense",
        ],
        "what does the tone of voice note say": [
            "PROJECTS/Voice/Voice guide.md:4 dense", "PROJECTS/Voice/Overview.md:1 dense",
            "Vault Conventions.md:13 dense", "ME/mornings pages/2026-12-10.md:4 dense",
            "COPY/Garden copy.md:1 dense", "Vault Conventions.md:9 dense",
        ],
        "Atlas evaluation budget": [
            "PROJECTS/Atlas/Plan.md:1 dense", "WORK/Atlas/Plan.md:1 dense", "JOURNAL/Session 1.md:1 dense",
            "ME/mornings pages/2026-12-09.md:1 dense", "ME/mornings pages/2026-12-10.md:4 dense",
            "PROJECTS/Voice/Voice guide.md:4 dense",
        ],
        "rain coffee morning list": [
            "ME/mornings pages/2026-12-10.md:4 dense", "ME/mornings pages/2026-12-09.md:1 dense",
            "ME/mornings pages/2026-12-12.md:4 dense", "ME/mornings pages/2026-12-11.md:4 dense",
            "ME/morning pages/day1.md:1 dense", "PROJECTS/Voice/Voice guide.md:4 dense",
        ],
        "a quiet morning page": [
            "ME/mornings pages/2026-12-09.md:1 dense", "ME/morning pages/day1.md:1 dense",
            "ME/mornings pages/2026-12-12.md:4 dense", "ME/mornings pages/2026-12-10.md:4 dense",
            "ME/mornings pages/2026-12-11.md:4 dense", "PROJECTS/Long.md:19 dense",
        ],
    },
    "hybrid": {
        "tomatoes basil": [
            "PROJECTS/Garden.md:1 dense+bm25+trigram",
            "PROJECTS/Long.md:3 dense+bm25+trigram",
            "PROJECTS/Long.md:7 dense+bm25+trigram",
            "ME/mornings pages/2026-12-11.md:4 dense",
            "ME/mornings pages/2026-12-09.md:1 dense",
            "ME/mornings pages/2026-12-12.md:4 dense",
        ],
        "Voice guide exclamation": [
            "PROJECTS/Voice/Voice guide.md:4 dense+bm25+trigram+named named",
            "PROJECTS/Voice/Overview.md:1 dense+bm25+trigram",
            "Vault Conventions.md:9 dense",
            "JOURNAL/Session 1.md:1 dense",
            "PROJECTS/Voice/Overview.md:5 dense+bm25+trigram",
            "Vault Conventions.md:13 dense",
        ],
        "what does the tone of voice note say": [
            "PROJECTS/Voice/Voice guide.md:4 dense+bm25+trigram+named named",
            "PROJECTS/Voice/Overview.md:1 dense+bm25+trigram",
            "ME/mornings pages/2026-12-10.md:4 dense+bm25+trigram",
            "PRIVATE/notes.md:1 dense+bm25+trigram",
            "Vault Conventions.md:13 dense",
            "COPY/Garden copy.md:1 dense+bm25+trigram",
        ],
        "Atlas evaluation budget": [
            "PROJECTS/Atlas/Plan.md:1 dense+bm25+trigram",
            "WORK/Atlas/Plan.md:1 dense+bm25+trigram",
            "JOURNAL/Session 1.md:1 dense",
            "ME/mornings pages/2026-12-09.md:1 dense",
            "ME/mornings pages/2026-12-10.md:4 dense",
            "PROJECTS/Voice/Voice guide.md:4 dense",
        ],
        "rain coffee morning list": [
            "ME/mornings pages/2026-12-10.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-09.md:1 dense+bm25+trigram",
            "ME/mornings pages/2026-12-12.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-11.md:4 dense+bm25+trigram",
            "ME/morning pages/day1.md:1 dense+bm25+trigram",
            "PROJECTS/Voice/Voice guide.md:4 dense",
        ],
        "a quiet morning page": [
            "ME/mornings pages/2026-12-09.md:1 dense+bm25+trigram",
            "ME/morning pages/day1.md:1 dense+bm25+trigram",
            "ME/mornings pages/2026-12-12.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-10.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-11.md:4 dense+bm25+trigram",
            "PROJECTS/Long.md:19 dense+bm25",
        ],
    },
}


def _snapshot(tmp_path, files):
    vault = write_vault(tmp_path / "vault", files)
    db_path = tmp_path / "snap.db"
    conn = open_db(db_path)
    ingest_vault(conn, vault)
    embed_chunks(conn, get_embedder("hash-ngram"), batch_size=8)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    db_path.with_suffix(".manifest.json").write_text(json.dumps({
        "db": str(db_path.resolve()), "db_sha256": sha(db_path), "db_bytes": db_path.stat().st_size,
        "status": "frozen_current_vault_candidate", "integrity": "ok", "schema": "validate_evidence_db",
        "built_at": BUILT_AT}))
    return db_path


@pytest.fixture
def snap(tmp_path):
    return _snapshot(tmp_path, {**NOTES, **EXTRA, **DATED})


@pytest.fixture
def berlin(monkeypatch):
    """The server zone pinned to the owner's, for tests that read a time with an offset."""
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(params=["dense", "hybrid"])
def evidence(request, snap):
    ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), retrieval=request.param)
    yield ev
    ev.snapshot.close()


def _ranked(ev, query, k=6, **kw):
    """`retrieval.retrieve` on the evidence's snapshot: [(path, via, named)]."""
    emb = ev.queries.embedder("hash-ngram")
    qvec = np.asarray(emb.embed_query(query), dtype=np.float32)
    with ev.snapshot.lease() as (conn, _):
        st = serving_cache.state(conn)
        out = retrieval.retrieve(st, "hash-ngram", qvec, query, k, mode=ev.retrieval, **kw)
        return [(st.catalog().where(r["chunk_id"])[0], r["via"], r["named"]) for r in out]


def test_undated_queries_rank_as_with_the_date_feature_off(evidence):
    for query, expected in MAIN_UNDATED[evidence.retrieval].items():
        hits = evidence.bundle(query, 6, "hash-ngram", with_scores=True)["hits"]
        assert [f"{h['path']}:{h['line_start']} {h['via']}" + (" named" if h["named"] else "")
                for h in hits] == expected, query


def test_a_date_adds_the_bonus_and_names_nothing(evidence, monkeypatch):
    # Hand-read cosines (hash-ngram): the 2026-12-12 page scores 0.000 against "вчера", the best
    # other hit 0.173. A bonus of 0.2 lifts the page first; its reported cosine stays the real one.
    monkeypatch.setattr(recall_defaults, "DATE_BONUS", 0.2)
    (path, via, named), *rest = _ranked(evidence, "вчера", now=NOW)
    assert path == PAGE("2026-12-12") and "dated" in via and not named
    assert not any("dated" in v for _, v, _ in rest)  # nothing else was written that day
    monkeypatch.setattr(recall_defaults, "DATE_BONUS", 0.1)  # 0.1 is less than the 0.173 gap: it only nudges
    assert _ranked(evidence, "вчера", now=NOW)[0][0] == "PROJECTS/Atlas/Plan.md"


def test_a_topic_with_a_date_keeps_the_topic_hit_on_top(evidence, monkeypatch):
    # Main serves the Atlas plan first for this query; the date may only lift last week's pages behind it.
    hits = _ranked(evidence, "remind me the Atlas budget we discussed last week", now=LATER)
    assert hits[0][0] == "PROJECTS/Atlas/Plan.md" and not any(named for _, _, named in hits)
    assert any("dated" in via for _, via, _ in hits)


def test_prefetch_serves_the_atlas_plan_for_a_topic_with_last_week(snap, tmp_path, monkeypatch):
    # The reviewer's case: the hard prepend of r1-r5 filled the turn's slots with last week's pages.
    monkeypatch.setattr(retrieval, "span", lambda query, now: when.span(query, LATER))
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", evidence=ReadOnlyEvidence(ServingSnapshot(str(snap))),
                        model="hash-ngram", gate=Gate(vault_min_cosine=0.1))
    try:
        out = app.prefetch({"query": "remind me the Atlas budget we discussed last week", "dry_run": True})
        served = [e["locator"].rsplit(":", 1)[0] for e in out["detail"]["evidence"]]
        assert served[0] == "PROJECTS/Atlas/Plan.md"
    finally:
        app.close()


def test_a_dated_note_below_the_floor_is_not_served(snap, tmp_path):
    # A date never passes the gate for a note: the floor judges its real cosine.
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", evidence=ReadOnlyEvidence(ServingSnapshot(str(snap))),
                        model="hash-ngram", gate=Gate(vault_min_cosine=0.99))
    try:
        out = app.prefetch({"query": "what did I write on 11 December 2026", "dry_run": True})
        assert out["detail"]["evidence"] == []
    finally:
        app.close()


def test_dated_notes_stay_inside_the_filter(evidence):
    hits = evidence.bundle("what did I write on December 11, 2026", 6, "hash-ngram", path_prefix="PROJECTS/")["hits"]
    assert hits and all(h["path"].startswith("PROJECTS/") for h in hits)


def test_a_year_in_the_query_nudges_that_years_note(tmp_path):
    pages = {f"ME/mornings pages/{y}-12-11.md": f"---\ncreated: {y}-12-11\n---\n# Morning\n\nThe move to the new flat,"
                                                f" boxes everywhere ({y}).\n" for y in (2025, 2026)}
    ev = ReadOnlyEvidence(ServingSnapshot(str(_snapshot(tmp_path, pages))), retrieval="dense")
    try:
        (path, via, named), *_ = _ranked(ev, "on 11 December 2025 about the move", now=NOW)
        assert path == PAGE("2025-12-11") and "dated" in via and not named
        # Without the year the yearless rule picks 2026-12-11 (today is 2026-12-13).
        assert _ranked(ev, "on 11 December about the move", now=NOW)[0][0] == PAGE("2026-12-11")
    finally:
        ev.snapshot.close()


def test_an_eval_row_resolves_its_dates_against_its_asked_at(snap, tmp_path, monkeypatch, berlin):
    # The runner passes each row's asked_at as "now"; a row without one uses the clock (stubbed here
    # to a day when "yesterday" is no morning page: the eval must not depend on the day it runs).
    class March(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 3, 2, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(retrieval, "datetime", March)
    gold = [{"store": "vault", "match": {"path": PAGE("2026-12-11")}}]
    rows = [{"id": rid, "question": "what did I write yesterday?", "lang": "en", "kind": "fact",
             "origin": "synthetic", "expect": {"abstain": False, "sources": gold}, **extra}
            for rid, extra in (("asked", {"asked_at": "2026-12-12"}), ("clock", {}),
                               ("asked-time", {"asked_at": "2026-12-12T12:00:00+00:00"}))]
    write_set(rows, tmp_path / "s.jsonl", privacy="public", fixture="t")
    target = InProcessTarget.build(db=snap, ledger=tmp_path / "l.db", model="hash-ngram", gate=Gate(),
                                   retrieval="dense")
    try:
        _, detail = run_set(load_set(tmp_path / "s.jsonl"), target, detail=True)
    finally:
        target.close()
    via = {d["id"]: {c["path"]: c["via"] for c in d["candidates"]["vault"]} for d in detail}
    assert via["asked"][PAGE("2026-12-11")] == "dense+dated"
    assert via["asked-time"][PAGE("2026-12-11")] == "dense+dated"
    assert all("dated" not in v for v in via["clock"].values())


def test_the_nightly_scorer_resolves_dates_against_asked_at(snap, monkeypatch):
    # The nightly gate and daily quality scorer must score a dated row the same whatever day
    # they run: the clock is stubbed to a day when "yesterday" is no morning page.
    class March(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 3, 2, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(retrieval, "datetime", March)
    gold = [{"store": "vault", "match": {"path": PAGE("2026-12-11")}}]
    rows = gate_rows(EvalSet(manifest={}, sha256="", rows=[
        {"id": rid, "question": "what did I write yesterday?", "kind": "fact", "origin": "synthetic",
         "expect": {"abstain": False, "sources": gold}, **extra}
        for rid, extra in (("asked", {"asked_at": "2026-12-12"}), ("clock", {}))]))
    with SnapshotScorer(snap, model="hash-ngram") as scorer:
        scored, _ = score_dataset(scorer, rows, {r["id"]: r["expected_paths"] for r in rows}, {}, None)
    mrr = {r["id"]: r["mrr@10"] for r in scored}
    assert mrr["asked"] == 1.0
    assert mrr["clock"] < 1.0


def test_the_date_bonus_never_exceeds_the_gap():
    # The bonus can push the turn's best hit out of the pool only for hits within DATE_BONUS
    # of it; while that is inside the gap, no hit's gate verdict can change.
    assert recall_defaults.DATE_BONUS <= recall_defaults.GATE["vault_max_gap"]


def test_now_in_a_request_counts_only_in_a_dry_run_and_must_be_iso(berlin):
    assert sidecar._now({"now": "2026-12-12"}) is None  # a live request: the clock decides
    assert sidecar._now({"dry_run": True}) is None
    assert sidecar._now({"dry_run": True, "now": "2026-12-12"}) == datetime(2026, 12, 12)
    assert sidecar._now({"dry_run": True, "now": "2026-12-12T12:00:00+00:00"}).date().day == 12
    for bad in ("yesterday", "", 5):
        with pytest.raises(sidecar.SidecarError, match="invalid_now"):
            sidecar._now({"dry_run": True, "now": bad})


def test_a_utc_capture_time_resolves_in_the_servers_zone(berlin):
    """A miss captured at 23:30 UTC on 13 Dec was asked at 00:30 on 14 Dec in Berlin."""
    now = sidecar._now({"dry_run": True, "now": "2026-12-13T23:30:00+00:00"})
    assert now.date() == date(2026, 12, 14)
