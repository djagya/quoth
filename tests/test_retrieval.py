"""0.17 serving: hybrid retrieval, filters, per-note diversity, links, note fetch, per-hit
freshness and recall tiers, on a hash-ngram snapshot carrying the 0.17 index contract
(links table, indexed mtime/size, manifest built_at), created here when the index code does
not yet write it."""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time

import numpy as np
import pytest

from quoth import recall_defaults as D
from quoth import relevance, retrieval, scopes, serving_cache, sidecar, snapshot_contract
from quoth.db import open_db
from quoth.embed.backends import get_embedder
from quoth.embed.store import embed_chunks
from quoth.evidence_service import NoteNotFound, ReadOnlyEvidence
from quoth.ingest import ingest_vault
from quoth.live import LiveCheck
from quoth.refresh import sha
from quoth.relevance import Gate
from quoth.serving import ServingSnapshot

from conftest import NOTES, write_vault

BUILT_AT = "2026-10-28T03:12:44Z"
EXTRA = {
    "PROJECTS/Voice/Voice guide.md": "---\naliases: [Tone of voice]\n---\n# Voice guide\n\n"
                                     "Short sentences. Plain verbs. No exclamation marks.\n",
    "PROJECTS/Voice/Overview.md": "# Voice project\n\nThe project follows [[Voice guide#Rules]] and the"
                                  " [[Secret plan]].\n\n## Scope\n\nPodcast scripts and newsletters.\n",
    "PROJECTS/Atlas/Plan.md": "# Atlas\n\nAtlas evaluation costs a fixed budget per quarter.\n",
    "WORK/Atlas/Plan.md": "# Atlas\n\nAtlas data stays on the work laptop; privacy boundary.\n",
    "COPY/Garden copy.md": "# Garden\n\nTomatoes and basil grow well in the south bed.\n",
    "PROJECTS/Long.md": "# Long\n\n" + "\n\n".join(f"## Part {i}\n\nTomatoes paragraph {i} about basil beds."
                                                 for i in range(6)) + "\n",
}


def _add_contract(db_path: Path, vault: Path) -> None:
    """Swap the indexed links of one chunk for two known ones: resolved and excluded."""
    import sqlite3
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM links")
    (cid,) = conn.execute("SELECT c.id FROM chunks c JOIN source_versions v ON v.id=c.source_version_id"
                          " JOIN sources s ON s.id=v.source_id WHERE s.path='PROJECTS/Voice/Overview.md'"
                          " AND v.is_current=1 ORDER BY c.line_start LIMIT 1").fetchone()
    conn.executemany("INSERT INTO links(chunk_id, target, target_path, heading, line, kind, status)"
                     " VALUES (?,?,?,?,?,?,?)",
                     [(cid, "Voice guide#Rules", "PROJECTS/Voice/Voice guide.md", "Rules", 3, "wikilink", "resolved"),
                      (cid, "Secret plan", None, None, 3, "wikilink", "excluded")])
    conn.commit()
    conn.close()


@pytest.fixture
def vault(tmp_path):
    return write_vault(tmp_path / "vault", {**NOTES, **EXTRA})


@pytest.fixture
def snap(vault, tmp_path):
    return _snapshot(vault, tmp_path / "snap.db")


def _snapshot(vault: Path, db_path: Path) -> Path:
    conn = open_db(db_path)
    ingest_vault(conn, vault)
    embed_chunks(conn, get_embedder("hash-ngram"), batch_size=8)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    _add_contract(db_path, vault)
    db_path.with_suffix(".manifest.json").write_text(json.dumps({
        "db": str(db_path.resolve()), "db_sha256": sha(db_path), "db_bytes": db_path.stat().st_size,
        "status": "frozen_current_vault_candidate", "integrity": "ok", "schema": "validate_evidence_db",
        "built_at": BUILT_AT}))
    return db_path


