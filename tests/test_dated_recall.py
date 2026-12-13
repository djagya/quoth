"""Recall puts notes written on the dates a query names first (`quoth.when` + `quoth.dated`);
a query without a date phrase ranks exactly as before. Synthetic vault, hash-ngram vectors."""
from __future__ import annotations

from datetime import datetime
import json
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from quoth import retrieval, serving_cache, sidecar
from quoth.db import open_db
from quoth.embed.backends import get_embedder
from quoth.embed.store import embed_chunks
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

# Captured from main (a5e65b7), before date ranking: "path:line_start via [named]" per hit, k=6.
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
            "PROJECTS/Long.md:3 dense+bm25+trigram", "PROJECTS/Garden.md:1 dense+bm25+trigram",
            "PROJECTS/Long.md:7 dense+bm25+trigram", "ME/mornings pages/2026-12-11.md:4 dense",
            "ME/mornings pages/2026-12-09.md:1 dense", "ME/mornings pages/2026-12-12.md:4 dense",
        ],
        "Voice guide exclamation": [
            "PROJECTS/Voice/Voice guide.md:4 dense+bm25+trigram+named named",
            "PROJECTS/Voice/Overview.md:1 dense+bm25+trigram",
            "PROJECTS/Voice/Overview.md:5 dense+bm25+trigram", "Vault Conventions.md:9 dense",
            "JOURNAL/Session 1.md:1 dense", "Vault Conventions.md:13 dense",
        ],
        "what does the tone of voice note say": [
            "PROJECTS/Voice/Voice guide.md:4 dense+bm25+trigram+named named",
            "PROJECTS/Voice/Overview.md:1 dense+bm25+trigram", "PRIVATE/notes.md:1 dense+bm25+trigram",
            "ME/mornings pages/2026-12-10.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-11.md:4 dense+bm25+trigram",
            "PROJECTS/Voice/Overview.md:5 dense+bm25+trigram",
        ],
        "Atlas evaluation budget": [
            "PROJECTS/Atlas/Plan.md:1 dense+bm25+trigram", "WORK/Atlas/Plan.md:1 dense+bm25+trigram",
            "JOURNAL/Session 1.md:1 dense", "ME/mornings pages/2026-12-09.md:1 dense",
            "ME/mornings pages/2026-12-10.md:4 dense", "PROJECTS/Voice/Voice guide.md:4 dense",
        ],
        "rain coffee morning list": [
            "ME/mornings pages/2026-12-10.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-09.md:1 dense+bm25+trigram",
            "ME/mornings pages/2026-12-12.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-11.md:4 dense+bm25+trigram",
            "ME/morning pages/day1.md:1 dense+bm25+trigram", "PROJECTS/Voice/Voice guide.md:4 dense",
        ],
        "a quiet morning page": [
            "ME/mornings pages/2026-12-09.md:1 dense+bm25+trigram",
            "ME/morning pages/day1.md:1 dense+bm25+trigram",
            "ME/mornings pages/2026-12-12.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-11.md:4 dense+bm25+trigram",
            "ME/mornings pages/2026-12-10.md:4 dense+bm25+trigram", "PROJECTS/Atlas/Plan.md:1 dense+bm25",
        ],
    },
}


@pytest.fixture
def snap(tmp_path):
    vault = write_vault(tmp_path / "vault", {**NOTES, **EXTRA, **DATED})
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


def test_undated_queries_rank_exactly_as_on_main(evidence):
    for query, expected in MAIN_UNDATED[evidence.retrieval].items():
        hits = evidence.bundle(query, 6, "hash-ngram", with_scores=True)["hits"]
        assert [f"{h['path']}:{h['line_start']} {h['via']}" + (" named" if h["named"] else "")
                for h in hits] == expected, query


def test_a_named_date_puts_the_note_written_that_day_first(evidence):
    for query in ("what did I write on December 11, 2026", "что я писал 11.12.2026"):
        hits = evidence.bundle(query, 6, "hash-ngram", with_scores=True)["hits"]
        assert hits[0]["path"] == PAGE("2026-12-11") and hits[0]["note_date"] == "2026-12-11"
        assert hits[0]["named"] and "dated" in hits[0]["via"]
        assert not any(h["named"] for h in hits[1:])  # nothing else was written that day


def test_relative_dates_resolve_against_now(evidence):
    assert _ranked(evidence, "what did I write yesterday", now=NOW)[0][0] == PAGE("2026-12-12")
    assert _ranked(evidence, "вчера", now=NOW)[0][0] == PAGE("2026-12-12")
    week = _ranked(evidence, "what happened this week", now=NOW)
    # The three validated pages first; 2026-12-09 has no frontmatter date, so it is not dated.
    assert {p for p, _, _ in week[:3]} == {PAGE("2026-12-10"), PAGE("2026-12-11"), PAGE("2026-12-12")}
    assert all(named for _, _, named in week[:3]) and not any(named for _, _, named in week[3:])


def test_dated_notes_stay_inside_the_filter(evidence):
    hits = evidence.bundle("what did I write on December 11, 2026", 6, "hash-ngram", path_prefix="PROJECTS/")["hits"]
    assert hits and all(h["path"].startswith("PROJECTS/") for h in hits)


def test_prefetch_serves_the_dated_note_past_the_cosine_floor(snap, tmp_path):
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", evidence=ReadOnlyEvidence(ServingSnapshot(str(snap))),
                        model="hash-ngram", gate=Gate(vault_min_cosine=0.99))
    try:
        out = app.prefetch({"query": "what did I write on 11 December 2026", "dry_run": True})
        served = [e["locator"].rsplit(":", 1)[0] for e in out["detail"]["evidence"]]
        assert served == [PAGE("2026-12-11")]
    finally:
        app.close()
