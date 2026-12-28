"""Quoth sidecar + Hermes provider plugin, end to end over a real Unix socket."""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import hashlib
import importlib.util
import json
import time
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import sys
import tempfile
import threading
import types

import numpy as np
import pytest

import quoth

from quoth import relevance, hermes_install, sidecar
from quoth.db import open_db
from quoth.embed.backends import get_embedder
from quoth.embed.store import embed_chunks
from quoth.evals.fixture import STATE_SCHEMA
from quoth.evidence_service import ReadOnlyEvidence
from quoth.ingest import ingest_vault
from quoth.ledger import core
from quoth.ledger.authored import find_authored
from quoth.refresh import sha
from quoth.serving import ServingSnapshot

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def state_db(tmp_path):
    path = tmp_path / "state.db"
    db = sqlite3.connect(path)
    db.executescript(STATE_SCHEMA)
    db.executemany("INSERT INTO sessions(id, source) VALUES (?, ?)", [("tg1", "telegram"), ("tg2", "telegram")])
    db.executemany(
        "INSERT INTO messages(id, session_id, role, active, timestamp, content) VALUES (?,?,?,?,?,?)", [
            (1, "tg1", "user", 1, 1.0, "[Alex] I moved to Quendorf last spring."),
            (2, "tg1", "assistant", 1, 2.0, "Noted. Please accept 1 and 2 for you?"),
            (3, "tg1", "user", 1, 3.0, "yes, accept the Quendorf one and reject the tea one"),
            (4, "tg2", "user", 1, 4.0, "I prefer green tea in the morning."),
            # A review reply: the turn's approving message, sent after every claim a test records.
            (5, "tg1", "user", 1, time.time() + 60, "ok, drop 2"),
        ])
    db.commit()
    db.close()
    return path


@pytest.fixture
def snapshot_db(vault, db_path):
    conn = open_db(db_path)
    ingest_vault(conn, vault)
    embed_chunks(conn, get_embedder("hash-ngram"), batch_size=8)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    db_path.with_suffix(".manifest.json").write_text(json.dumps({
        "db": str(db_path.resolve()), "db_sha256": sha(db_path), "db_bytes": db_path.stat().st_size,
        "status": "frozen_current_vault_candidate", "integrity": "ok",
        "schema": "validate_evidence_db"}))
    return db_path