@pytest.fixture
def evidence(snap, vault):
    ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), vault=vault, retrieval="hybrid")
    yield ev
    ev.snapshot.close()


def _paths(bundle):
    return [h["path"] for h in bundle["hits"]]


# ------------------------------------------------------------------ hybrid retrieval

def test_hybrid_keeps_each_hits_real_cosine(evidence):
    out = evidence.bundle("Voice guide exclamation", 10, "hash-ngram", purpose="prefetch", with_scores=True)
    emb = evidence.queries.embedder("hash-ngram")
    q = np.asarray(emb.embed_query("Voice guide exclamation"), dtype=np.float32)
    with evidence.snapshot.lease() as (conn, _):
        st = serving_cache.state(conn)
        ids, mat = st.matrix("hash-ngram")
        cat = st.catalog()
        for hit in out["hits"]:
            cid = next(c for c in cat.by_path[hit["path"]]
                       if conn.execute("SELECT line_start FROM chunks WHERE id=?", (c,)).fetchone()[0]
                       == hit["line_start"])
            assert hit["cosine"] == round(float(mat[int(np.searchsorted(ids, cid))] @ q), 4)
    assert out["provenance"]["retrieval"] == "hybrid"
    assert any("bm25" in h["via"] or "trigram" in h["via"] for h in out["hits"])


def test_a_named_note_ranks_first_and_is_marked_named(evidence):
    out = evidence.bundle("what does the tone of voice note say", 5, "hash-ngram", with_scores=True)
    assert out["hits"][0]["path"] == "PROJECTS/Voice/Voice guide.md"
    assert out["hits"][0]["named"] and "named" in out["hits"][0]["via"]
    by_path = evidence.bundle("PROJECTS/Voice/Voice guide.md", 3, "hash-ngram", with_scores=True)
    assert by_path["hits"][0]["path"] == "PROJECTS/Voice/Voice guide.md" and by_path["hits"][0]["named"]


# A note named in a mixed-language question whose other words fill dense's top hits with
# look-alikes: the 0.19.2 class (dense blurs an exact name or model number).
NAMED_MISS = {
    "HARDWARE/RTX 5090.md": "# RTX 5090\n\nBought in March; 32 GB, 575 W, needs the bigger case.\n",
    "MONEY/Покупки.md": "# Покупки\n\nСколько стоила видеокарта? Видеокарта стоила дорого, сколько стоила"
                        " видеокарта в магазине.\n",
    "MONEY/Расходы.md": "# Расходы\n\nВидеокарта стоила дорого. Сколько стоила видеокарта и сколько стоил"
                        " монитор.\n",
    "MONEY/Бюджет.md": "# Бюджет\n\nСколько стоила новая видеокарта: видеокарта стоила больше бюджета.\n",
}


def test_an_exact_name_dense_ranking_misses_is_found(tmp_path):
    vault = write_vault(tmp_path / "vault", {**NOTES, **EXTRA, **NAMED_MISS})
    snap = _snapshot(vault, tmp_path / "snap.db")
    query = "RTX 5090 видеокарта"
    found = {}
    for mode in D.RETRIEVAL_MODES:
        ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), retrieval=mode)
        try:
            found[mode] = _paths(ev.bundle(query, 2, "hash-ngram", purpose="prefetch", with_scores=True))
        finally:
            ev.snapshot.close()
    assert "HARDWARE/RTX 5090.md" not in found["dense"]  # the miss is real
    assert "HARDWARE/RTX 5090.md" in found["hybrid"]


