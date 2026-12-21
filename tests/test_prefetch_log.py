"""The prefetch log on isolated synthetic services (no live ledger, snapshot or model): it never
writes to serving or the ledger, never blocks a turn, leaves every answer unchanged at a
bounded cost, and no query or excerpt text reaches its encoded bytes.
"""
from __future__ import annotations

import json
import threading
import time
import tracemalloc

import pytest

from quoth import sidecar
from quoth.ledger import core
from quoth.prefetch_log import PrefetchLog

QUERY = "where did the quarterly zebrafish inventory land"
EXCERPTS = ("aquamarine-excerpt-one", "aquamarine-excerpt-two", "aquamarine-excerpt-three")


class _Pointer:
    """A serving pointer the test can swap while a job runs."""

    def __init__(self, snapshot_id="snap-A"):
        self.snapshot_id = snapshot_id

    def health(self):
        return {"status": "ok", "snapshot_id": self.snapshot_id}


class _Evidence:
    """Synthetic vault: fixed hits, a controllable delay or gate, optional failure."""

    retrieval = "hybrid"

    def __init__(self, cosines=(0.8, 0.75, 0.7), delay=0.0, gate=None, fail=None, swap_to=None):
        self.queries = object()  # the sidecar's prefetch path (with scores), no claim index use
        self.snapshot = _Pointer()
        self.cosines, self.delay, self.gate, self.fail, self.swap_to = cosines, delay, gate, fail, swap_to
        self.calls = 0
        self.started = threading.Event()

    def bundle(self, query, k, model, **_):
        self.calls += 1
        searched = self.snapshot.snapshot_id  # the lease this search holds
        self.started.set()
        if self.swap_to is not None:
            self.snapshot.snapshot_id = self.swap_to  # the pointer moves on mid-job
        if self.gate is not None:
            self.gate.wait(10)
        if self.delay:
            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        hits = [{"locator": f"N{i}.md:1-4", "path": f"N{i}.md", "text": EXCERPTS[i % 3] + " zebrafish",
                 "cosine": c, "named": False, "note_date": None} for i, c in enumerate(self.cosines)]
        return {"hits": hits, "provenance": {"snapshot_id": searched}}


def _app(tmp_path, evidence, *, log=True, budget=0.2, gate=None, reranker=None, max_queue=2000, name="log"):
    plog = PrefetchLog(tmp_path / name, max_queue=max_queue) if log else None
    app = sidecar.Quoth(ledger_path=tmp_path / f"{name}.db", evidence=evidence, evidence_budget=budget,
                        prefetch_log=plog, gate=gate, reranker=reranker)
    return app, plog


def _records(tmp_path, name="log"):
    out = []
    for f in sorted((tmp_path / name).glob("*.jsonl")):
        out += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]
    return out


def _wait_for(plog, tmp_path, pred, name="log", tries=200):
    for _ in range(tries):
        plog.flush()
        recs = _records(tmp_path, name)
        if pred(recs):
            return recs
        time.sleep(0.01)
    raise AssertionError("expected records never appeared")


def _of(recs, kind):
    return [r for r in recs if r["type"] == kind]


def test_the_log_writes_nothing_to_serving_or_the_ledger(tmp_path):
    changes = {}
    for log in (False, True):
        ev = _Evidence(delay=0.01)
        app, _ = _app(tmp_path, ev, log=log, budget=1.0, name=f"w{log}")
        try:
            with app.lock:
                core.seed(app.conn, [{"text": "The zebrafish inventory landed in the north lab."}])
            before = app.conn.total_changes
            for i in range(3):
                app.prefetch({"query": f"{QUERY} {i}", "session_id": "s"})
                app.wait_idle()
            changes[log] = (app.conn.total_changes - before, ev.calls)
        finally:
            app.close()
    assert changes[True] == changes[False] and changes[True][1] == 3


def test_logging_never_blocks_a_turn(tmp_path):
    stuck = threading.Event()
    app, plog = _app(tmp_path, _Evidence(), budget=1.0, max_queue=3)
    real_emit = plog._emit
    plog._emit = lambda item: stuck.wait(10) and real_emit(item)  # the writer thread hangs
    try:
        plog.write({"type": "skip"})  # the writer takes this one and hangs on it
        times = []
        for i in range(20):
            t0 = time.monotonic()
            assert app.prefetch({"query": f"{QUERY} {i}", "session_id": "s"})["evidence_status"] == "ok"
            times.append(time.monotonic() - t0)
            app.wait_idle()
        assert max(times) < 0.5  # the full queue drops records; the turn never waits for it
    finally:
        stuck.set()
        app.close()


