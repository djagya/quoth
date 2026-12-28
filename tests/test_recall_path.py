"""The recall decision path: one query vector per turn, one lexical measure (Russian
included), the gate before the cut, the vault status line, the push off while memory search stays, and
the consistency fixes (episode floor basis, k_claims, tie-breaks)."""
from __future__ import annotations

import argparse
import threading
import time
import types

import numpy as np
import pytest

from quoth import recall_defaults as D
from quoth import relevance, sidecar
from quoth.claim_index import ClaimIndex
from quoth.ledger import core
from quoth.ledger.compile import HEADER as CORE_HEADER
from quoth.relevance import Gate
from quoth.serving_cache import QueryEmbedder

from test_sidecar import REPO, _load_plugin, state_db  # noqa: F401  (fixture)


# ------------------------------------------------------------------ one query vector per turn

class _CountingEmbedder:
    def __init__(self, delay=0.1, fail=False):
        self.delay, self.fail = delay, fail
        self.calls = 0
        self._lock = threading.Lock()

    def embed_query(self, text):
        with self._lock:
            self.calls += 1
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("embed failed")
        return [1.0, 0.0, 0.0]


def _concurrent(fn, n):
    out, errors = [None] * n, []
    start = threading.Barrier(n)

    def run(i):
        start.wait()
        try:
            out[i] = fn()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    return out, errors


def test_concurrent_cold_calls_embed_the_query_once():
    queries, emb = QueryEmbedder(), _CountingEmbedder()
    out, errors = _concurrent(lambda: queries.vector("m", emb, "where is the bike"), 6)
    assert not errors and emb.calls == 1
    assert all(np.array_equal(v, out[0]) for v in out)
    queries.vector("m", emb, "where is the bike")  # warm: no embed
    assert emb.calls == 1
    queries.vector("m", emb, "another query")  # another key embeds on its own
    assert emb.calls == 2


def test_a_waiter_embeds_itself_when_the_leader_is_late_or_fails():
    late = QueryEmbedder(wait=0.05)
    emb = _CountingEmbedder(delay=0.3)
    _, errors = _concurrent(lambda: late.vector("m", emb, "q"), 3)
    assert not errors and emb.calls == 3  # nobody waits past `wait`
    failing = QueryEmbedder()
    bad = _CountingEmbedder(delay=0.1, fail=True)
    _, errors = _concurrent(lambda: failing.vector("m", bad, "q"), 3)
    assert len(errors) == 3 and bad.calls >= 2  # a failure is never shared as a result
    assert failing._flights == {}


def test_uncached_calls_skip_the_flight():
    queries, emb = QueryEmbedder(), _CountingEmbedder(delay=0.0)
    queries.vector("m", emb, "q", cache=False)
    queries.vector("m", emb, "q", cache=False)
    assert emb.calls == 2 and not queries._vectors


# ------------------------------------------------------------------ one lexical measure

@pytest.fixture
def conn(tmp_path):
    c = core.open_ledger(tmp_path / "ledger.db")
    yield c
    c.close()


def _accept(conn, text, kind="preference"):
    cid = core.propose(conn, text=text, kind=kind, origin="assistant_proposal", proposer="t", reason="r")["claim"]["id"]
    core.accept(conn, cid, actor="t")
    return cid


def test_function_words_alone_never_match_a_claim(conn):
    _accept(conn, "The bike is in the garage.")
    assert core.recall(conn, "what is the weather in the city") == []
    assert core.recall(conn, "is it in the") == []
    assert [c["text"] for c in core.recall(conn, "where is my bike")] == ["The bike is in the garage."]


def test_lexical_claims_rank_by_coverage_then_newest(conn):
    old = _accept(conn, "Alex drinks green tea.")
    new = _accept(conn, "Alex drinks black tea.")
    both = _accept(conn, "Green tea in the morning, always.")
    # 3 of 3 words, then 2 of 3 (green, tea), then 1 of 3 (tea).
    assert [c["id"] for c in core.recall(conn, "green tea morning")] == [both, old, new]
    # Equal coverage: newest first.
    assert [c["id"] for c in core.recall(conn, "tea")] == [both, new, old]