def test_fusion_adds_word_bonuses_to_cosine_falling_off_with_rank(monkeypatch):
    """Word lists reorder near-ties and add candidates; they never lift a weak match over a
    clearly better one. A note the query names gets the larger bonus. Scores by hand, with
    weights 0.03 per word list, 0.3 for named and the half-weight rank at 10."""
    monkeypatch.setattr(D, "HYBRID_BONUS", {"bm25": 0.03, "trigram": 0.03, "named": 0.3})
    monkeypatch.setattr(D, "HYBRID_FALLOFF", 10)
    cosine = {1: 0.70, 2: 0.68, 3: 0.60, 4: 0.45, 5: 0.40}.get
    ranked = {"dense": [1, 2, 3], "bm25": [2, 3], "trigram": [5], "named": [4]}
    order, lists = retrieval.fuse(ranked, cosine)
    # 1: 0.70; 2: 0.68 + 0.03 = 0.71 (a near-tie, nudged ahead); 3: 0.60 + 0.03*10/11 = 0.627;
    # 4: 0.45 + 0.3 = 0.75 (named); 5: 0.40 + 0.03 = 0.43 (a word-only candidate, stays last).
    assert order == [4, 2, 1, 3, 5]
    assert lists == {1: ["dense"], 2: ["dense", "bm25"], 3: ["dense", "bm25"], 5: ["trigram"], 4: ["named"]}


def test_only_a_phrase_or_a_letters_and_digits_token_names_a_note():
    for name in ("plan", "garden", "2026"):  # a plain word or a year
        assert not retrieval.is_name(name)
    for name in ("voice guide", "2026 01 01", "rtx 5090", "rtx5090", "h100", "qwen3"):
        assert retrieval.is_name(name)
    names = {"voice guide": frozenset({"V.md"}), "garden plan": frozenset({"G.md"}), "h100": frozenset({"H.md"})}
    assert retrieval.named_paths(names, "Where is the Voice-guide?") == {"V.md"}
    assert retrieval.named_paths(names, "gardener plans") == set()  # whole words only
    assert retrieval.named_paths(names, "what did the H100 cost") == {"H.md"}


# Model-number titles (one token, letters and digits) in a question whose other words fill
# dense's top hits with look-alikes: the 0.19.2 class again, with the one-word-title case.
MODEL_NAMES = {
    "HARDWARE/RTX5090.md": "# RTX5090\n\nBought in March; 32 GB, 575 W, needs the bigger case.\n",
    "HARDWARE/H100.md": "# H100\n\nRented by the hour for the training run; 80 GB.\n",
    "MONEY/Purchases.md": "# Purchases\n\nHow much did the monitor cost? The desk cost less than the chair.\n",
    "MONEY/Receipts.md": "# Receipts\n\nThe keyboard cost little. How much did the cable cost?\n",
    "MONEY/Budget.md": "# Budget\n\nThe whole setup cost more than planned; how much was left?\n",
}


@pytest.mark.parametrize("query, note", [("how much did the RTX5090 cost", "HARDWARE/RTX5090.md"),
                                         ("how much did the H100 cost", "HARDWARE/H100.md")])
def test_a_one_token_model_title_is_found_where_dense_misses_it(tmp_path, query, note):
    snap = _snapshot(write_vault(tmp_path / "vault", {**NOTES, **EXTRA, **MODEL_NAMES}), tmp_path / "snap.db")
    found = {}
    for mode in D.RETRIEVAL_MODES:
        ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), retrieval=mode)
        try:
            found[mode] = _paths(ev.bundle(query, 2, "hash-ngram", purpose="prefetch", with_scores=True))
        finally:
            ev.snapshot.close()
    assert note not in found["dense"]  # the miss is real
    assert found["hybrid"][0] == note


# Two notes that hold the question's words next to a short note whose cosine is clearly
# lower: equal-weight RRF lets the word lists lift the weak ones over a strong match.
WORD_MATCHES = {
    "FOOD/Starter notes.md": "# Starter notes\n\nFeed the starter twice a day; the starter doubles in about"
                             " six hours before baking.\n",
    "FOOD/Bread log.md": "# Bread log\n\nHow long does the sourdough starter need before baking?"
                         " Usually six hours after feeding.\n",
    "FOOD/Pantry.md": "# Pantry\n\nFlour, salt, yeast, sourdough jar on the shelf.\n",
    "FOOD/Soup.md": "# Soup\n\nStarter course: soup. Baking tray not needed.\n",
}