def test_write_errors_are_counted(tmp_path):
    plog = PrefetchLog(tmp_path / "log")
    plog.write({"bad": object()})  # not serialisable
    plog.flush()
    assert plog.errors == 1
    plog.close()


@pytest.mark.parametrize("delay,budget", [(0.0, 1.0), (0.3, 0.05)])
def test_answers_are_the_same_with_the_log_on_and_off(tmp_path, delay, budget):
    outs = {}
    for log in (False, True):
        app, _ = _app(tmp_path, _Evidence(cosines=(0.8, 0.7, 0.6, 0.55), delay=delay), log=log,
                      budget=budget, name=f"a{log}")
        try:
            with app.lock:
                core.seed(app.conn, [{"text": "The zebrafish inventory landed in the north lab."},
                                     {"text": "Quarterly counts happen on Mondays."}])
            got = []
            for q in (QUERY, "quarterly zebrafish counts", QUERY):
                got.append(app.prefetch({"query": q, "session_id": "s"}))
                app.wait_idle()
            outs[log] = (got,)
        finally:
            app.close()
    assert outs[True] == outs[False]
    assert {o["evidence_status"] for o in outs[True][0]} == {"ok" if delay == 0 else "slow"}


def test_overhead_of_the_log_is_bounded(tmp_path):
    """Wall time, CPU and memory per turn with the log on vs off, on a synthetic fast vault
    (a test about real time: it measures it)."""
    n = 150
    result = {}
    for log in (False, True):
        app, plog = _app(tmp_path, _Evidence(), log=log, budget=1.0, name=f"o{log}")
        try:
            for i in range(10):  # warm-up
                app.prefetch({"query": f"warm {i} zebrafish", "session_id": "s"})
                app.wait_idle()
            wall, cpu0 = 0.0, time.process_time()
            for i in range(n):
                t0 = time.perf_counter()
                app.prefetch({"query": f"{QUERY} {i}", "session_id": "s"})
                wall += time.perf_counter() - t0
                app.wait_idle()
            if log:
                plog.flush()
            result[log] = (wall / n * 1000, (time.process_time() - cpu0) / n * 1000)
            if log:  # memory: a second bounded run under tracemalloc (it slows allocation)
                tracemalloc.start()
                for i in range(n):
                    app.prefetch({"query": f"{QUERY} m{i}", "session_id": "s"})
                    app.wait_idle()
                plog.flush()
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                result["peak_kib"] = peak / 1024
        finally:
            app.close()
    extra_wall = result[True][0] - result[False][0]
    extra_cpu = result[True][1] - result[False][1]
    print(f"\nprefetch log overhead per turn: wall {result[False][0]:.3f} -> {result[True][0]:.3f} ms "
          f"(+{extra_wall:.3f}), cpu {result[False][1]:.3f} -> {result[True][1]:.3f} ms (+{extra_cpu:.3f}), "
          f"tracemalloc peak {result['peak_kib']:.0f} KiB over {n} turns")
    assert extra_wall < 3.0 and extra_cpu < 3.0 and result["peak_kib"] < 4096  # ms per turn, KiB


def test_no_query_or_excerpt_text_in_the_encoded_log(tmp_path):
    queries = [QUERY, "где лежит квартальная инвентаризация данио", "zebrafish → inventory “quoted”"]
    release = threading.Event()
    ev = _Evidence(gate=release)
    app, plog = _app(tmp_path, ev, budget=0.05)
    try:
        app.prefetch({"query": queries[0], "session_id": "chat-123"})  # slow
        app.prefetch({"query": queries[1], "session_id": "chat-123"})  # busy
        release.set()
        app.wait_idle()
        ev.gate = None
        app.evidence_budget = 1.0
        app.prefetch({"query": queries[2], "session_id": "chat-123"})  # on time
        _wait_for(plog, tmp_path, lambda r: len(_of(r, "prefetch")) == 3)
    finally:
        app.close()
    raw = b"".join(f.read_bytes() for f in (tmp_path / "log").glob("*.jsonl"))
    texts = raw.decode("utf-8")
    # Every word of 4+ characters of each query, and every excerpt, in raw and escaped form.
    needles = {w for q in queries for w in q.split() if len(w) >= 4} | set(EXCERPTS) | {"chat-123"}
    for needle in needles:
        for form in (needle, json.dumps(needle)[1:-1], json.dumps(needle, ensure_ascii=False)[1:-1]):
            assert form.encode("utf-8") not in raw, needle
    assert "zebrafish" not in texts.lower()
    kinds = {r["type"] for r in _records(tmp_path)}
    assert kinds == {"instance", "prefetch"}  # no per-job lines, no counters