@pytest.mark.parametrize("query,claim", [
    ("Где стоит мой велосипед?", "Велосипед стоит в гараже у дома."),
    ("сколько стоит аренда квартиры", "Аренда квартиры в Москве — 80 тысяч."),
    ("когда у мамы день рождения", "День рождения мамы — 12 марта."),
    ("какую машину я хотел купить", "Хочу купить машину до лета."),
    ("в каком городе живёт брат", "Брат живет в Казани, в своём городе."),
])
def test_russian_inflections_match(conn, query, claim):
    _accept(conn, claim)
    assert [c["text"] for c in core.recall(conn, query)] == [claim]


@pytest.mark.parametrize("query", [
    "что это такое и как это было",
    "который из них был тогда",
    "мне это очень нужно, спасибо",
    "а где же вот это всё",
])
def test_russian_function_words_match_nothing(conn, query):
    _accept(conn, "Велосипед стоит в гараже у дома.")
    _accept(conn, "Это было в прошлом году, когда мы были в Казани.")
    assert relevance.terms(query) == frozenset(), sorted(relevance.terms(query))
    assert core.recall(conn, query) == []


def test_russian_coverage_counts_content_words_only():
    q = relevance.terms("Где я оставил ключи от квартиры?")
    assert q == {relevance.stem("оставил"), relevance.stem("ключи"), relevance.stem("квартиры")}
    assert relevance.coverage(q, "Ключи от квартиры лежат у соседа.") == round(2 / 3, 4)
    assert relevance.coverage(q, "Я оставила ключ в машине.") == round(2 / 3, 4)  # оставила, ключ


# ------------------------------------------------------------------ the gate decides what is injected

class _Hits:
    queries = object()

    def __init__(self, hits):
        self.hits = hits

    def bundle(self, query, k, model, **_):
        return {"hits": [dict(h) for h in self.hits[:k]]}


def _app(tmp_path, state_db, gate=None, hits=(), evidence=True, **kw):  # noqa: F811
    return sidecar.Quoth(ledger_path=tmp_path / "l.db", state_db=state_db,
                         evidence=_Hits(list(hits)) if evidence else None, evidence_budget=5.0,
                         gate=Gate() if gate is None else gate, **kw)


def test_only_claims_past_the_gate_are_injected(tmp_path, state_db):  # noqa: F811
    app = _app(tmp_path, state_db, Gate(claims_min_lexical=0.5))
    try:
        with app.lock:
            _accept(app.conn, "The bike is in the garage.")
            _accept(app.conn, "Alex drinks green tea in the morning.")
            _accept(app.conn, "The garden has a tea rose.")
        out = app.prefetch({"query": "what is the weather in the city"})  # function words + nothing
        assert out["claims"] == 0
        out = app.prefetch({"query": "green tea morning"})
        assert out["claims"] == 1 and "drinks green tea" in out["text"]
        assert "tea rose" not in out["text"]  # the rose shares one word of three: gated
    finally:
        app.close()


def test_floors_out_of_range_turn_the_push_off_but_not_memory_search(tmp_path, state_db):  # noqa: F811
    """--claims-min-cosine 2 --claims-min-lexical 2: no claim reaches a turn (no cosine or word
    share reaches 2), while evidence_bundle still returns the matching memories, ungated."""
    parser = argparse.ArgumentParser()
    relevance.add_arguments(parser)
    gate = relevance.from_args(parser.parse_args(["--claims-min-cosine", "2", "--claims-min-lexical", "2"]))
    app = _app(tmp_path, state_db, gate)
    try:
        with app.lock:
            tea = _accept(app.conn, "Alex drinks green tea in the morning.")
        out = app.prefetch({"query": "green tea morning"})
        assert out["claims"] == 0 and "green tea" not in out["text"]
        found = app.evidence_bundle({"query": "green tea morning", "include_history": True})
        assert [m["id"] for m in found["memories"]] == [tea]
        assert found["memory_history"]["items"] == []  # no past value: the list it reads is the same
    finally:
        app.close()