def test_a_word_match_never_lifts_a_weak_cosine_hit_over_a_strong_one(tmp_path):
    """Fails on equal-weight RRF fusion (main before this change), which ranks Pantry (cosine
    0.26) and Soup (0.36) above Starter notes (0.51) because the word lists put them first."""
    snap = _snapshot(write_vault(tmp_path / "vault", {"PROJECTS/Voice/Overview.md": EXTRA["PROJECTS/Voice/Overview.md"],
                                                      **WORD_MATCHES}), tmp_path / "snap.db")
    ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), retrieval="hybrid")
    try:
        out = ev.bundle("how long does the sourdough starter need before baking", 3, "hash-ngram",
                        purpose="prefetch", with_scores=True)
    finally:
        ev.snapshot.close()
    assert _paths(out) == ["FOOD/Bread log.md", "FOOD/Starter notes.md", "FOOD/Soup.md"]
    cosines = [h["cosine"] for h in out["hits"]]
    assert cosines == sorted(cosines, reverse=True)


def test_dense_mode_ranks_by_cosine_alone(snap):
    ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), retrieval="dense")
    try:
        out = ev.bundle("tomatoes basil", 5, "hash-ngram", purpose="prefetch", with_scores=True)
        cosines = [h["cosine"] for h in out["hits"]]
        assert cosines == sorted(cosines, reverse=True) and {h["via"] for h in out["hits"]} == {"dense"}
        assert out["provenance"]["retrieval"] == "dense"
    finally:
        ev.snapshot.close()
    with pytest.raises(ValueError):
        ReadOnlyEvidence(ServingSnapshot(str(snap)), retrieval="lexical")


def test_the_gate_lets_a_named_hit_past_the_floor_only():
    gate = Gate(vault_min_cosine=0.9, vault_max_gap=0.01)
    assert gate.vault(0.2, 0.95, 0.0, named=True) == (True, "name")
    assert gate.vault(0.2, 0.95, 0.0) == (False, "below_floor")
    judged = relevance.judge_vault(gate, frozenset(), [{"text": "x", "cosine": 0.95},
                                                       {"text": "y", "cosine": 0.1, "named": True},
                                                       {"text": "z", "cosine": 0.1}])
    assert [j["gate"] for j in judged] == ["cosine", "name", "below_floor"]


# ------------------------------------------------------------------ filters and projects

def test_path_prefix_is_a_pre_filter(evidence):
    top = evidence.bundle("Atlas privacy boundary", 1, "hash-ngram")
    assert _paths(top) == ["WORK/Atlas/Plan.md"]
    only = evidence.bundle("Atlas privacy boundary", 1, "hash-ngram", path_prefix="PROJECTS/Atlas")
    assert _paths(only) == ["PROJECTS/Atlas/Plan.md"]  # k=1 still fills from inside the prefix
    assert only["hits"][0]["project"] == "PROJECTS"
    root = evidence.bundle("vault conventions folders", 3, "hash-ngram")
    assert {h["project"] for h in root["hits"] if h["path"] == "Vault Conventions.md"} == {""}
    for bad in ("../x", "/abs", "a/../b", "a\\b", "", "./a"):
        with pytest.raises(retrieval.RetrievalInputError):
            evidence.bundle("Atlas", 3, "hash-ngram", path_prefix=bad)