@pytest.fixture
def served(tmp_path, state_db, snapshot_db):
    # AF_UNIX paths are capped near 104 bytes on macOS; pytest's tmp_path is too long.
    short = Path(tempfile.mkdtemp(prefix="mn"))
    # hash-ngram cosines sit under the serving gate's bge-m3 floor: no gate here.
    app = sidecar.Quoth(ledger_path=tmp_path / "ledger.db", state_db=state_db,
                            evidence=ReadOnlyEvidence(ServingSnapshot(str(snapshot_db))),
                            model="hash-ngram", gate=relevance.Gate())
    server = sidecar.SidecarServer(short / "s.sock", app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield app, server
    server.shutdown()
    server.server_close()
    app.close()
    shutil.rmtree(short, ignore_errors=True)


# ------------------------------------------------------------------ plugin loading

@dataclass(frozen=True)
class RecallStatus:
    provider_label: str
    count: int
    glyph: str = "*"


def _load_plugin(monkeypatch, plugin_dir: Path):
    """Import the plugin package as Hermes would, with a minimal stand-in for agent.memory_provider."""
    from abc import ABC

    mp = types.ModuleType("agent.memory_provider")

    class MemoryProvider(ABC):
        def on_turn_start(self, turn_number, message, **kwargs):  # Hermes's base class does nothing
            pass

    mp.MemoryProvider = MemoryProvider
    mp.RecallStatus = RecallStatus
    mp.is_trivial_prompt = lambda t: not (t or "").strip() or (t or "").strip().lower() in ("ok", "thanks")
    mp.spawn_context_thread = lambda target, *, name, daemon=True, args=(), kwargs=None: threading.Thread(
        target=target, args=args, kwargs=kwargs or {}, name=name, daemon=daemon)
    agent = types.ModuleType("agent")
    agent.memory_provider = mp
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.memory_provider", mp)
    name = "_quoth_test_plugin"
    spec = importlib.util.spec_from_file_location(name, plugin_dir / "__init__.py",
                                                  submodule_search_locations=[str(plugin_dir)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    module.watch_core_loop = module._watch_core  # for the test of the loop itself
    monkeypatch.setattr(module, "_watch_core", lambda *args: None)  # the background check runs nothing here
    module.run_hermes_refresh = module._request_prompt_refresh  # for the test of the command itself
    monkeypatch.setattr(module, "_request_prompt_refresh", lambda home, chat=None: 0)  # no test starts a Hermes
    monkeypatch.setattr(module._client, "NOTES", [])  # the client module outlives the package in sys.modules
    return module


@pytest.fixture
def provider(served, monkeypatch, tmp_path):
    _, server = served
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")

    class Ctx:
        provider = None

        def register_memory_provider(self, p):
            self.provider = p

    ctx = Ctx()
    plugin.register(ctx)
    p = ctx.provider
    monkeypatch.setenv("QUOTH_SOCKET", str(server.socket_path))
    assert p.name == "quoth" and p.is_available()
    p.initialize("tg1", hermes_home=str(tmp_path), platform="telegram", agent_context="primary")
    return p


def _call(p, tool, **args):
    return json.loads(p.handle_tool_call(tool, args))


# ------------------------------------------------------------------ tests

def test_find_authored_locates_only_owner_text_in_session(state_db):
    assert find_authored(state_db, "tg1", "moved to Quendorf") == "hermes:tg1:1"
    assert find_authored(state_db, "tg1", "Please accept 1 and 2") is None  # assistant text
    assert find_authored(state_db, "tg2", "moved to Quendorf") is None  # other session
    assert find_authored(state_db, "tg1", "short") is None


def test_propose_origin_comes_from_verified_quote_not_caller(provider, served):
    app, _ = served
    inferred = _call(provider, "propose_claim", text="Alex likes long walks.", kind="preference",
                     reason="mentioned twice")
    assert inferred["ok"] and inferred["claim"]["origin"] == "assistant_proposal"
    assert inferred["claim"]["review_status"] == "pending"

    stated = _call(provider, "propose_claim", text="Alex lives in Quendorf.", kind="identity",
                   reason="the owner said so", quote="moved to Quendorf", auto=True)
    assert stated["claim"]["origin"] == "owner_statement"
    assert stated["claim"]["evidence_locator"] == "hermes:tg1:1"
    assert stated["auto_accepted"] is True  # the owner's verified words, auto

    forged = _call(provider, "propose_claim", text="Alex hates walks.", kind="preference",
                   reason="x", quote="Please accept 1 and 2")
    assert forged == {"ok": False, "error": "quote_not_found"}
    with app.lock:
        assert app.conn.execute("SELECT count(*) FROM claims").fetchone()[0] == 2


def test_review_needs_owners_approval_quote(provider):
    tea = _call(provider, "propose_claim", text="Alex drinks green tea.", kind="preference", reason="r")
    cid = tea["claim"]["id"]
    queue = _call(provider, "review_claims", action="queue")
    assert queue["ok"] and [c["id"] for c in queue["claims"]] == [cid]

    assert _call(provider, "review_claims", action="reject", ids=[cid]) == {
        "ok": False, "error": "approval_quote_required"}
    assert _call(provider, "review_claims", action="reject", ids=[cid],
                 approval_quote="Please accept 1 and 2")["error"] == "approval_quote_not_found"
    # Decisions take the review grammar, whole: a fragment of an older message approves nothing.
    assert _call(provider, "review_claims", action="reject", ids=[cid],
                 approval_quote="reject the tea one")["error"] == "approval_quote_not_found"
    done = _call(provider, "review_claims", action="reject", ids=[cid], approval_quote="ok, drop 2")
    assert done["ok"] and done["results"][0]["review_status"] == "rejected"
    assert done["approval_locator"] == "hermes:tg1:5"
    again = _call(provider, "review_claims", action="accept", ids=[cid], approval_quote="ok, drop 2")
    assert again["errors"] == [{"id": cid, "error": "not_pending"}]


def test_review_decisions_refused_outside_primary_session(provider):
    cid = _call(provider, "propose_claim", text="Alex owns a bike.", kind="environment",
                reason="r")["claim"]["id"]
    provider._context = "cron"
    out = _call(provider, "review_claims", action="accept", ids=[cid],
                approval_quote="accept the Quendorf one")
    assert out == {"ok": False, "error": "review_requires_primary_session"}
    assert _call(provider, "review_claims", action="queue")["ok"]


def test_prefetch_serves_accepted_claims_and_evidence_only(provider, served):
    app, _ = served
    _call(provider, "propose_claim", text="Alex keeps tomatoes and basil.", kind="environment",
          reason="pending only")
    assert "keeps tomatoes and basil" not in provider.prefetch("tomatoes basil", session_id="tg1")
    stated = _call(provider, "propose_claim", text="Alex grows tomatoes on the balcony.",
                   kind="environment", reason="r", quote="moved to Quendorf", auto=True)
    assert stated["auto_accepted"]
    text = provider.prefetch("tomatoes balcony", session_id="tg1")
    assert text.startswith("<quoth-recall>") and "grows tomatoes on the balcony" in text
    assert "keeps tomatoes and basil" not in text
    assert "Vault evidence" in text and ".md:" in text
    status = provider.recall_status()
    assert status.provider_label == "Quoth" and status.count >= 2
    assert provider.prefetch("ok", session_id="tg1") == "" and provider.recall_status() is None


def test_evidence_tool_matches_read_only_mcp(provider, snapshot_db):
    from quoth.mcp_server import build_server
    fn = build_server(str(snapshot_db))._tool_manager.get_tool("evidence_bundle").fn
    via_plugin = _call(provider, "evidence_bundle", query="tomatoes basil", k=4)
    assert via_plugin.pop("ok") is True and via_plugin.pop("memories") == []  # a search searches memory too
    assert via_plugin == json.loads(fn(query="tomatoes basil", k=4, model="hash-ngram"))
    assert _call(provider, "evidence_bundle", query="", k=4)["error"] == "invalid_evidence_request"


def test_evidence_tool_adds_past_values_only_when_asked(provider, served):
    app, _ = served
    with app.lock:
        ids = []
        for text in ("Alex keeps the bike in the cellar.", "Alex keeps the bike in the hallway."):
            cid = core.propose(app.conn, text=text, kind="environment", origin="assistant_proposal",
                               proposer="t", subject_key="bike.place")["claim"]["id"]
            core.accept(app.conn, cid, actor="t")
            ids.append(cid)
    plain = _call(provider, "evidence_bundle", query="Where did Alex keep the bike?")
    assert plain["ok"] is True and "memory_history" not in plain  # the MCP-identical reply by default
    out = _call(provider, "evidence_bundle", query="Where did Alex keep the bike?", include_history=True)
    history = out["memory_history"]
    assert "not current facts" in history["note"]
    [item] = history["items"]
    assert item["current"]["id"] == ids[1] and "valid_to" not in item["current"]
    [past] = item["previous"]
    assert past["id"] == ids[0] and past["replaced_by"] == ids[1] and past["valid_to"]
    assert past["label"].startswith("previously (from ")
    assert out["hits"] == plain["hits"]
    assert _call(provider, "evidence_bundle", query="bike", include_history="yes")["error"] == "invalid_include_history"
    schema = provider.get_tool_schemas()[2]["parameters"]["properties"]["include_history"]
    assert schema["type"] == "boolean"


def test_memories_come_back_when_vault_evidence_is_unavailable(provider, served, monkeypatch):
    from quoth.serving import SnapshotUnavailable
    app, _ = served
    with app.lock:
        cid = core.propose(app.conn, text="Alex keeps the bike in the cellar.", kind="environment",
                           origin="assistant_proposal", proposer="t")["claim"]["id"]
        core.accept(app.conn, cid, actor="t")

    def down(*args, **kwargs):
        raise SnapshotUnavailable("no snapshot")

    monkeypatch.setattr(app.evidence, "bundle", down)
    out = _call(provider, "evidence_bundle", query="Where does Alex keep the bike?")
    assert out["ok"] is False and out["error"] == "evidence_unavailable"  # the code the plugin handles
    assert [m["id"] for m in out["memories"]] == [cid]
    with pytest.raises(sidecar.SidecarError) as err:  # and the status stays 503
        app.evidence_bundle({"query": "Where does Alex keep the bike?"})
    assert err.value.status == 503 and [m["id"] for m in err.value.extra["memories"]] == [cid]
    monkeypatch.setattr(app, "evidence", None)  # evidence not configured at all
    out = _call(provider, "evidence_bundle", query="bike")
    assert out["error"] == "evidence_unconfigured" and [m["id"] for m in out["memories"]] == [cid]
    assert "memories" not in _call(provider, "evidence_bundle", path="a.md")  # a note read searches nothing


def test_built_in_memory_is_not_mirrored_and_what_was_stays_reviewable(provider, served):
    app, _ = served
    assert "on_memory_write" not in vars(type(provider))  # Hermes's own writes stay with Hermes
    assert provider._client.get("/v1/mirror")["error"] == "not_found"  # no such path, whatever the method
    with app.lock:  # what an earlier release copied
        cid = core.propose(app.conn, text="Alex's cat is called Pixel.", kind="unclassified", origin="imported",
                           proposer="builtin_user")["claim"]["id"]
    assert cid in [c["id"] for c in _call(provider, "review_claims", action="queue")["claims"]]


def test_core_block(provider, served):
    app, _ = served
    assert "Quoth memory" in provider.system_prompt_block()
    # Accepted claims reach the core on the next session start.
    cid = _call(provider, "propose_claim", text="Alex lives in Quendorf.", kind="identity",
                reason="r", quote="moved to Quendorf", auto=True)["claim"]["id"]
    provider.initialize("tg1", hermes_home="/nonexistent", agent_context="primary")
    assert "- Alex lives in Quendorf." not in provider.system_prompt_block()  # added, not yet reviewed
    with app.lock:
        assert core.get(app.conn, cid)["review_status"] == "accepted"
        core.accept(app.conn, cid)  # the owner's review
    provider.initialize("tg1", hermes_home="/nonexistent", agent_context="primary")
    assert "- Alex lives in Quendorf." in provider.system_prompt_block()


def test_sidecar_down_degrades_quietly(monkeypatch, tmp_path):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    p = plugin.QuothMemoryProvider(socket_path=str(tmp_path / "missing.sock"))
    p.initialize("tg1", hermes_home=str(tmp_path))
    assert p.prefetch("anything at all", session_id="tg1") == ""
    assert json.loads(p.handle_tool_call("evidence_bundle", {"query": "x"})) == {
        "ok": False, "error": "sidecar_unavailable"}
    assert "Quoth memory" in p.system_prompt_block()


def test_stale_socket_replaced_and_live_socket_refused(tmp_path, served):
    _, server = served
    with pytest.raises(RuntimeError, match="another sidecar"):
        sidecar.SidecarServer(server.socket_path, server.app)
    short = Path(tempfile.mkdtemp(prefix="mn"))
    try:
        stale = short / "s.sock"
        import socket as _s
        s = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
        s.bind(str(stale))
        s.close()  # bound, never listening: a dead process's leftover
        srv = sidecar.SidecarServer(stale, server.app)
        assert oct(os.stat(stale).st_mode & 0o777) == "0o660"
        srv.server_close()
        assert not stale.exists()
    finally:
        shutil.rmtree(short, ignore_errors=True)


def test_plugin_install_copies_files_and_refuses_overwrite(tmp_path):
    out = hermes_install.install(tmp_path)
    target = tmp_path / "plugins" / "quoth"
    assert out["installed"] == str(target)
    assert sorted(p.name for p in target.iterdir()) == sorted(
        hermes_install.FILES + (hermes_install.MARKER, "skills"))
    assert sorted(p.name for p in (target / "skills").iterdir()) == sorted(hermes_install.SKILLS)
    with pytest.raises(FileExistsError):
        hermes_install.install(tmp_path)
    hermes_install.install(tmp_path, force=True)
    assert not [p for p in (tmp_path / "plugins").iterdir() if p.name.startswith(".")]
    manifest = (target / "plugin.yaml").read_text()
    from quoth import __version__
    assert f"version: {__version__}" in manifest


class _SlowEvidence:
    """Evidence stand-in that blocks until released, like a cold bge-m3 load."""

    def __init__(self):
        self.release = threading.Event()
        self.calls = 0

    def bundle(self, query, k, model):
        self.calls += 1
        self.release.wait(10)
        return {"hits": [{"locator": "n.md:1-2", "text": "slow hit", "note_date": None}]}


def test_prefetch_answers_with_claims_when_evidence_is_slow(tmp_path, state_db):
    slow = _SlowEvidence()
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", state_db=state_db, evidence=slow,
                            evidence_budget=0.2)
    try:
        app.propose({"text": "Alex lives in Quendorf.", "kind": "identity", "reason": "r",
                     "quote": "moved to Quendorf", "auto": True, "session_id": "tg1"})
        first = app.prefetch({"query": "where does Alex live Quendorf"})
        assert first["evidence_status"] == "slow" and first["claims"] == 1
        assert "lives in Quendorf" in first["text"] and "slow hit" not in first["text"]
        # The model is told the vault was late, not that nothing was found.
        assert sidecar.VAULT_NOTES["late"] in first["text"]
        # Still running: the next turn skips evidence instead of queueing behind it.
        second = app.prefetch({"query": "Quendorf"})
        assert second["evidence_status"] == "busy" and slow.calls == 1
        assert sidecar.VAULT_NOTES["late"] in second["text"]
        slow.release.set()
        for _ in range(100):
            if app._evidence_future.done():
                break
            threading.Event().wait(0.02)
        third = app.prefetch({"query": "Quendorf again"})
        assert third["evidence_status"] == "ok" and "slow hit" in third["text"]
        assert "Vault evidence:" not in third["text"] and sidecar.VAULT_HINT in third["text"]
    finally:
        slow.release.set()
        app.close()


def test_client_disconnect_is_quiet(served, capsys):
    import socket as _s
    _, server = served
    s = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
    s.connect(str(server.socket_path))
    body = b'{"query": "tomatoes basil"}'
    s.sendall(b"POST /v1/prefetch HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
              b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
    s.setsockopt(_s.SOL_SOCKET, _s.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
    s.close()  # hang up before reading the reply
    threading.Event().wait(0.5)
    assert "Traceback" not in capsys.readouterr().err


def test_presort_suggest_then_apply_with_approval(provider, served):
    app, _ = served
    with app.lock:
        core.seed(app.conn, [{"text": "Alex drinks green tea."}, {"text": "Alex likes long walks."},
                             {"text": "Old fact nobody needs."}, {"text": "Alex drinks green tea daily."}])
    queue = _call(provider, "review_claims", action="queue", suggested=False)
    tea, walks, old, tea2 = [c["id"] for c in queue["claims"]]
    assert all(c["suggestion"] is None for c in queue["claims"])

    # Presort needs no approval and changes no claim.
    out = _call(provider, "review_claims", action="suggest", id=tea, suggestion="accept",
                kind="preference")
    assert out["ok"] and out["suggestion"]["suggested_kind"] == "preference"
    _call(provider, "review_claims", action="suggest", id=walks, suggestion="accept",
          kind="taste", text="Alex enjoys long walks.")
    _call(provider, "review_claims", action="suggest", id=old, suggestion="stale", note="outdated")
    assert _call(provider, "review_claims", action="suggest", id=tea2, suggestion="accept") == {
        "ok": False, "error": "kind_required"}  # unclassified needs a kind
    _call(provider, "review_claims", action="suggest", id=tea2, suggestion="duplicate", duplicate_of=tea)
    assert _call(provider, "review_claims", action="summary")["presort"] == {
        "accept": 2, "duplicate": 1, "stale": 1}
    assert _call(provider, "review_claims", action="queue", suggested=False)["claims"] == []
    with app.lock:
        assert {c["review_status"] for c in core.review_queue(app.conn, 10)} == {"pending"}

    assert _call(provider, "review_claims", action="apply", ids=[tea, walks, old, tea2])["error"] == \
        "approval_quote_required"
    done = _call(provider, "review_claims", action="apply", ids=[tea, walks, old, tea2],
                 approval_quote="ok, drop 2")
    assert not done["errors"]
    applied = {r["id"]: r for r in done["results"]}
    assert applied[old]["review_status"] == "rejected"
    assert applied[tea2]["review_status"] == "rejected"
    with app.lock:
        accepted = {c["text"]: c["kind"] for c in core.recall(app.conn, "Alex tea walks", k=10)}
        assert core.get(app.conn, tea2)["review_note"].startswith(f"duplicate of #{tea}")
    assert accepted == {"Alex drinks green tea.": "preference", "Alex enjoys long walks.": "taste"}
    assert _call(provider, "review_claims", action="summary")["presort"] == {}


def test_presort_rejects_bad_targets(provider, served):
    app, _ = served
    with app.lock:
        core.seed(app.conn, [{"text": "Fact one."}])
        cid = core.review_queue(app.conn, 1)[0]["id"]
    assert _call(provider, "review_claims", action="suggest", id=cid, suggestion="duplicate",
                 duplicate_of=cid)["error"] == "duplicate_of_not_current"
    assert _call(provider, "review_claims", action="suggest", id=999, suggestion="stale")["error"] == "not_found"
    assert _call(provider, "review_claims", action="apply", ids=[cid],
                 approval_quote="ok, drop 2")["errors"] == [{"id": cid, "error": "no_suggestion"}]


def test_dense_claim_recall_finds_meaning_without_shared_words(provider, served):
    app, _ = served
    stated = _call(provider, "propose_claim", text="Alex lives in Quendorf.", kind="identity",
                   reason="r", quote="moved to Quendorf", auto=True)
    assert stated["auto_accepted"]
    with app.lock:
        core.seed(app.conn, [{"text": "Quendorf pending fact."}])  # pending: never served
    assert app.claim_index is not None
    while app.sync_claims():
        pass
    assert len(app.claim_index) == 1
    query = "Uendorfian neighbourhoods"  # no shared word stem, close in characters
    with app.lock:
        assert core.recall(app.conn, query) == []  # no shared word
    app.claim_index.min_similarity = 0.2  # hash-ngram test vectors are coarser than bge-m3
    text = provider.prefetch(query, session_id="tg1")
    assert "lives in Quendorf" in text and "pending fact" not in text
    # A retired claim leaves the index on the next sync and is never served from a stale vector.
    with app.lock:
        core.forget(app.conn, stated["claim"]["id"], reason="moved")
    assert "lives in Quendorf" not in provider.prefetch(query + " again", session_id="tg1")
    app.sync_claims()
    assert len(app.claim_index) == 0


def test_claim_sync_waits_for_quiet_and_catches_up_in_batches(monkeypatch):
    """Busy (live turns running): a pass embeds nothing. Quiet: batches until one embeds none."""
    waits, batches = iter([False, True, True, False]), iter([2, 0])  # busy; quiet: a batch of 2, then 0; busy
    synced, passes = [], []

    class App:
        recently_queried = staticmethod(lambda: True)

        def sync_claims(self):
            synced.append(1)
            return next(batches)

    def wait(seconds):  # the clock: the idle wait between passes, three passes in all
        passes.append(seconds)
        if len(passes) >= 3:
            raise KeyboardInterrupt  # ends the loop, which has no other end

    app = App()

    def quiet(busy):
        assert busy == app.recently_queried
        return next(waits)

    monkeypatch.setattr(sidecar, "_wait_quiet", quiet)
    with pytest.raises(KeyboardInterrupt):
        sidecar._claim_sync_loop(app, 60.0, wait)
    assert passes == [60.0, 60.0, 60.0] and len(synced) == 2


def test_a_turn_during_the_claim_index_rebuild_waits_for_one_small_batch_only(tmp_path, state_db, monkeypatch):
    """After a restart the index refills from every accepted claim; a turn that arrives during a batch
    finds the rebuild stopped at the end of it."""
    batches, turn = [], []

    class Embedder:
        def embed_passages(self, texts):
            batches.append(len(texts))
            turn.append(True)  # a live turn arrives while this batch embeds
            return np.ones((len(texts), 2), dtype=np.float32)

    def stop(seconds):
        raise KeyboardInterrupt  # ends the loop, which has no other end

    queries = types.SimpleNamespace(embedder=lambda model: Embedder())
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", state_db=state_db, gate=relevance.Gate(),
                        evidence=types.SimpleNamespace(queries=queries))
    try:
        with app.lock:
            core.seed(app.conn, [{"text": f"Fact {n}.", "kind": "preference"} for n in range(10)])
            for claim in core.review_queue(app.conn, 10):
                core.accept(app.conn, claim["id"], actor="t")
        monkeypatch.setattr(sidecar, "_wait_quiet", lambda busy: not turn)
        with pytest.raises(KeyboardInterrupt):
            sidecar._claim_sync_loop(app, 60.0, stop)
        assert batches == [4]
    finally:
        app.close()


def test_memory_command_views(provider, served, monkeypatch):
    app, server = served
    plugin = sys.modules["_quoth_test_plugin"]
    commands = {}

    class Ctx:
        def register_memory_provider(self, p):
            pass

        def register_command(self, name, handler, description, args_hint):
            assert not args_hint.startswith("<")
            commands[name] = handler

    plugin.register(Ctx())
    assert "memory" not in commands  # Hermes has a built-in /memory
    memory = commands["quoth"]
    stated = _call(provider, "propose_claim", text="Alex lives in Quendorf.", kind="identity",
                   reason="r", quote="moved to Quendorf", auto=True)
    cid = stated["claim"]["id"]
    with app.lock:
        core.accept(app.conn, cid)  # the owner's review: it may enter the core
        core.seed(app.conn, [{"text": "Alex drinks green tea."}])
        tea = core.review_queue(app.conn, 1)[0]["id"]
    _call(provider, "review_claims", action="suggest", id=tea, suggestion="accept", kind="preference")

    health = memory("")
    assert "1 accepted, 1 pending" in health and "Presort: accept 1" in health and "/quoth core" in health
    assert "- Alex lives in Quendorf." in memory("core")
    queue = memory("queue")
    assert "Memory review: 1 waiting" in queue and "remember 1" in queue and "Other 1" in queue
    assert "say 'review memory' in chat" in queue.lower() and "[unclassified" not in queue
    assert f"#{tea} Alex drinks green tea. — remember" in memory("queue remember")
    assert memory("queue accept") == memory("queue remember")
    assert memory("queue oth").startswith("Other: 1 waiting\n")  # topic, by prefix
    assert memory("queue zebra").startswith("No group called 'zebra'")
    item = memory(f"item {cid}")
    assert "origin: owner_statement (quote verified)" in item and "auto_accepted by auto" in item
    assert "green tea" in memory("find tea") and memory("find zebra") == "Nothing found."
    recall = memory("recall where does Alex live Quendorf")
    assert f"#{cid} [identity] Alex lives in Quendorf." in recall and "Vault (" in recall
    assert memory("nonsense") .startswith("/quoth —")
    monkeypatch.setenv("QUOTH_SOCKET", "/nonexistent.sock")
    assert memory("") == "Quoth sidecar is not reachable right now."


def test_prefetch_log_records_turns_and_tool_calls_without_text(provider, served, tmp_path):
    from quoth.evals.online import online
    from quoth.prefetch_log import PrefetchLog, session_hash
    app, _ = served
    log_dir = tmp_path / "plog"
    app.prefetch_log = PrefetchLog(log_dir, days=30)
    query = "where do tomatoes and basil grow in the garden"
    assert provider.prefetch(query, session_id="tg1")
    assert _call(provider, "evidence_bundle", query="south bed tomatoes", k=3)["ok"]
    assert _call(provider, "propose_claim", text="Alex likes basil.", kind="taste", reason="r")["ok"]
    app.prefetch_log.flush()
    files = list(log_dir.glob("prefetch-*.jsonl"))
    assert len(files) == 1 and oct(files[0].stat().st_mode & 0o777) == "0o600"
    raw = files[0].read_text()
    assert "tomatoes" not in raw and "basil" not in raw and "tg1" not in raw
    turn, tool, outcome = [r for r in map(json.loads, raw.splitlines()) if r["type"] in ("prefetch", "tool")]
    assert turn["type"] == "prefetch" and turn["session"] == session_hash("tg1")
    assert turn["query_len"] == len(query) and len(turn["query_sha256"]) == 64
    assert set(turn["stores"]) >= {"claims", "vault"} and turn["status"]["vault"] == "ok"
    assert all({"locator", "score", "injected"} <= set(h) for h in turn["stores"]["vault"])
    assert {"total", "claims_lexical", "vault"} <= set(turn["ms"])
    assert tool["type"] == "tool" and tool["tool"] == "evidence_bundle"
    assert tool["session"] == turn["session"] and tool["k"] == 3 and tool["results"]
    assert (outcome["tool"], outcome["outcome"], outcome["session"]) == ("propose_claim", "add", turn["session"])
    report = online(log_dir)
    assert report["turns"] == 1 and report["probable_miss_rate"] == 1.0
    assert report["injected_rate"]["vault"] == 1.0 and "tomatoes" not in json.dumps(report)


def test_plugin_socket_rule(monkeypatch, tmp_path):
    """QUOTH_SOCKET, else the provider config, else $QUOTH_HOME/quoth.sock, else the XDG default."""
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    for name in ("QUOTH_SOCKET", "QUOTH_HOME", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert plugin._socket_path(None) == str(tmp_path / "home" / ".local" / "share" / "quoth" / "quoth.sock")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert plugin._socket_path(None) == str(tmp_path / "xdg" / "quoth" / "quoth.sock")
    monkeypatch.setenv("QUOTH_HOME", str(tmp_path / "qh"))
    assert plugin._socket_path(None) == str(tmp_path / "qh" / "quoth.sock")
    # The sidecar's own default resolves the same way.
    assert str(sidecar.default_socket()) == str(tmp_path / "qh" / "quoth.sock")
    (tmp_path / "quoth.json").write_text('{"socket": "/cfg/q.sock"}')
    assert plugin._socket_path(str(tmp_path)) == "/cfg/q.sock"
    monkeypatch.setenv("QUOTH_SOCKET", "/env/q.sock")
    assert plugin._socket_path(str(tmp_path)) == "/env/q.sock"


def test_plugin_save_config_keeps_other_settings(monkeypatch, tmp_path):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    (tmp_path / "quoth.json").write_text('{"auto_recall_platforms": ["cli"]}')
    plugin.QuothMemoryProvider().save_config({"socket": "/s/q.sock"}, str(tmp_path))
    assert json.loads((tmp_path / "quoth.json").read_text()) == {
        "auto_recall_platforms": ["cli"], "socket": "/s/q.sock"}


def test_tool_schemas_speak_of_the_owner_and_bound_their_inputs(monkeypatch):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    schemas = plugin.QuothMemoryProvider("/nonexistent.sock").get_tool_schemas()
    text = json.dumps(schemas) + plugin.GUIDE
    assert "Telegram" not in text and "the owner" in text
    propose = plugin.PROPOSE_SCHEMA["parameters"]["properties"]
    assert propose["text"]["maxLength"] == core.MAX_CLAIM_CHARS
    assert (propose["quote"]["minLength"], propose["quote"]["maxLength"]) == (8, 500)
    review = plugin.REVIEW_SCHEMA["parameters"]["properties"]
    assert review["evidence_locator"]["maxLength"] == core.MAX_LOCATOR_CHARS
    assert review["text"]["maxLength"] == core.MAX_CLAIM_CHARS
    assert all(b in review["bucket"]["description"] for b in core.JUNK_BUCKETS)
    assert plugin.EPISODE_SCHEMA["parameters"]["properties"]["who"]["enum"] == ["assistant", "owner"]
    for schema in (plugin.EVIDENCE_SCHEMA, plugin.EPISODE_SCHEMA):
        assert schema["parameters"]["properties"]["query"]["maxLength"] == 2048


def test_plugin_proposer_names_the_assistant_and_its_context(monkeypatch):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    sent = []

    class Client:
        def post(self, route, body, timeout):
            sent.append((route, body))
            return {"ok": True}

    p = plugin.QuothMemoryProvider("/nonexistent.sock")
    p._client = Client()
    p.handle_tool_call("propose_claim", {"text": "t", "kind": "taste", "reason": "r"})
    p._context = "cron"
    p.handle_tool_call("review_claims", {"action": "queue"})
    p.handle_tool_call("episode_search", {"query": "q"})
    assert sent[0][1]["proposer"] == "assistant"
    assert sent[1][1]["proposer"] == "assistant:cron" and sent[1][1]["context"] == "cron"
    assert sent[2][1]["who"] == "assistant"


@pytest.mark.parametrize("injected", [
    "[kanban] wake: task 12 is due",
    "[Cron delivery: Morning Brief]\nYou moved to Quendorf last spring.",
    "[Continuing toward your standing goal]\nI moved to Quendorf last spring.",
    "[IMPORTANT: Background process proc_a exited (exit code 0).]",
    "[Alex] [kanban] wake: I moved to Quendorf last spring.",
    "[OUT-OF-BAND USER MESSAGE — a direct message] I moved to Quendorf last spring.",
    "A background subagent you dispatched earlier has finished. I moved to Quendorf.",
])
def test_injected_user_turns_never_count_as_owners_words(tmp_path, injected):
    from quoth.ledger.authored import StateDbVerifier, owner_message
    db = sqlite3.connect(tmp_path / "s.db")
    db.executescript(STATE_SCHEMA + "INSERT INTO sessions(id, source) VALUES ('tg1', 'telegram');")
    db.execute("INSERT INTO messages(id, session_id, role, active, timestamp, content) VALUES (1, 'tg1', 'user', 1, 1.0, ?)",
               (injected,))
    db.commit()
    db.close()
    assert owner_message(tmp_path / "s.db", "hermes:tg1:1") is None
    assert not StateDbVerifier(tmp_path / "s.db")("hermes:tg1:1", "moved to Quendorf")


@pytest.mark.parametrize("kind", ["hidden", "internal_notification", "async_delegation_complete", "process_complete"])
def test_injected_display_kind_never_counts_as_owners_words(tmp_path, kind):
    from quoth.ledger.authored import owner_message
    db = sqlite3.connect(tmp_path / "s.db")
    db.executescript(STATE_SCHEMA + """
        INSERT INTO sessions(id, source) VALUES ('tg1', 'telegram');
        INSERT INTO messages(id, session_id, role, active, timestamp, content, display_kind) VALUES
            (1, 'tg1', 'user', 1, 1.0, 'I moved to Quendorf last spring.', NULL),
            (2, 'tg1', 'user', 1, 2.0, 'I moved to Quendorf last spring.', NULL);
    """)
    db.execute("UPDATE messages SET display_kind = ? WHERE id = 1", (kind,))
    db.commit()
    db.close()
    assert owner_message(tmp_path / "s.db", "hermes:tg1:1") is None
    assert owner_message(tmp_path / "s.db", "hermes:tg1:2")["text"] == "I moved to Quendorf last spring."


class _DelayedEvidence:
    def __init__(self, delay):
        self.delay = delay

    def bundle(self, query, k, model):
        time.sleep(self.delay)
        return {"hits": [{"locator": "n.md:1-2", "text": "late hit", "note_date": None}]}


def test_prefetch_query_is_owners_payload_only():
    assert sidecar.prefetch_query("[Alex] where did I move?") == "where did I move?"
    assert sidecar.prefetch_query('[Replying to: "The assistant said a long thing"]\n\n[Alex] and the other one?') == \
        "and the other one?"
    for injected in ("[kanban] wake: task 12 is due", "[Cron delivery: Morning Brief]\nreport",
                     "[IMPORTANT: Background process proc_a exited (exit code 0).]", "   "):
        assert sidecar.prefetch_query(injected) == ""
    assert sidecar.prefetch_query("plain eval question?") == "plain eval question?"
    assert len(sidecar.prefetch_query("x" * 20000)) == sidecar.QUERY_MAX_CHARS


def test_injected_turn_skips_prefetch_and_is_logged(tmp_path, state_db):
    from quoth.prefetch_log import PrefetchLog
    slow = _SlowEvidence()
    plog = PrefetchLog(tmp_path / "log")
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", state_db=state_db, evidence=slow, prefetch_log=plog)
    try:
        out = app.prefetch({"query": "[kanban] wake: task 12 is due", "session_id": "k1"})
        assert out["evidence_status"] == "skipped" and slow.calls == 0
        plog.flush()
        records = [json.loads(line) for f in (tmp_path / "log").glob("*.jsonl") for line in f.open()]
        assert [r["type"] for r in records if r["type"] != "instance"] == ["skip"]
    finally:
        slow.release.set()
        app.close()


def test_dry_run_can_wait_for_the_vault_live_turns_cannot(tmp_path, state_db):
    app = sidecar.Quoth(ledger_path=tmp_path / "l.db", state_db=state_db,
                        evidence=_DelayedEvidence(0.4), evidence_budget=0.1)
    try:
        assert app.prefetch({"query": "where is the shed"})["evidence_status"] == "slow"
        time.sleep(0.5)  # let the slow call finish so the next one isn't "busy"
        dry = app.prefetch({"query": "where is the garden shed", "dry_run": True, "evidence_budget": 5})
        assert dry["evidence_status"] == "ok" and "late hit" in dry["text"]
        time.sleep(0.1)
        live = app.prefetch({"query": "where is the shed now", "evidence_budget": 5})
        assert live["evidence_status"] == "slow"  # only dry runs may extend the budget
    finally:
        app.close()


def test_auto_recall_only_in_owners_own_chats(served, monkeypatch, tmp_path):
    app, server = served
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    _call_plugin = plugin.QuothMemoryProvider
    with app.lock:
        core.seed(app.conn, [{"text": "Alex lives in Quendorf."}])
    seen = []
    real = app.prefetch
    monkeypatch.setattr(app, "prefetch", lambda body: seen.append(body) or real(body))
    for platform, context, expected in [("telegram", "primary", 1), ("cron", "cron", 0),
                                        ("subagent", "subagent", 0), ("kanban", "primary", 0),
                                        ("cli", "primary", 0)]:
        seen.clear()
        p = _call_plugin(socket_path=str(server.socket_path))
        p.initialize("s1", hermes_home=str(tmp_path), platform=platform, agent_context=context)
        p.prefetch("where does Alex live these days?", session_id="s1")
        assert len(seen) == expected, (platform, context)
        # Tools stay available everywhere: memory on request, never pushed.
        assert "evidence_bundle" in [s["name"] for s in p.get_tool_schemas()]
    (tmp_path / "quoth.json").write_text('{"auto_recall_platforms": ["telegram", "cli"]}')
    seen.clear()
    p = _call_plugin(socket_path=str(server.socket_path))
    p.initialize("s1", hermes_home=str(tmp_path), platform="cli", agent_context="primary")
    p.prefetch("where does Alex live these days?", session_id="s1")
    assert len(seen) == 1


# ------------------------------------------------------------------ HTTP surface

def _raw(sock_path, request: bytes) -> tuple[int, dict, dict]:
    """Send raw bytes to the sidecar socket; (status, headers, JSON body or {})."""
    import socket as _s
    with _s.socket(_s.AF_UNIX, _s.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(sock_path))
        conn.sendall(request)
        raw = b""
        while chunk := conn.recv(65536):
            raw += chunk
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
    return int(lines[0].split()[1]), headers, json.loads(body) if body else {}


def _req(method: str, path: str, body: bytes = b"", headers: dict | None = None) -> bytes:
    lines = [f"{method} {path} HTTP/1.0", "Host: quoth"]
    lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def test_http_content_length_is_validated_inside_error_handling(served):
    _, server = served
    for bad in ("abc", "-5", "1.5"):
        status, _, body = _raw(server.socket_path, _req("POST", "/v1/view", b"{}", {"Content-Length": bad}))
        assert (status, body) == (400, {"ok": False, "error": "invalid_length"}), bad
    status, _, body = _raw(server.socket_path, _req(
        "POST", "/v1/view", b"", {"Content-Length": str(sidecar.MAX_BODY + 1)}))
    assert (status, body["error"]) == (413, "body_too_large")
    # The server keeps answering afterwards.
    status, _, body = _raw(server.socket_path, _req("GET", "/v1/core"))
    assert status == 200 and body["ok"]


def test_http_unknown_method_on_known_path_is_405_json_with_allow(served):
    _, server = served
    for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "BREW"):
        status, headers, body = _raw(server.socket_path, _req(method, "/v1/review", b"{}",
                                                              {"Content-Length": "2"}))
        assert status == 405, method
        assert headers["allow"] == "POST" and headers["content-type"].startswith("application/json")
        assert body == {"ok": False, "error": "method_not_allowed"}
    status, headers, _ = _raw(server.socket_path, _req("POST", "/v1/health", b"{}", {"Content-Length": "2"}))
    assert status == 405 and headers["allow"] == "GET"
    status, headers, body = _raw(server.socket_path, _req("HEAD", "/v1/core"))
    assert status == 405 and headers["allow"] == "GET" and body == {}
    # Unknown paths stay 404, in JSON, whatever the method.
    for method in ("GET", "PUT", "BREW"):
        status, _, body = _raw(server.socket_path, _req(method, "/v1/nope"))
        assert (status, body) == (404, {"ok": False, "error": "not_found"}), method


def test_http_query_string_does_not_change_routing(served):
    _, server = served
    status, _, body = _raw(server.socket_path, _req("GET", "/v1/core?x=1&y=2"))
    assert status == 200 and body["ok"]
    status, _, body = _raw(server.socket_path, _req("POST", "/v1/view?args=core", b"{}", {"Content-Length": "2"}))
    assert status == 200 and "/quoth" in body["text"]  # the help view: the query string is not input


def test_http_wrong_types_are_400_with_field_and_bugs_are_500_internal(served, monkeypatch):
    app, server = served

    def post(route, payload):
        data = json.dumps(payload).encode()
        return _raw(server.socket_path, _req("POST", route, data, {"Content-Length": str(len(data))}))

    assert post("/v1/review", {"action": "queue", "context": "primary", "limit": "many"})[2] == {
        "ok": False, "error": "invalid_limit"}
    assert post("/v1/review", {"action": "queue", "context": "primary", "limit": True})[2]["error"] == "invalid_limit"
    assert post("/v1/propose", {"text": ["x"], "kind": "taste"})[2]["error"] == "invalid_text"
    assert post("/v1/propose", {"text": "x", "kind": "taste", "confidence": "high"})[2]["error"] == \
        "invalid_confidence"
    assert post("/v1/prefetch", {"query": "q", "k_evidence": {}})[2]["error"] == "invalid_k_evidence"
    assert post("/v1/evidence", {"query": "q", "k": "ten"})[2]["error"] == "invalid_k"
    assert post("/v1/episodes", {"query": 3})[0] in (400, 503)
    assert post("/v1/review", {"action": "suggest", "context": "primary", "id": "x"})[2]["error"] == "invalid_id"
    assert post("/v1/review", {"action": "accept", "context": "primary", "ids": "1,2"})[2]["error"] == "invalid_ids"

    def broken(body):
        raise TypeError("a bug, not a bad request")
    monkeypatch.setattr(app, "core", broken)
    status, _, body = _raw(server.socket_path, _req("GET", "/v1/core"))
    assert (status, body) == (500, {"ok": False, "error": "internal"})


def test_http_limits_are_clamped(served):
    app, _ = served
    for i in range(3):
        app.propose({"text": f"Alex fact number {i}.", "kind": "taste", "reason": "r"})
    assert len(app.review({"action": "queue", "context": "primary", "limit": 0})["claims"]) == 1
    assert len(app.review({"action": "queue", "context": "primary", "limit": -7})["claims"]) == 1
    assert len(app.review({"action": "queue", "context": "primary", "limit": 10_000})["claims"]) == 3
    assert len(app.review({"action": "queue", "context": "primary", "offset": -3})["claims"]) == 3
    digest = app.review({"action": "digest", "context": "primary", "limit": 10_000})
    assert digest["pending"] == 3


def test_review_requires_an_explicit_context(served):
    app, _ = served
    for action in ("queue", "digest", "accept"):
        with pytest.raises(sidecar.SidecarError) as err:
            app.review({"action": action, "ids": [1], "approval_quote": "ok"})
        assert err.value.code == "context_required", action
    with pytest.raises(sidecar.SidecarError) as err:
        app.review({"action": "accept", "context": "cron", "ids": [1], "approval_quote": "ok"})
    assert err.value.code == "review_requires_primary_session"


def test_health_is_503_only_when_evidence_is_unavailable(served):
    app, server = served
    status, _, body = _raw(server.socket_path, _req("GET", "/v1/health"))
    assert status == 200 and body["schema"] == "quoth-sidecar/v1" and body["status"] == "green"
    assert set(body) >= {"episodes", "owner_episodes", "ledger", "evidence"}

    class Gone:
        def health(self):
            raise OSError("snapshot gone")
    app.evidence.snapshot, real = Gone(), app.evidence.snapshot
    try:
        status, _, body = _raw(server.socket_path, _req("GET", "/v1/health"))
    finally:
        app.evidence.snapshot = real
    assert status == 503 and body["ok"] is False and body["error"] == "unhealthy"
    assert body["status"] == "red" and body["evidence"] == {"status": "unavailable"}


def test_module_docstring_states_the_trust_boundary():
    doc = sidecar.__doc__
    assert "Trust boundary" in doc and "permissions" in doc and "socket" in doc



# ------------------------------------------------------------------ plugin resilience

class _FakeClient:
    """A sidecar client stand-in: /v1/core answers or raises, /v1/prefetch returns `reply`."""

    socket_path = "fake.sock"

    def __init__(self, unavailable, core="", reply=None):
        self.unavailable, self.core, self.reply = unavailable, core, reply or {}
        self.down = True
        self.gets = 0

    def get(self, path, timeout=None):
        assert path == "/v1/core"
        self.gets += 1
        if self.down:
            raise self.unavailable("down")
        return {"ok": True, "text": self.core}

    def post(self, path, body, timeout=None):
        return {"ok": True, **self.reply}


def _plugin_provider(monkeypatch, tmp_path):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    p = plugin.QuothMemoryProvider(socket_path=str(tmp_path / "absent.sock"))
    p.initialize("s1", hermes_home=str(tmp_path), platform="telegram", agent_context="primary")
    return plugin, p


def _refreshes(monkeypatch, plugin, status=0):
    """Hermes's prompt refresh, stubbed: the requests made, each answered with exit `status`; threads run inline."""
    calls = []

    def request(home, chat=None):
        calls.append(chat or home)
        return status

    monkeypatch.setattr(plugin, "_request_prompt_refresh", request)
    monkeypatch.setattr(plugin, "spawn_context_thread",
                        lambda target, *, name: types.SimpleNamespace(start=target))
    return calls


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _asked(home):
    return json.loads((home / "quoth-core.json").read_text())


class _Hermes:
    """Hermes's side of a refresh, in memory. A chat replays its stored prompt every turn until a request newer
    than that prompt; an agent is built per turn, and on an ordinary turn it calls system_prompt_block too and
    drops the result (reconstruct_static_prefix, seen in hermes-agent b17a4b08bf)."""

    def __init__(self, monkeypatch, home):
        self.monkeypatch, self.home, self.now = monkeypatch, home, 1_000_000.0
        self.status, self.during = 0, None  # a request's exit status; what happens while the next one runs
        self.asked, self.wanted, self.chats = [], {}, {}
        self.sidecar = _FakeClient(None, core="v1")
        self.sidecar.down = False

    def gateway(self):
        """The plugin as one more copy: a gateway restart, a second load, another Hermes process."""
        plugin = _load_plugin(self.monkeypatch, REPO / "hermes_plugin" / "quoth")
        self.sidecar.unavailable = plugin.SidecarUnavailable
        plugin._request_prompt_refresh = self._request
        plugin.spawn_context_thread = lambda target, *, name: types.SimpleNamespace(start=target)
        plugin.time = types.SimpleNamespace(time=lambda: self.now)
        return plugin

    def _request(self, home, chat=None):
        assert home == str(self.home)
        self.asked.append(chat)
        during, self.during = self.during, None
        if during:
            during()
        if self.status == 0:
            self.wanted[chat] = len(self.asked)
        return self.status

    def look(self, *plugins):
        for plugin in plugins:
            plugin.check_core(self.sidecar, str(self.home))

    def turn(self, plugin, chat):
        """One turn of `chat`: the core its prompt holds, "" for none."""
        p = plugin.QuothMemoryProvider()
        p.initialize(chat, hermes_home=str(self.home), platform="telegram", agent_context="primary")
        p._client = self.sidecar
        wanted = max(self.wanted.get(None, 0), self.wanted.get(chat, 0))
        built = p.system_prompt_block()
        if chat not in self.chats or self.chats[chat][1] < wanted:
            self.chats[chat] = (built[:-len(plugin.GUIDE)].strip(), wanted)
        return self.chats[chat][0]


def test_plugin_fetches_the_core_at_each_prompt_build(monkeypatch, tmp_path):
    plugin, p = _plugin_provider(monkeypatch, tmp_path)
    fake = p._client = _FakeClient(plugin.SidecarUnavailable, core="Alex lives in Quendorf.")
    assert p.system_prompt_block() == plugin.GUIDE  # sidecar down: no core in this build
    fake.down = False
    assert p.system_prompt_block().startswith("Alex lives in Quendorf.\n\n## Quoth memory")
    fake.core = "Alex lives in Berlin."
    assert p.system_prompt_block().startswith("Alex lives in Berlin.")  # no cached copy
    assert fake.gets == 3


def test_a_tool_reply_that_changed_the_core_asks_hermes_to_refresh_once(monkeypatch, tmp_path):
    plugin, p = _plugin_provider(monkeypatch, tmp_path)
    calls = _refreshes(monkeypatch, plugin)
    replies = [{"ok": True, "core": {"published": _digest("v1"), "claims": 1}},
               {"ok": True, "core": {"published": _digest("v1"), "claims": 1}},  # republished, same core
               {"ok": True},  # no core change
               {"ok": True, "core": {"error": "publish_failed"}},  # nothing published
               {"ok": True, "core": {"published": _digest("v2"), "claims": 0}}]
    p._client = types.SimpleNamespace(post=lambda path, body, timeout=None:
                                      replies.pop(0) if path != "/v1/evidence" else {"ok": True})
    for _ in range(5):
        p.handle_tool_call("review_claims", {"action": "forget", "id": 3})
    assert calls == [str(tmp_path)] * 2  # v1 once, then v2
    assert _asked(tmp_path) == {"core": _digest("v2"), "done": True, "chats": {}, "asked": [], "asking": 0}
    p.handle_tool_call("evidence_bundle", {"query": "Alex"})  # searches never change the core
    assert len(calls) == 2


def test_an_outside_core_change_is_noticed_by_the_background_check_without_a_turn(monkeypatch, tmp_path):
    plugin, _ = _plugin_provider(monkeypatch, tmp_path)
    calls = _refreshes(monkeypatch, plugin)
    fake = _FakeClient(plugin.SidecarUnavailable, core="Alex lives in Quendorf.")
    plugin.check_core(fake, str(tmp_path))
    assert calls == []  # sidecar down: nothing known about the core
    fake.down = False
    plugin.check_core(fake, str(tmp_path))
    assert len(calls) == 1  # never requested: prompts may hold an older core
    plugin.check_core(fake, str(tmp_path))
    assert len(calls) == 1  # unchanged: the prompt cache stays warm
    fake.core = "Alex lives in Berlin."  # compile-core on the CLI, the nightly pick, a sidecar restart
    plugin.check_core(fake, str(tmp_path))
    assert len(calls) == 2
    looks = []
    monkeypatch.setenv("QUOTH_SOCKET", "s.sock")
    plugin.check_core = lambda client, home: looks.append((client.socket_path, home))

    def wait(seconds):  # the loop looks, waits a minute, looks again
        looks.append(seconds)
        if len(looks) > 3:
            raise KeyboardInterrupt  # ends the loop, which has no other end

    with pytest.raises(KeyboardInterrupt):
        plugin.watch_core_loop("home", wait)
    assert looks == [("s.sock", "home"), plugin.CORE_CHECK_SECONDS] * 2


def test_the_background_check_starts_with_a_chat_once_per_hermes_home(monkeypatch, tmp_path):
    """Not at load: `hermes doctor` loads the plugin too, and would take a refresh and exit before it was made."""
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    started = queue.Queue()
    monkeypatch.setattr(plugin, "_watch_core", started.put)
    ctx = types.SimpleNamespace(register_memory_provider=lambda provider: None)
    plugin.register(ctx)
    assert started.empty() and not plugin._watched
    for home in ("a", "a", "b"):  # Hermes builds a provider for every agent
        plugin.QuothMemoryProvider().initialize("s1", hermes_home=home, platform="telegram")
    assert sorted([started.get(timeout=5), started.get(timeout=5)]) == ["a", "b"] and started.empty()


def test_a_hermes_without_the_refresh_command_is_asked_once_and_reported(monkeypatch, tmp_path, caplog):
    plugin, p = _plugin_provider(monkeypatch, tmp_path)
    calls = _refreshes(monkeypatch, plugin, status=plugin.EXIT_NO_COMMAND)
    fake = _FakeClient(plugin.SidecarUnavailable, core="Alex lives in Quendorf.")
    fake.down = False
    p._client = fake
    for _ in range(5):  # five turns' worth of checks
        plugin.check_core(fake, str(tmp_path))
    p._client.post = lambda path, body, timeout=None: {"ok": True, "core": {"published": _digest("v2")}}
    p.handle_tool_call("review_claims", {"action": "forget", "id": 3})
    assert len(calls) == 1
    assert plugin._client.NOTES == [plugin.UNSUPPORTED]
    assert [r.getMessage() for r in caplog.records if "refresh-prompts" in r.getMessage()] != []
    assert len([r for r in caplog.records if "refresh-prompts" in r.getMessage()]) == 1


def test_a_change_during_a_running_refresh_gets_one_follow_up_at_once(monkeypatch, tmp_path):
    plugin, _ = _plugin_provider(monkeypatch, tmp_path)
    calls = _refreshes(monkeypatch, plugin)
    inner = plugin._request_prompt_refresh
    running = []

    def request(home, chat):
        running.append(1)
        if len(running) == 1:
            plugin.note_core(home, _digest("v2"))  # a second change while the first request runs
            plugin.note_core(home, _digest("v2"))  # noted again: still one follow-up
        return inner(home)

    monkeypatch.setattr(plugin, "_request_prompt_refresh", request)
    plugin.note_core(str(tmp_path), _digest("v1"))  # no background check runs here
    assert len(calls) == 2  # v1, then v2 straight after it: one subprocess at a time
    plugin.note_core(str(tmp_path), _digest("v2"))
    assert len(calls) == 2  # recorded: nothing more to ask


def test_a_failed_refresh_then_an_undo_leaves_no_chat_on_the_undone_core(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    assert hermes.turn(gateway, "a") == "v1"
    hermes.sidecar.core, hermes.status = "v2", 1
    hermes.look(gateway)  # Hermes fails
    assert hermes.turn(gateway, "b") == "v2"  # a new chat
    hermes.sidecar.core, hermes.status = "v1", 0  # undone
    hermes.look(gateway)
    assert [hermes.turn(gateway, c) for c in "ab"] == ["v1", "v1"]


def test_a_chat_built_on_a_core_no_check_saw_gets_the_current_one(monkeypatch, tmp_path):
    """A change and its undo on the CLI, both between two checks, with a chat built in the middle."""
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    hermes.sidecar.core = "v2"
    assert hermes.turn(gateway, "a") == "v2"
    hermes.sidecar.core = "v1"
    hermes.look(gateway)
    assert hermes.turn(gateway, "a") == "v1"


def test_a_change_and_its_undo_during_a_refresh_end_on_the_current_core(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)

    def undone_and_back():
        hermes.sidecar.core = "v1"
        assert hermes.turn(gateway, "a") == "v1"
        hermes.sidecar.core = "v2"
        hermes.look(gateway)

    hermes.sidecar.core, hermes.during = "v2", undone_and_back
    hermes.look(gateway)
    assert hermes.asked == [None] * 3 and hermes.turn(gateway, "a") == "v2"


def test_ordinary_turns_during_an_outage_refresh_no_chat(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    assert [hermes.turn(gateway, c) for c in "ab"] == ["v1", "v1"]
    hermes.sidecar.down = True
    hermes.turn(gateway, "a")
    hermes.look(gateway)
    hermes.sidecar.down = False
    hermes.look(gateway)
    hermes.turn(gateway, "a")
    assert hermes.asked == [None]  # the first look's, before the outage


def test_only_the_chats_built_without_a_core_get_it_once_when_the_sidecar_is_back(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    assert hermes.turn(gateway, "a") == "v1"
    hermes.sidecar.down = True
    gateway = hermes.gateway()  # restarted: no core to fall back on
    assert [hermes.turn(gateway, c) for c in "bc"] == ["", ""]
    gateway = hermes.gateway()  # and again: the record is not in memory only
    hermes.look(gateway)
    assert hermes.asked == [None]
    hermes.sidecar.down = False
    for _ in range(2):
        hermes.look(gateway)
        assert [hermes.turn(gateway, c) for c in "abc"] == ["v1", "v1", "v1"]
    assert hermes.asked == [None, "b", "c"]


def test_a_chat_built_without_a_core_while_a_refresh_runs_gets_it_too(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway, restarted = hermes.gateway(), hermes.gateway()

    def outage():  # the second process has no core to fall back on
        hermes.sidecar.down = True
        hermes.chats["a"] = (hermes.turn(restarted, "a"), 1)  # built after Hermes took the request
        hermes.sidecar.down = False

    hermes.during = outage
    hermes.look(gateway)
    assert hermes.turn(gateway, "a") == ""
    hermes.look(gateway)
    assert hermes.turn(gateway, "a") == "v1" and hermes.asked == [None, "a"]


def test_a_chat_built_without_a_core_is_not_taken_for_current_after_a_later_outage_turn(monkeypatch, tmp_path):
    """Its second turn runs in a process that knows the last core, which its stored prompt does not hold."""
    hermes = _Hermes(monkeypatch, tmp_path)
    old, new = hermes.gateway(), hermes.gateway()
    hermes.look(old)
    hermes.sidecar.down = True
    assert [hermes.turn(new, "a"), hermes.turn(old, "a")] == ["", ""]
    hermes.sidecar.down = False
    hermes.look(old)
    assert hermes.turn(old, "a") == "v1"


def test_a_failed_refresh_of_one_chat_is_retried_and_a_deleted_chat_is_not(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    gateway._last_core.clear()
    hermes.sidecar.down = True
    hermes.turn(gateway, "a")
    hermes.sidecar.down, hermes.status = False, 1
    hermes.look(gateway)
    hermes.status = 0
    hermes.look(gateway)
    hermes.look(gateway)
    assert hermes.asked == [None, "a", "a"] and hermes.turn(gateway, "a") == "v1"
    for out, status in ((b"No session matches 'a'.\n", 0), (b"Could not open your session history database.", 1)):
        monkeypatch.setattr(gateway, "subprocess", types.SimpleNamespace(
            SubprocessError=OSError, run=lambda *a, out=out, **kw: types.SimpleNamespace(returncode=1, stdout=out)))
        assert gateway.run_hermes_refresh(str(tmp_path), "a") == status


def test_one_core_change_is_one_refresh_when_hermes_loads_the_plugin_twice(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    copies = hermes.gateway(), hermes.gateway()
    hermes.look(*copies)
    assert hermes.asked == [None]
    hermes.sidecar.core = "v2"
    hermes.during = lambda: hermes.look(*copies)  # both look again while the request runs
    hermes.look(*copies)
    assert hermes.asked == [None, None]
    hermes.sidecar.core, hermes.status = "v3", 1  # a failure is not taken for the other copy's success
    hermes.look(copies[0])
    hermes.status = 0
    hermes.look(*copies)
    assert hermes.asked == [None] * 4


def test_a_refresh_cut_off_by_a_restart_is_asked_again(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    assert hermes.turn(gateway, "a") == "v1"
    hermes.sidecar.core = "v2"
    monkeypatch.setattr(gateway, "_refresh", lambda home, ask: None)  # the process dies before it asks
    hermes.look(gateway)
    gateway = hermes.gateway()
    hermes.look(gateway)
    assert hermes.asked == [None]  # it may still run: the old gateway's request has a time limit
    hermes.now += gateway.ASK_SECONDS
    hermes.look(gateway)
    assert hermes.asked == [None, None] and hermes.turn(gateway, "a") == "v2"


def test_a_refresh_of_single_chats_cut_off_midway_is_asked_again_for_the_rest_only(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    hermes.sidecar.down = True
    gateway = hermes.gateway()  # restarted: no core to fall back on
    assert [hermes.turn(gateway, c) for c in "abc"] == ["", "", ""]
    hermes.sidecar.down = False

    def killed():
        raise KeyboardInterrupt

    hermes.during = lambda: setattr(hermes, "during", killed)  # "a" is asked; the process dies while it asks "b"
    with pytest.raises(KeyboardInterrupt):
        hermes.look(gateway)
    gateway = hermes.gateway()
    hermes.look(gateway)
    assert hermes.asked == [None, "a", "b"]  # it may still run
    hermes.now += gateway.ASK_SECONDS
    hermes.look(gateway)
    assert hermes.asked == [None, "a", "b", "b", "c"]
    assert [hermes.turn(gateway, c) for c in "abc"] == ["v1"] * 3


def test_a_slow_refresh_of_several_chats_is_not_taken_for_dead(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway, other = hermes.gateway(), hermes.gateway()
    hermes.look(gateway)
    hermes.sidecar.down = True
    assert [hermes.turn(other, c) for c in "abc"] == ["", "", ""]
    hermes.sidecar.down = False

    def slow():  # each request takes most of its time limit, and another process looks meanwhile
        hermes.now += gateway.REFRESH_TIMEOUT - 1
        hermes.look(other)
        hermes.during = slow

    hermes.during = slow
    hermes.look(gateway)
    assert hermes.asked == [None, "a", "b", "c"]


def test_the_refresh_record_is_locked_while_it_changes_and_free_while_hermes_runs(monkeypatch, tmp_path):
    """Two threads or processes cannot both read, then both write: the second would undo the first."""
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()

    def lock():
        with open(tmp_path / gateway.CORE_SEEN_FILE) as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    hermes.during = lock
    hermes.look(gateway)
    assert hermes.asked == [None]
    with gateway._asked(str(tmp_path)), pytest.raises(BlockingIOError):
        lock()


def test_a_hermes_that_loses_the_refresh_command_is_asked_once_and_no_waiting_chat_is_forgotten(monkeypatch, tmp_path):
    hermes = _Hermes(monkeypatch, tmp_path)
    hermes.look(hermes.gateway())
    hermes.sidecar.down = True
    gateway = hermes.gateway()  # restarted: no core to fall back on
    assert [hermes.turn(gateway, c) for c in "abc"] == ["", "", ""]
    hermes.sidecar.down, hermes.status = False, gateway.EXIT_NO_COMMAND
    hermes.look(gateway, gateway)
    assert hermes.asked == [None, "a"] and list(_asked(tmp_path)["chats"]) == ["a", "b", "c"]
    hermes.status = 0
    hermes.look(hermes.gateway())  # an upgraded Hermes
    assert hermes.asked == [None, "a", "a", "b", "c"]


@pytest.mark.parametrize("record", [b"", b"{", b"12", b"\xff\xfe{}"], ids=["new", "cut off", "no record", "not utf-8"])
def test_an_unreadable_refresh_record_asks_once_more(monkeypatch, tmp_path, record):
    hermes = _Hermes(monkeypatch, tmp_path)
    (tmp_path / "quoth-core.json").write_bytes(record)
    gateway = hermes.gateway()
    hermes.look(gateway, gateway)
    assert hermes.asked == [None]


def test_a_hermes_home_that_cannot_be_written_asks_nothing(monkeypatch, tmp_path, caplog):
    """Without a record every look would ask again, and each request costs every chat its prompt cache."""
    hermes = _Hermes(monkeypatch, tmp_path / "gone")
    gateway = hermes.gateway()
    hermes.look(gateway)
    hermes.sidecar.down = True
    assert hermes.turn(gateway, "a") == "v1" and hermes.asked == []
    assert "cannot record the core" in caplog.text


def test_the_refresh_names_its_profile(monkeypatch, tmp_path):
    plugin, _ = _plugin_provider(monkeypatch, tmp_path)
    commands = []
    monkeypatch.setattr(plugin.subprocess, "run",
                        lambda command, **kw: commands.append(command) or types.SimpleNamespace(returncode=0, stdout=b"{}"))
    for home in (tmp_path, tmp_path / "profiles" / "coder"):
        plugin.run_hermes_refresh(str(home), None)
    assert [c[c.index("--profile") + 1] for c in commands] == ["default", "coder"]
    assert all(c[-3:] == ["sessions", "refresh-prompts", "--json"] for c in commands)
    plugin.run_hermes_refresh(str(tmp_path), "s1")
    assert commands[-1][-4:] == ["sessions", "refresh-prompts", "--json", "--session=s1"]


def test_a_failed_fetch_keeps_the_last_core_and_an_empty_one_replaces_it(monkeypatch, tmp_path):
    plugin, p = _plugin_provider(monkeypatch, tmp_path)
    fake = p._client = _FakeClient(plugin.SidecarUnavailable, core="Alex says no photos.")
    fake.down = False
    assert p.system_prompt_block().startswith("Alex says no photos.")
    fake.down = True  # a restart, a refused connection, a slow reply
    assert p.system_prompt_block().startswith("Alex says no photos.")
    fake.get = lambda path, timeout=None: {"ok": False, "error": "busy"}
    assert p.system_prompt_block().startswith("Alex says no photos.")
    fake.get = lambda path, timeout=None: {"ok": True, "text": ""}  # a good reply: nothing in the core now
    assert p.system_prompt_block() == plugin.GUIDE
    fake.get = lambda path, timeout=None: (_ for _ in ()).throw(plugin.SidecarUnavailable("down"))
    assert p.system_prompt_block() == plugin.GUIDE


def test_a_rebuild_on_the_last_core_while_the_sidecar_is_down_asks_again_once_it_answers(monkeypatch, tmp_path):
    """A forget published v2 and Hermes took the refresh; the chat rebuilt while the sidecar was down
    and kept v1 (with the forgotten line). The next look with the sidecar back must ask once more."""
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    hermes.look(gateway)
    hermes.turn(gateway, "a")
    gateway.note_core(str(tmp_path), _digest("v2"))  # the forget's reply
    hermes.sidecar.down = True
    assert hermes.turn(gateway, "a") == "v1"  # the last core, kept
    hermes.sidecar.down, hermes.sidecar.core = False, "v2"
    hermes.look(gateway)
    assert hermes.asked == [None, None, "a"] and hermes.turn(gateway, "a") == "v2"


def test_a_failed_refresh_is_retried_by_the_next_look(monkeypatch, tmp_path):
    plugin, _ = _plugin_provider(monkeypatch, tmp_path)
    for status in (1, None):  # Hermes failed; the process did not run
        calls = _refreshes(monkeypatch, plugin, status=status)
        plugin.note_core(str(tmp_path), _digest("v1"))
        assert len(calls) == 1
    calls = _refreshes(monkeypatch, plugin)
    plugin.note_core(str(tmp_path), _digest("v1"))
    plugin.note_core(str(tmp_path), _digest("v1"))
    assert len(calls) == 1
    assert plugin._client.NOTES == []  # a failure is not "unsupported"


def test_only_a_chats_own_core_less_prompt_is_recorded(monkeypatch, tmp_path):
    plugin, p = _plugin_provider(monkeypatch, tmp_path)
    p._client = _FakeClient(plugin.SidecarUnavailable)  # down
    p._context = "cron"
    assert p.system_prompt_block() == plugin.GUIDE and not (tmp_path / plugin.CORE_SEEN_FILE).exists()
    p._context = "primary"
    assert p.system_prompt_block() == plugin.GUIDE and _asked(tmp_path)["chats"] == {"s1": ""}


def test_the_sidecar_reports_the_version_of_the_plugin_that_calls_it(served, provider):
    app, _ = served
    app.plugin_version = None
    provider.system_prompt_block()
    assert app.health()["plugin_version"] == quoth.__version__


def test_a_plugin_that_sends_no_version_is_recorded_as_unknown(served, provider):
    app, _ = served
    app.plugin_version = None
    conn = sys.modules["_quoth_test_plugin"]._client._UnixConnection(provider._client.socket_path, 5)
    conn.request("POST", "/v1/prefetch", body=b'{"query": "tea"}', headers={"Content-Type": "application/json"})
    conn.getresponse().read()
    conn.close()
    assert app.health()["plugin_version"] == "unknown"
    provider.system_prompt_block()  # a current plugin names its version again
    assert app.health()["plugin_version"] == quoth.__version__


def test_a_memory_page_search_leaves_the_plugin_version_alone(served, provider):
    """The page and evals name themselves on every call: an owner's search must not make
    health tell the owner to reinstall the plugin."""
    from quoth.control.memory import MemoryViews

    app, _ = served
    provider.system_prompt_block()
    # The page's one connector, on a route where a nameless caller counts as an old plugin.
    MemoryViews(sidecar_socket=provider._client.socket_path)._sidecar(
        "POST", "/v1/prefetch", {"query": "tea", "dry_run": True})
    assert app.health()["plugin_version"] == quoth.__version__


def _log_lines(log, n):
    """The log's next n lines, and no more, waiting for them."""
    lines = [log.get(timeout=10) for _ in range(n)]
    assert log.empty() and {line["type"] for line in lines} == {"tool"}
    return lines


def test_each_memory_tool_call_writes_one_outcome_line(served, provider):
    app, _ = served
    log = queue.Queue()
    app.prefetch_log = types.SimpleNamespace(write=log.put, close=lambda: None)
    added = _call(provider, "propose_claim", text="Alex likes sorrel soup.", kind="taste", reason="said so")
    lines = _log_lines(log, 1)  # read after each call: two late lines could swap
    _call(provider, "review_claims", action="accept", ids=[added["claim"]["id"]], approval_quote="yes")
    lines += _log_lines(log, 1)
    _call(provider, "review_claims", action="summary")
    lines += _log_lines(log, 1)
    refused = _call(provider, "review_claims", action="reject", ids=[99], approval_quote="ok, drop 2")
    assert refused["errors"] and not refused["results"]  # answered 200, but nothing went through
    lines += _log_lines(log, 1)
    assert [(r["tool"], r["action"], r["outcome"]) for r in lines] == [
        ("propose_claim", None, "add"), ("review_claims", "accept", "approval_quote_not_found"),
        ("review_claims", "summary", "ok"), ("review_claims", "reject", "not_found")]
    assert "sorrel" not in json.dumps(lines) and "tg1" not in json.dumps(lines)


def test_a_search_or_message_listing_that_fails_still_leaves_one_line_saying_how(served, provider):
    app, _ = served
    log = queue.Queue()
    app.prefetch_log = types.SimpleNamespace(write=log.put, close=lambda: None)
    calls = [("evidence_bundle", {"query": "south bed tomatoes"}, "ok"),
             ("evidence_bundle", {"path": "Private sorrel note.md"}, "not_found"),
             ("episode_search", {"query": "sorrel", "who": "sorrel"}, "invalid_episodes_request"),
             ("episode_search", {"query": "sorrel"}, "episodes_unconfigured"),
             ("owner_messages", {"since": "2025-10-09"}, "ok"),
             ("owner_messages", {"locator": "hermes:tg1:999"}, "message_not_found")]
    lines = []
    for tool, args, _ in calls:
        _call(provider, tool, **args)
        lines += _log_lines(log, 1)
    assert [(r["tool"], r["outcome"]) for r in lines] == [(tool, outcome) for tool, _, outcome in calls]
    assert len({r["session"] for r in lines}) == 1 and lines[0]["session"]
    assert lines[2]["who"] is None and "sorrel" not in json.dumps(lines).lower()


def test_review_card_posts_are_not_logged_as_the_assistants_tool_use(served, provider):
    app, _ = served
    log = queue.Queue()
    app.prefetch_log = types.SimpleNamespace(write=log.put, close=lambda: None)
    card = provider._client.post("/v1/review", {"action": "card", "context": "primary"})  # what a card sends
    assert card["ok"]
    _call(provider, "review_claims", action="summary")
    assert [(r["tool"], r["action"]) for r in _log_lines(log, 1)] == [("review_claims", "summary")]


def test_the_sidecar_reports_a_plugin_that_cannot_refresh_prompts(served, provider, monkeypatch):
    app, _ = served
    provider.system_prompt_block()
    assert app.health()["plugin_refresh"] is None
    monkeypatch.setattr(sys.modules["_quoth_test_plugin"]._client, "NOTES", ["refresh-unsupported"])
    provider.system_prompt_block()
    assert app.health()["plugin_refresh"] == "unsupported" and app.health()["plugin_version"] == quoth.__version__


def test_a_chat_started_before_quoth_ever_ran_has_the_tools_and_gets_the_core_later(monkeypatch, tmp_path):
    """Hermes asks is_available once per agent, and keeps the agent for the chat's next turns."""
    monkeypatch.setenv("QUOTH_SOCKET", str(tmp_path / "none" / "quoth.sock"))  # no sidecar, no folder
    hermes = _Hermes(monkeypatch, tmp_path)
    gateway = hermes.gateway()
    p = gateway.QuothMemoryProvider()
    assert p.is_available() and len(p.get_tool_schemas()) == 5
    p.initialize("a", hermes_home=str(tmp_path), platform="telegram", agent_context="primary")
    assert _call(p, "evidence_bundle", query="Alex") == {"ok": False, "error": "sidecar_unavailable"}
    hermes.sidecar.down = True
    assert hermes.turn(gateway, "a") == ""
    hermes.sidecar.down = False
    hermes.look(gateway)
    assert hermes.turn(gateway, "a") == "v1"
    p._client = hermes.sidecar
    assert _call(p, "evidence_bundle", query="Alex")["ok"]


def test_review_claims_offers_only_the_actions_of_its_context(monkeypatch):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")

    def actions(context):
        p = plugin.QuothMemoryProvider("/nonexistent.sock")
        p._context = context
        schema = next(s for s in p.get_tool_schemas() if s["name"] == "review_claims")
        return schema["parameters"]["properties"]["action"]["enum"], schema["description"]

    read = ["queue", "summary", "digest", "assist", "suggest"]
    primary, text = actions("primary")
    assert primary == read + ["apply", "accept", "reject", "edit", "forget", "undo"]
    assert "approval_quote" in text and "core_pick" not in text
    cron, text = actions("cron")
    assert cron == read + ["core_input", "core_pick"] and "approval_quote" not in text
    assert actions("subagent")[0] == read
    assert set(sidecar.REVIEW_ACTIONS) >= set(primary + cron)


def test_plugin_recall_count_includes_the_owner_lane(monkeypatch, tmp_path):
    plugin, p = _plugin_provider(monkeypatch, tmp_path)
    p._client = _FakeClient(plugin.SidecarUnavailable, reply={
        "text": "recall", "claims": 1, "evidence": 2, "episodes": 0, "owner_episodes": 2})
    assert p.prefetch("where does Alex live these days?") == "recall"
    assert p.recall_status().count == 5


def test_sigterm_stops_the_sidecar_cleanly(tmp_path):
    """A container stop sends SIGTERM: the sidecar logs it, closes the prefetch log and exits 0."""
    import signal
    import subprocess
    short = Path(tempfile.mkdtemp(prefix="qs", dir="/tmp"))  # short: an AF_UNIX path has a length limit
    sock, plog = short / "s.sock", tmp_path / "plog"
    proc = subprocess.Popen(
        [sys.executable, "-m", "quoth.sidecar", "--socket", str(sock), "--ledger", str(tmp_path / "l.db"),
         "--state-db", "", "--prefetch-log", str(plog)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": str(REPO / "src")})
    err, listening = [], threading.Event()

    def read_stderr():  # blocks on the pipe: no polling
        for line in proc.stderr:
            err.append(line)
            if "listening" in line:
                listening.set()
        listening.set()  # the child ended without listening: the assert below says so

    reader = threading.Thread(target=read_stderr, daemon=True)
    reader.start()
    try:
        assert listening.wait(60) and proc.poll() is None, "".join(err)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0
        reader.join(10)
        assert not sock.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        shutil.rmtree(short, ignore_errors=True)
    assert "stopping" in "".join(err)
    lines = [json.loads(line) for f in plog.glob("*") for line in f.read_text().splitlines()]
    assert [r["type"] for r in lines] == ["instance"]  # the log opened; no turn, nothing else


def test_guide_asks_for_same_turn_proposals_with_the_owners_words(monkeypatch):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    guide = " ".join(plugin.GUIDE.split())
    assert "call propose_claim in that same turn" in guide
    assert "with their exact words as `quote`" in guide
    assert "that will still matter in some months" in guide and "What is over in days is no memory" in guide
    assert "To remember something durable that you inferred, call propose_claim" in guide


def test_guide_keeps_instructions_out_of_memory(monkeypatch):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    guide = " ".join(plugin.GUIDE.split())
    assert ("An instruction for how you should do your work (add bookings to the calendar, attach "
            "the tickets, reply in a given format) is not a memory claim: record it in your skills, "
            "not with propose_claim.") in guide
    assert ("not with propose_claim. The same goes for what you may or may not do for the owner (a "
            "permission or a boundary).") in guide
    assert "consent claim" not in guide and "permissions and corrections" not in guide