def test_memory_search_returns_up_to_six_claims_and_logs_their_ids(tmp_path, state_db):  # noqa: F811
    records = []

    class _Log:
        def write(self, record):
            records.append(record)

        def close(self):
            pass

    app = _app(tmp_path, state_db, prefetch_log=_Log())
    try:
        with app.lock:
            tools = ["teapot", "kettle", "saucer", "ladle", "colander", "whisk", "skillet", "grater"]
            ids = [_accept(app.conn, f"Alex keeps a {w} at home.") for w in tools]
            _accept(app.conn, "The bike is in the garage.")
        status, found = app.call("evidence_bundle", {"query": " ".join(tools), "session_id": "s"})
        assert status == 200 and len(found["memories"]) == sidecar.PREFETCH_CLAIMS == 6 and {m["id"] for m in found["memories"]} < set(ids)
        assert found["memories"][0].keys() == {"id", "kind", "authority", "text", "since", "reviewed"}
        [record] = records
        assert record["tool"] == "evidence_bundle" and record["memories"] == [m["id"] for m in found["memories"]]
        assert "memories" not in app.evidence_bundle({"path": "a.md"})  # reading a note searches nothing
    finally:
        app.close()


class _Index:
    """A warm claim index that finds `ids` for any query; it holds `held` (default: every memory)."""

    def __init__(self, ids, held=None):
        self.ids, self.held = ids, held

    def __len__(self):
        return len(self.ids) if self.held is None else len(self.held)

    def text(self, claim_id):
        return "indexed" if self.held is None or claim_id in self.held else None

    def rank(self, vector, k):
        return [(cid, 0.9) for cid in self.ids][:k]


def test_memory_search_pads_meaning_matches_only_through_a_rare_word(tmp_path, state_db):  # noqa: F811
    app = _app(tmp_path, state_db)
    try:
        with app.lock:
            places = ["museum", "river", "bakery", "station", "park"]
            lisbon = [_accept(app.conn, f"Alex likes the {p} in Lisbon.") for p in places]
            _accept(app.conn, "Alex flew to Lisbon in March.")
            quendorf = _accept(app.conn, "Alex grew up in Quendorf.")
            tea = _accept(app.conn, "Alex drinks green tea.")
        app.evidence.queries = types.SimpleNamespace(vector=lambda model, embedder, q: None, embedder=lambda model: None)
        app.claim_index = _Index([tea])  # meaning finds the tea claim for every query
        search = lambda q: [m["id"] for m in app.memories(q)]  # noqa: E731
        assert len(search("Lisbon")) == 6 and tea in search("Lisbon")  # six hold it: rare, they pad the tea match
        with app.lock:
            _accept(app.conn, "Alex flew to Lisbon in May.")
        assert search("Lisbon") == [tea]  # seven: with a meaning match, a common word pads nothing
        assert search("Lisbon or Quendorf") == [tea, quendorf]  # a rare name still finds its memory
        assert search("the bakery in Lisbon") == [tea, lisbon[2]]  # the rare word picks it among the common ones
    finally:
        app.close()


def test_a_well_known_name_still_finds_its_memories_when_meaning_finds_none(tmp_path, state_db):  # noqa: F811
    """After a restart the claim index is empty until its first sync, and some installs have no dense extra:
    the plain word matches stay (eight memories about Elena: a search for her returns six)."""
    app = _app(tmp_path, state_db)  # no claim index
    try:
        with app.lock:
            ids = [_accept(app.conn, f"Elena {w} the garden on Sunday.") for w in
                   ("waters", "weeds", "mows", "prunes", "rakes", "plants", "digs", "sweeps")]
        for query in ("Elena", "What do we know about Elena?"):
            found = [m["id"] for m in app.memories(query)]
            assert len(found) == sidecar.PREFETCH_CLAIMS and set(found) < set(ids), query
        app.claim_index = _Index([])  # an index with no claims yet is a cold one
        assert len(app.memories("Elena")) == sidecar.PREFETCH_CLAIMS
    finally:
        app.close()