def test_explicit_tier_is_left_out_unless_asked(evidence, monkeypatch):
    monkeypatch.setattr(scopes, "explicit_scopes", lambda: frozenset({"work"}), raising=False)
    query = "Atlas privacy boundary work laptop"
    assert "WORK/Atlas/Plan.md" not in _paths(evidence.bundle(query, 10, "hash-ngram"))
    assert "WORK/Atlas/Plan.md" not in _paths(evidence.bundle(query, 10, "hash-ngram", purpose="prefetch"))
    assert "WORK/Atlas/Plan.md" not in _paths(evidence.bundle(query, 10, "hash-ngram", purpose="prefetch",
                                                              include_explicit=True))
    assert _paths(evidence.bundle(query, 1, "hash-ngram", include_explicit=True)) == ["WORK/Atlas/Plan.md"]
    with pytest.raises(NoteNotFound):
        evidence.bundle(None, 5, "hash-ngram", path="WORK/Atlas/Plan.md")
    assert _paths(evidence.bundle(None, 5, "hash-ngram", path="WORK/Atlas/Plan.md", include_explicit=True))


# ------------------------------------------------------------------ diversity

def test_explicit_bundle_caps_hits_per_note_and_drops_copies(evidence):
    out = evidence.bundle("tomatoes basil beds paragraph", 6, "hash-ngram")
    paths = _paths(out)
    first = paths[:len(set(paths))]
    assert all(first.count(p) <= D.MAX_HITS_PER_NOTE["explicit"] for p in first)
    # The copy at another path has the same excerpt: only one of the two is returned.
    garden = evidence.bundle("tomatoes basil south bed", 10, "hash-ngram")
    assert len({"PROJECTS/Garden.md", "COPY/Garden copy.md"} & set(_paths(garden))) == 1


def test_prefetch_pool_holds_one_hit_per_note_before_repeats(evidence):
    # The pool a turn judges and the nightly gate scores: a note whose many chunks all match
    # must not fill it (a long web snapshot once held 9 of 10 candidates on a real vault).
    out = evidence.bundle("tomatoes basil beds paragraph", 10, "hash-ngram", purpose="prefetch")
    paths = _paths(out)
    distinct = len(set(paths))
    assert len(set(paths[:distinct])) == distinct  # every note once before any repeat
    assert all(paths.index(p) < distinct for p in paths)


def test_vault_pick_serves_one_hit_per_note_before_repeats():
    gate = Gate()
    notes = ["a", "a", "b", "a", "c"]
    assert relevance.vault_pick(gate, [True] * 5, 5, 3, notes=notes, per_note=1) == [0, 2, 4]
    assert relevance.vault_pick(gate, [True, True, False, True, False], 5, 3, notes=notes, per_note=1) == [0, 1, 3]
    assert relevance.vault_pick(gate, [True] * 5, 5, 3) == [0, 1, 2]


def test_prefetch_serves_distinct_notes(snap, tmp_path):
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", evidence=ReadOnlyEvidence(ServingSnapshot(str(snap))),
                        model="hash-ngram", gate=Gate())
    try:
        out = app.prefetch({"query": "tomatoes paragraph about basil beds", "dry_run": True})
        served = [e["locator"].rsplit(":", 1)[0] for e in out["detail"]["evidence"]]
        assert len(served) == 3 and len(set(served)) == 3
    finally:
        app.close()


# ------------------------------------------------------------------ links and note fetch

def test_hits_list_links_and_never_a_path_for_an_excluded_target(evidence):
    out = evidence.bundle(None, 5, "hash-ngram", path="PROJECTS/Voice/Overview.md")
    links = out["hits"][0]["links"]
    assert links[0] == {"path": "PROJECTS/Voice/Voice guide.md", "heading": "Rules"}
    assert links[1] == {"text": "Secret plan", "status": "excluded"}
    text = sidecar.format_recall([], out["hits"][:1])
    assert sidecar.links_fragment(out["hits"][0]) == " (links: PROJECTS/Voice/Voice guide.md#Rules)"
    assert text.splitlines()[-2].endswith(sidecar.links_fragment(out["hits"][0]))


def test_note_fetch_returns_chunks_in_order_and_one_section(evidence):
    whole = evidence.bundle(None, 20, "hash-ngram", path="PROJECTS/Long.md")
    starts = [h["line_start"] for h in whole["hits"]]
    assert starts == sorted(starts) and len(starts) >= 6
    assert whole["provenance"]["retrieval"] == "note"
    part = evidence.bundle(None, 20, "hash-ngram", path="PROJECTS/Long.md#Part 3")
    assert part["hits"] and all("Part 3" in h["heading_path"] for h in part["hits"])
    capped = evidence.bundle(None, 2, "hash-ngram", path="PROJECTS/Long.md")
    assert len(capped["hits"]) == 2


def test_note_fetch_refuses_alike_for_every_unserved_note(evidence):
    for ref in ("NOPE.md", "PROJECTS/Long.md#No such heading", ".obsidian/workspace.md"):
        with pytest.raises(NoteNotFound) as err:
            evidence.bundle(None, 5, "hash-ngram", path=ref)
        assert str(err.value) == "not_found"
    for bad in ("../etc/passwd", "/abs.md", "PROJECTS/"):
        with pytest.raises(retrieval.RetrievalInputError):
            evidence.bundle(None, 5, "hash-ngram", path=bad)
    with pytest.raises(ValueError):
        evidence.bundle("q", 5, "hash-ngram", path="PROJECTS/Long.md")


# ------------------------------------------------------------------ freshness

def test_each_explicit_hit_says_whether_its_note_changed(evidence, vault):
    out = evidence.bundle("tomatoes basil south bed", 3, "hash-ngram")
    assert {h["live"] for h in out["hits"]} == {"same"}
    assert out["provenance"]["indexed_at"] == BUILT_AT
    cost = out["provenance"]["live_check"]
    assert cost["stats"] <= D.LIVE_MAX_STATS and cost["hashes"] == 0
    first = out["hits"][0]["path"]
    (vault / first).write_text("# Garden\n\nEverything moved to the north bed.\n", encoding="utf-8")
    again = evidence.bundle("tomatoes basil south bed", 3, "hash-ngram")
    assert next(h["live"] for h in again["hits"] if h["path"] == first) == "changed"
    (vault / first).unlink()
    gone = evidence.bundle("tomatoes basil south bed", 3, "hash-ngram")
    assert next(h["live"] for h in gone["hits"] if h["path"] == first) == "missing"
    assert "_indexed" not in json.dumps(gone, default=str)


def test_live_check_hashes_only_when_size_matches_but_mtime_does_not(tmp_path):
    root = tmp_path / "v"
    root.mkdir()
    note = root / "n.md"
    note.write_bytes(b"hello world")
    st = os.stat(note)
    digest = __import__("hashlib").sha256(b"hello world").hexdigest()
    facts = snapshot_contract.IndexedFile(digest, st.st_mtime_ns, st.st_size)
    check = LiveCheck(root)
    hits = [{"path": "n.md", "_indexed": facts}]
    assert check.check(hits)["hashes"] == 0 and hits[0]["live"] == "same"
    os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))  # touched, same bytes
    hits = [{"path": "n.md", "_indexed": facts}]
    assert check.check(hits)["hashes"] == 1 and hits[0]["live"] == "same"
    note.write_bytes(b"hello WORLD")  # same size, new bytes
    hits = [{"path": "n.md", "_indexed": facts}]
    assert check.check(hits)["hashes"] == 1 and hits[0]["live"] == "changed"
    # Same size, other mtime: hash, within the cap; past it the hit stays unchecked.
    many = [{"path": "n.md", "_indexed": snapshot_contract.IndexedFile(digest, 0, len(b"hello WORLD"))}]
    many += [{"path": f"m{i}.md", "_indexed": facts} for i in range(12)]
    cost = LiveCheck(root, max_stats=4, max_hashes=1).check(many)
    assert cost["stats"] == 4 and cost["hashes"] == 1 and cost["unchecked"] == 9
    assert "live" not in many[-1] and many[1]["live"] == "missing"
    assert LiveCheck(root).check([{"path": "../x.md", "_indexed": facts}])["unchecked"] == 1