def test_while_the_index_refills_after_a_restart_unindexed_memories_keep_their_word_matches(
        tmp_path, state_db):  # noqa: F811
    """The index refills 32 claims at a time after a restart: a memory it does not hold yet cannot match by
    meaning, so a common word still finds it (eight about Elena, four indexed: a search for her finds the
    four that are not)."""
    app = _app(tmp_path, state_db)
    try:
        with app.lock:
            ids = [_accept(app.conn, f"Elena {w} the garden on Sunday.") for w in
                   ("waters", "weeds", "mows", "prunes", "rakes", "plants", "digs", "sweeps")]
        app.evidence.queries = types.SimpleNamespace(vector=lambda model, embedder, q: None, embedder=lambda model: None)
        app.claim_index = _NoMatch([], held=set(ids[:4]))
        assert sorted(m["id"] for m in app.memories("Elena")) == sorted(ids[4:])
    finally:
        app.close()


class _NoMatch(_Index):
    """A warm claim index in which no memory reaches the similarity floor."""

    def rank(self, vector, k):
        return []


def test_an_off_topic_search_on_a_warm_index_is_not_padded_by_a_common_word(tmp_path, state_db):  # noqa: F811
    """Meaning was asked and found nothing: "Alex passport renewal deadline" gets no "Alex likes ..." memories
    (eight hold "Alex"); a rare word still finds its memory."""
    app = _app(tmp_path, state_db)
    try:
        with app.lock:
            for w in ("tea", "jazz", "rain", "chess", "figs", "trains", "maps", "snow"):
                _accept(app.conn, f"Alex likes {w} a lot.")
            quendorf = _accept(app.conn, "Alex grew up in Quendorf.")
        app.evidence.queries = types.SimpleNamespace(vector=lambda model, embedder, q: None, embedder=lambda model: None)
        app.claim_index = _NoMatch([quendorf])
        assert app.memories("Alex passport renewal deadline") == []
        assert [m["id"] for m in app.memories("Alex in Quendorf")] == [quendorf]
    finally:
        app.close()


def test_the_owners_searches_are_not_logged_as_the_assistants(tmp_path, state_db, monkeypatch):  # noqa: F811
    records = []
    app = _app(tmp_path, state_db, prefetch_log=types.SimpleNamespace(write=records.append, close=lambda: None))
    try:
        with app.lock:
            cid = _accept(app.conn, "Alex keeps the green tea tin on the top shelf.")
        assert "#%d [preference]" % cid in sidecar.render_view(app, "recall green tea tin")  # /quoth recall
        lane = types.SimpleNamespace(episodes=types.SimpleNamespace(search=lambda query, k: {"hits": []}))
        monkeypatch.setattr(app, "assistant_lane", lane)
        app.call("episodes_search", {"query": "green tea", "dry_run": True})  # what the memory page sends
        assert records == []
        from quoth.control.memory import MemoryViews
        sent = []
        monkeypatch.setattr(MemoryViews, "_sidecar", lambda self, method, route, body=None, **kw:
                            sent.append(body) or {"hits": []})
        MemoryViews(sidecar_socket=tmp_path / "s").episodes({"query": "green tea"})
        app.call("episodes_search", sent[0])  # the page's own request, as it reaches the sidecar
        assert sent[0]["dry_run"] is True and records == []
        app.call("episodes_search", {"query": "green tea", "session_id": "s"})  # the assistant's tool call
        assert [r["tool"] for r in records] == ["episode_search"]
        monkeypatch.setattr(app, "assistant_lane", None)
    finally:
        app.close()