def test_recall_block_dates_the_snapshot_and_marks_a_changed_note(snap, vault, tmp_path):
    ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), vault=vault, retrieval="hybrid")
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", evidence=ev, model="hash-ngram", gate=Gate())
    try:
        (vault / "PROJECTS/Garden.md").write_text("# Garden\n\nMoved everything north.\n", encoding="utf-8")
        out = app.prefetch({"query": "tomatoes basil south bed garden", "dry_run": True})
        lines = out["text"].splitlines()
        assert lines[1] == "Vault indexed as of 2026-10-28 03:12 UTC"
        garden = next(line for line in lines if "PROJECTS/Garden.md" in line)
        assert "[changed since indexing: read the live note]" in garden
        assert out["detail"]["provenance"]["indexed_at"] == BUILT_AT
        assert "live" in out["detail"]["timings_ms"]
    finally:
        app.close()
        ev.snapshot.close()


def test_indexed_label():
    assert sidecar.indexed_label("2026-10-28T03:12:44Z") == "2026-10-28 03:12 UTC"
    assert sidecar.indexed_label("2026-10-28T05:12:44+02:00") == "2026-10-28 03:12 UTC"
    assert sidecar.indexed_label("garbage") is None and sidecar.indexed_label(None) is None


def test_contract_reads_what_the_index_writes(tmp_path, vault):
    conn = open_db(tmp_path / "fresh.db")
    ingest_vault(conn, vault)
    try:
        facts = snapshot_contract.indexed_files(conn, ["PROJECTS/Garden.md"])["PROJECTS/Garden.md"]
        st = os.stat(vault / "PROJECTS/Garden.md")
        assert (facts.mtime_ns, facts.size, len(facts.sha256)) == (st.st_mtime_ns, st.st_size, 64)
        assert snapshot_contract.indexed_files(conn, []) == {}
        assert snapshot_contract.chunk_links(conn, [], 5) == {}
    finally:
        conn.close()
    assert snapshot_contract.manifest_built_at({"built_at": BUILT_AT}) == BUILT_AT
    assert snapshot_contract.manifest_built_at({}) is None


# ------------------------------------------------------------------ the sidecar route and the log

@pytest.fixture
def app(snap, vault, tmp_path):
    ev = ReadOnlyEvidence(ServingSnapshot(str(snap)), vault=vault, retrieval="hybrid")
    a = sidecar.Quoth(ledger_path=tmp_path / "l.db", evidence=ev, model="hash-ngram", gate=Gate())
    yield a
    a.close()
    ev.snapshot.close()


def test_evidence_route_validates_and_refuses_neutrally(app):
    out = app.evidence_bundle({"query": "Atlas", "path_prefix": "PROJECTS", "k": 3})
    assert out["hits"] and all(h["path"].startswith("PROJECTS/") for h in out["hits"])
    for body, code in (({"query": "Atlas", "path_prefix": "../x"}, "invalid_path_prefix"),
                       ({"path": "/etc/passwd"}, "invalid_path"),
                       ({"query": "a", "path": "PROJECTS/Long.md"}, "invalid_evidence_request"),
                       ({}, "invalid_evidence_request"),
                       ({"query": "a", "include_explicit": "yes"}, "invalid_include_explicit")):
        with pytest.raises(sidecar.SidecarError) as err:
            app.evidence_bundle(body)
        assert err.value.code == code
    with pytest.raises(sidecar.SidecarError) as err:
        app.evidence_bundle({"path": "NOPE.md"})
    assert (err.value.code, err.value.status) == ("not_found", 404)
    assert app.health()["retrieval"] == "hybrid" and app.health()["live_check"] is True