def test_memories_sent_with_a_vault_error_are_logged_and_a_bad_query_searches_nothing(tmp_path, state_db,  # noqa: F811
                                                                                    monkeypatch):
    records = []

    class _Log:
        def write(self, record):
            records.append(record)

        def close(self):
            pass

    app = _app(tmp_path, state_db, prefetch_log=_Log())
    try:
        with app.lock:
            cid = _accept(app.conn, "Alex keeps the green tea tin on the top shelf.")
        monkeypatch.setattr(app, "evidence", None)  # the vault search fails: evidence_unconfigured
        status, reply = app.call("evidence_bundle", {"query": "green tea tin", "session_id": "s"})
        assert status == 503 and reply["error"] == "evidence_unconfigured"
        assert [m["id"] for m in reply["memories"]] == [cid]
        [record] = records
        assert record["memories"] == [cid] and record["results"] == [] and record["outcome"] == "evidence_unconfigured"
        searched = []
        monkeypatch.setattr(app, "memories", lambda query: searched.append(query) or [])
        for bad in ("", "   ", "x" * 2049):
            status, reply = app.call("evidence_bundle", {"query": bad})
            assert status == 400 and reply == {"ok": False, "error": "invalid_evidence_request"}
        assert searched == []  # refused before memory was searched
        assert [(r["outcome"], "memories" in r) for r in records[1:]] == [("invalid_evidence_request", False)] * 3
    finally:
        app.close()


def test_a_gated_claim_slot_is_refilled_from_the_pool(tmp_path, state_db, monkeypatch):  # noqa: F811
    """Gate before the cut: dense claims under the floor give their slots to the next candidates."""
    app = _app(tmp_path, state_db, Gate(claims_min_cosine=0.8), hits=[{"locator": "a.md:1-1", "text": "x"}])
    try:
        with app.lock:
            weak = [_accept(app.conn, f"Weak meaning match number {i}.") for i in range(6)]
            strong = _accept(app.conn, "Strong meaning match.")
        dense = [(cid, 0.6) for cid in weak] + [(strong, 0.9)]
        monkeypatch.setattr(app, "_dense_work", lambda q, k, k_claims, now=None: {"hits": [], "claims": dense[:k_claims]})
        out = app.prefetch({"query": "zzz unrelated", "dry_run": True})
        assert out["claims"] == 1 and "Strong meaning match." in out["text"]
        cands = out["detail"]["candidates"]["claims"]
        assert [c["pool"] for c in cands] == [True] * 7 and [c["injected"] for c in cands][-1]
    finally:
        app.close()


def test_k_claims_bounds_dense_and_lexical_claims(tmp_path, state_db, monkeypatch):  # noqa: F811
    app = _app(tmp_path, state_db, hits=[{"locator": "a.md:1-1", "text": "x"}])
    try:
        with app.lock:
            ids = [_accept(app.conn, f"Tea fact number {i}.") for i in range(10)]
        monkeypatch.setattr(app, "_dense_work",
                            lambda q, k, k_claims, now=None: {"hits": [], "claims": [(c, 0.9) for c in ids[:k_claims]]})
        assert app.prefetch({"query": "tea", "dry_run": True, "k_claims": 2})["claims"] == 2
        # More than the default 6 dense claims when the caller asks for them.
        out = app.prefetch({"query": "tea", "dry_run": True, "k_claims": 8})
        assert out["claims"] == 8
        assert all(c["via"] == "dense" for c in out["detail"]["candidates"]["claims"] if c["injected"])
    finally:
        app.close()


def test_dense_and_lexical_ties_both_break_newest_first(tmp_path):
    index = ClaimIndex(min_similarity=0.0)
    for cid in (3, 1, 2):
        index._vectors[cid] = (f"t{cid}", np.array([1.0, 0.0], dtype=np.float32))
    assert [cid for cid, _ in index.rank(np.array([1.0, 0.0]), 3)] == [3, 2, 1]


# ------------------------------------------------------------------ the status line

HITS = [{"locator": "a.md:1-2", "text": "Feed the sourdough starter at 1:5:5.", "note_date": None, "cosine": 0.71}]


def test_shown_evidence_carries_the_standing_hint(tmp_path, state_db):  # noqa: F811
    app = _app(tmp_path, state_db, hits=HITS)
    try:
        text = app.prefetch({"query": "feed the starter"})["text"]
        lines = text.splitlines()
        assert lines[1] == sidecar.VAULT_HEADER and lines[2] == sidecar.VAULT_HINT
        assert "Vault evidence:" not in text
    finally:
        app.close()


def test_an_unavailable_vault_says_so(tmp_path, state_db):  # noqa: F811
    class _Broken(_Hits):
        def bundle(self, *a, **k):
            raise RuntimeError("no snapshot")

    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", state_db=state_db, evidence=_Broken([]),
                        evidence_budget=5.0)
    try:
        out = app.prefetch({"query": "feed the starter"})
        assert out["evidence_status"] == "unavailable"
        assert out["text"] == f"<quoth-recall>\n{sidecar.VAULT_NOTES['unavailable']}\n</quoth-recall>"
    finally:
        app.close()


def test_no_vault_configured_adds_no_line(tmp_path, state_db):  # noqa: F811
    app = _app(tmp_path, state_db, evidence=False)
    try:
        assert app.prefetch({"query": "feed the starter"})["text"] == ""
    finally:
        app.close()


def test_the_serving_default_gate_reports_none_relevant(tmp_path, state_db):  # noqa: F811
    weak = [{"locator": "w.md:1-1", "text": "Unrelated words.", "note_date": None, "cosine": 0.31}]
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", state_db=state_db, evidence=_Hits(weak), evidence_budget=5.0)
    try:
        assert app.gate == relevance.default_gate()
        out = app.prefetch({"query": "capital of Peru", "dry_run": True})
        assert out["evidence"] == 0 and out["detail"]["vault_note"] == "none_relevant"
        assert sidecar.VAULT_NOTES["none_relevant"] in out["text"]
    finally:
        app.close()


# ------------------------------------------------------------------ episode floor basis

def test_the_episode_floor_compares_the_reported_score(tmp_path):
    from quoth import episodes as ep
    from test_episodes import TOMATO, _add, _schema  # noqa: F401
    import sqlite3
    state = tmp_path / "state.db"
    db = sqlite3.connect(state)
    _schema(db)
    db.execute("INSERT INTO sessions(id, source) VALUES ('tg1', 'telegram')")
    db.commit()
    db.close()
    _add(state, [(2, "tg1", "assistant", 1, 0, 1_760_000_010.0, TOMATO)])
    e = ep.Episodes(tmp_path / "e.db", model="hash-ngram")
    try:
        e.ingest(state)
        e.embed(limit=100)
        ids, mat = e._load_matrix()
        target = 0.61996  # reported as 0.62: it must pass a 0.62 floor live as on a dry run
        unit = mat[0] / np.linalg.norm(mat[0])
        other = np.zeros_like(unit)
        other[int(np.argmin(np.abs(unit)))] = 1.0
        other -= unit * float(other @ unit)
        other /= np.linalg.norm(other)
        q = target * unit + np.sqrt(1 - target ** 2) * other
        assert round(float(mat[0] @ q), 4) == 0.62 and float(mat[0] @ q) < 0.62
        hits = e.search("x", k=2, min_score=0.62, query_vector=q)["hits"]
        assert [h["score"] for h in hits] == [0.62]
    finally:
        e.close()


# ------------------------------------------------------------------ flags

def test_the_assistant_lane_floor_has_a_sidecar_flag(monkeypatch):
    seen = {}
    monkeypatch.setattr(sidecar, "Quoth", lambda **kw: seen.update(kw) or (_ for _ in ()).throw(SystemExit(0)))
    with pytest.raises(SystemExit):
        sidecar.main(["--ledger", ":memory:", "--state-db", "", "--assistant-min-score", "0.7"])
    assert seen["episode_min_score"] == 0.7 and seen["owner_min_score"] == D.OWNER_MIN_SCORE
    seen.clear()
    with pytest.raises(SystemExit):
        sidecar.main(["--ledger", ":memory:", "--state-db", ""])
    assert seen["episode_min_score"] == D.ASSISTANT_MIN_SCORE and seen["gate"] == relevance.default_gate()


def test_recall_guide_and_core_say_the_same_of_an_unreviewed_memory(monkeypatch):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    said = "your summary of the owner's words (the quote was checked, the wording was not)"
    for text in (sidecar.CLAIMS_HEADER, sidecar.CLAIMS_HEADER_PAST, CORE_HEADER, plugin.GUIDE):
        flat = " ".join(text.split())
        assert said in flat and "your inference, reviewed by the owner" in flat