def test_prefetch_log_binds_records_to_snapshot_gate_and_retrieval(app, snap, tmp_path):
    from quoth.prefetch_log import PrefetchLog
    app.prefetch_log = PrefetchLog(tmp_path / "plog")
    app.prefetch({"query": "tomatoes basil south bed", "session_id": "s1"})
    app.prefetch_log.flush()
    (turn,) = [r for r in map(json.loads, next((tmp_path / "plog").glob("*.jsonl")).read_text().splitlines())
               if r["type"] == "prefetch"]
    assert turn["snapshot_id"] == sha(snap) and turn["retrieval"] == "hybrid"
    assert turn["gate"] == Gate().to_dict() and "live" in turn
    assert all({"via", "named"} <= set(i) for i in turn["stores"]["vault"])
    assert "tomatoes" not in json.dumps(turn)


def test_online_joins_explicit_results_to_the_last_prefetch(tmp_path):
    from quoth.evals.online import summarize
    turn = {"type": "prefetch", "ts": "1", "session": "s", "stores": {"vault": [
        {"locator": "a.md:1-2", "pool": True, "passed": True, "injected": True},
        {"locator": "b.md:1-2", "pool": True, "passed": True, "injected": False},
        {"locator": "c.md:1-2", "pool": True, "passed": False, "injected": False},
        {"locator": "d.md:1-2", "pool": False, "passed": True, "injected": False}]}}
    tools = [{"type": "tool", "ts": "2", "session": "s", "tool": "evidence_bundle", "results": ["b.md:5-6"]},
             {"type": "tool", "ts": "3", "session": "s", "tool": "evidence_bundle",
              "results": ["a.md:1-2", "z.md:1-1"]},
             {"type": "tool", "ts": "4", "session": "other", "tool": "evidence_bundle", "results": ["a.md:1-2"]},
             {"type": "tool", "ts": "5", "session": "s", "tool": "evidence_bundle", "results": [],
              "outcome": "not_found"}]  # a failed call: not a search to join
    join = summarize([turn, *tools])["explicit_join"]
    assert join["calls"] == 2
    assert join["rate"]["pooled_not_injected"] == 0.5 and join["rate"]["never_pooled"] == 0.5
    assert join["rate"]["injected"] == 0.5
    assert join["notes"] == {"injected": 1, "passed_not_injected": 1, "pooled_not_passed": 0,
                             "candidate_not_pooled": 0, "never_candidate": 1}


# ------------------------------------------------------------------ MCP and plugin schemas

def test_evidence_description_matches_the_retrieval_mode(monkeypatch):
    """Dense retrieval ranks by cosine only; the description must not promise exact-word
    matching, and must say a miss is not proof of absence and point at a word search."""
    from test_sidecar import REPO, _load_plugin
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    text = plugin.EVIDENCE_SCHEMA["description"].lower()
    assert "also by words" in text  # true under dense and hybrid alike
    assert "exact words" not in text
    assert "by meaning" in text
    assert "not proof" in text
    assert "search the files by words" in text


def test_plugin_schema_exposes_filters(monkeypatch):
    from test_sidecar import REPO, _load_plugin
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    props = plugin.EVIDENCE_SCHEMA["parameters"]["properties"]
    assert {"query", "k", "path_prefix", "path", "include_explicit"} <= set(props)
    assert "ambiguous" in props["path_prefix"]["description"]
    assert "owner asks" in props["include_explicit"]["description"]


def test_quoth_mcp_ranks_dense_by_default_like_the_sidecar():
    # Hybrid is opt-in everywhere (D-2223 a): `quoth mcp` without --retrieval ranks as the sidecar does.
    from quoth.cli import build_parser
    from quoth.recall_defaults import RETRIEVAL
    assert RETRIEVAL == "dense"
    assert build_parser().parse_args(["mcp", "--db", "/x"]).retrieval == "dense"
    assert build_parser().parse_args(["mcp", "--db", "/x", "--retrieval", "hybrid"]).retrieval == "hybrid"
