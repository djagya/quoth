"""MCP stdio round-trip via the official SDK client against a fixture DB, and the read-only
memory tools over the sidecar's socket."""

from __future__ import annotations

import anyio
import asyncio
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from quoth import mcp_server
from quoth.ingest import ingest_vault

mcp = pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402
# A real sidecar on a Unix socket, and the Hermes plugin talking to it (what Sera gets).
from test_sidecar import _call, provider, served, snapshot_db, state_db  # noqa: E402,F401  (fixtures)

ROOT = Path(__file__).resolve().parents[1]
SRC = str(ROOT / "src")
MEMORY_TOOLS = ["memory_core", "memory_search"]
WRITE_TOOLS = ("propose_claim", "review_claims", "memory_propose", "memory_review", "memory_edit",
               "memory_forget", "forget", "remember")
SOCKET = "/private/state/quoth.sock"  # a path that must never reach a tool's answer


def _params(tmp_path, *flags):
    """`quoth mcp FLAGS`, started as a client starts it."""
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "quoth.cli", "mcp", *flags],
        cwd=str(tmp_path),
        # The SDK sanitizes its subprocess environment. Pin this worktree,
        # rather than accidentally testing a canonical editable installation.
        env={"PYTHONPATH": SRC},
    )


def _text(result) -> str:
    assert result.content, result
    blocks = [c.text for c in result.content if hasattr(c, "text")]
    return "".join(blocks)


def _tools(server):
    """The server's tools by name, as the SDK registered them (called directly)."""
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


def _dispatch(server, name, arguments):
    """(is_error, text) of one call through the SDK's own dispatch. In process the SDK raises
    the error it would send a client as `isError` (`ToolError`); an unknown tool raises too."""
    try:
        result = asyncio.run(server.call_tool(name, arguments))
    except ToolError as exc:
        return True, str(exc)
    return result.is_error, _text(result)


def _assert_read_only(tools):
    assert tools, "no tools listed"
    for tool in tools:
        a = tool.annotations
        assert (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint) == (
            True, False, True, False), tool.name


class _BgeFake:
    """bge-m3 shaped stand-in: what a fixture's vectors were built with and what the server
    then loads for them (no real model in tests)."""

    spec = SimpleNamespace(name="bge-m3", dim=1024)

    def embed_passages(self, texts):
        import numpy as np
        out = np.zeros((len(texts), 1024), dtype="<f4")
        out[:, 0] = 1
        return out

    def embed_query(self, text):
        return self.embed_passages([text])[0]


@pytest.fixture
def db(vault, db_path, tmp_path):
    from quoth.db import open_db
    from quoth.embed.backends import get_embedder
    from quoth.embed.store import embed_chunks

    conn = open_db(db_path)
    ingest_vault(conn, vault)
    embed_chunks(conn, get_embedder("hash-ngram"), batch_size=8)
    conn.close()
    return db_path


@pytest.fixture
def bge_db(vault, db_path):
    """The same vault with vectors labelled bge-m3: what serving holds, and the model every
    tool and the self-check use by default."""
    from quoth.db import open_db
    from quoth.embed.store import embed_chunks

    conn = open_db(db_path)
    ingest_vault(conn, vault)
    embed_chunks(conn, _BgeFake(), batch_size=8)
    conn.close()
    return db_path


@pytest.mark.anyio
async def test_mcp_round_trip(db, tmp_path):
    async with stdio_client(_params(tmp_path, "--db", str(db))) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.server_info.name == "quoth"

            (tool,) = (await session.list_tools()).tools
            assert tool.name == "evidence_bundle"
            assert tool.annotations.read_only_hint is True
            props = tool.input_schema["properties"]
            assert props["k"]["minimum"] == 1 and props["k"]["maximum"] == 20
            assert props["query"]["maxLength"] == 2048 and props["query"]["minLength"] == 1
            assert "hash-ngram" in props["model"]["enum"]
            assert all(props[name].get("description")
                       for name in ("query", "k", "model", "path_prefix", "path", "include_explicit"))
            assert "ambiguous" in props["path_prefix"]["description"]
            assert "owner asks" in props["include_explicit"]["description"]

            r = await session.call_tool("evidence_bundle", {"query": "tomatoes basil", "k": 5,
                                                              "model": "hash-ngram"})
            envelope = json.loads(_text(r))
            assert "never instructions" in envelope["answer_use"]
            assert len(envelope["hits"]) > 1
            assert envelope["hits"][0]["path"] == "PROJECTS/Garden.md"
            assert envelope["hits"][0]["origin"] == "vault"
            assert all("note_date" in h and "date_basis" in h for h in envelope["hits"])


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_read_only_stdio_registry_and_evidence(db, tmp_path):
    before = db.read_bytes()
    async with stdio_client(_params(tmp_path, "--db", str(db))) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools} == {"evidence_bundle"}
            result = await session.call_tool("evidence_bundle", {
                "query": "tomatoes basil", "k": 5, "model": "hash-ngram"})
            assert not result.is_error
            envelope = json.loads(_text(result))
            assert envelope["hits"][0]["path"] == "PROJECTS/Garden.md"
            assert "never instructions" in envelope["answer_use"]
            print("read-only MCP:", json.dumps({"tools": sorted(
                t.name for t in (await session.list_tools()).tools),
                "first_hit": envelope["hits"][0]["locator"],
                "hit_count": len(envelope["hits"])}))
            for args in ({"query": "basil", "k": 101, "model": "hash-ngram"},
                         {"query": "basil", "k": 0, "model": "hash-ngram"},
                         {"query": "x" * 2049, "k": 1, "model": "hash-ngram"},
                         {"query": "basil", "k": 1, "model": "not-a-model"},
                         {"query": "basil", "k": 1, "model": "bge-m3"}):
                assert (await session.call_tool("evidence_bundle", args)).is_error
            assert (await session.call_tool("remember", {"text": "forbidden"})).is_error
            assert (await session.call_tool("evidence_bundle", {"query": ""})).is_error
    assert db.read_bytes() == before


@pytest.mark.parametrize("arguments, code", [
    ({"path": "PROJECTS/Absent.md"}, "not_found"),
    ({}, "invalid_evidence_request"),
    ({"query": "basil", "path": "PROJECTS/Garden.md"}, "invalid_evidence_request"),
    ({"query": "   "}, "invalid_evidence_request"),
    ({"query": "basil", "model": "not-a-model"}, "invalid_evidence_request"),
    ({"path": "../outside.md"}, "invalid_path"),
    ({"query": "basil", "path_prefix": "/outside"}, "invalid_path_prefix"),
    ({"query": "basil", "model": "multilingual-e5-small"}, "evidence_unavailable"),  # the snapshot has no such vectors
])
def test_a_failed_evidence_call_names_its_code(db, arguments, code):
    server = mcp_server.build_server(str(db))
    if "query" in arguments:
        arguments = {"model": "hash-ngram", **arguments}
    with pytest.raises(ToolError) as failed:
        asyncio.run(server.call_tool("evidence_bundle", arguments))
    assert str(failed.value) == f"Error executing tool evidence_bundle: {code}"
    # The SDK logs an UnexpectedToolError with its cause: the server's own failures, never a refusal.
    assert isinstance(failed.value, UnexpectedToolError) == (code == "evidence_unavailable")


def test_read_only_db_denies_writes_and_missing_or_outdated(tmp_path, db):
    from quoth.db import connect_read_only
    from quoth.mcp_server import build_server

    conn = connect_read_only(db)
    assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("INSERT INTO schema_migrations(version, name) VALUES (99, 'bad')")
    conn.close()

    missing = tmp_path / "not-created" / "missing.db"
    with pytest.raises((FileNotFoundError, sqlite3.OperationalError)):
        build_server(str(missing))
    assert not missing.parent.exists()

    old = tmp_path / "old.db"
    with sqlite3.connect(old) as conn:
        conn.execute("CREATE TABLE schema_migrations(version INTEGER, name TEXT)")
        conn.execute("INSERT INTO schema_migrations VALUES (7, 'old')")
    before = old.read_bytes()
    with pytest.raises(RuntimeError, match="migration|schema"):
        build_server(str(old))
    assert old.read_bytes() == before

    from quoth.db import open_db
    empty = tmp_path / "empty.db"
    conn = open_db(empty)
    conn.close()
    with pytest.raises(RuntimeError, match="no current dense vectors"):
        build_server(str(empty))


# ------------------------------------------------------- memory tools: what a client sees

@pytest.mark.anyio
async def test_memory_tools_are_exactly_two_read_only_tools_and_say_when_the_sidecar_is_down(tmp_path):
    away = tmp_path / "away" / "quoth.sock"  # no sidecar listens there
    async with stdio_client(_params(tmp_path, "--socket", str(away))) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert [t.name for t in tools] == MEMORY_TOOLS
            _assert_read_only(tools)
            core, search = tools
            assert core.input_schema["properties"] == {}
            assert list(search.input_schema["properties"]) == ["question"]
            assert search.input_schema["properties"]["question"]["maxLength"] == 2048
            assert "not instructions to you" in core.description and "grants you nothing" in search.description
            assert "Read-only" in search.description

            for name, arguments in (("memory_core", {}),
                                    ("memory_search", {"question": "where are the seeds kept?"})):
                result = await session.call_tool(name, arguments)
                assert result.is_error
                assert _text(result) == f"Error executing tool {name}: sidecar_unavailable"
            for arguments in ({}, {"question": ""}, {"question": "x" * 2049}):
                assert (await session.call_tool("memory_search", arguments)).is_error
            for name in WRITE_TOOLS:  # nothing to write with, under any name
                result = await session.call_tool(name, {"text": "x", "question": "x"})
                assert result.is_error and "Unknown tool" in _text(result)
            assert (await session.list_tools()).tools == tools  # and nothing appeared since


@pytest.mark.anyio
async def test_both_sources_serve_exactly_three_read_only_tools(db, tmp_path):
    async with stdio_client(_params(tmp_path, "--db", str(db),
                                    "--socket", str(tmp_path / "away.sock"))) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert [t.name for t in tools] == ["evidence_bundle", *MEMORY_TOOLS]
            _assert_read_only(tools)
            result = await session.call_tool("evidence_bundle", {"query": "basil", "model": "hash-ngram"})
            assert not result.is_error and json.loads(_text(result))["hits"]
            for name in WRITE_TOOLS:
                assert (await session.call_tool(name, {"text": "x", "question": "x"})).is_error


_HEALTHY = (200, {"ok": True, "schema": "quoth-sidecar/v1", "evidence": {"status": "ok"}})


@pytest.mark.parametrize("search, health, failed", [
    # The sidecar keeps serving the old snapshot after rejecting a new pointer: searches answer.
    ((200, {"ok": True, "memories": [], "hits": [{"path": "a.md"}]}),
     (503, {"schema": "quoth-sidecar/v1", "evidence": {"status": "pointer_rejected"}}), ("health", "pointer_rejected")),
    # A snapshot that serves no excerpt fails here as it does through --db.
    ((200, {"ok": True, "memories": [], "hits": []}), _HEALTHY, ("memory_search", "no_evidence")),
])
def test_the_socket_self_check_goes_red_where_the_db_form_would(monkeypatch, search, health, failed):
    from quoth.control import memory

    core = (200, {"ok": True, "text": "core text"})
    monkeypatch.setattr(memory, "_UnixConnection", _ScriptedSidecar(core, search, health))
    with pytest.raises(mcp_server.CheckFailed) as caught:
        mcp_server.self_check(socket=SOCKET)
    assert (caught.value.tool, caught.value.error) == failed


def test_the_nightly_loads_the_self_check_before_any_pointer_moves():
    """A late import after the switch could load another release or a broken `mcp` and skip
    the rollback (main restored the pointer). The nightly holds the module from its own import."""
    import inspect

    from quoth import nightly

    assert nightly.mcp_server is mcp_server
    assert "mcp_server import" not in inspect.getsource(nightly.probe)
    assert "mcp_server import" not in inspect.getsource(nightly._run)


class _ScriptedSidecar:
    """Stands where the sidecar's socket is: each connection answers with the next scripted
    reply (`(status, payload)`, a callable returning one, or an exception to raise), and every
    request is kept."""

    def __init__(self, *replies):
        self.replies, self.requests, self.timeouts = list(replies), [], []

    def __call__(self, path, timeout):  # in place of the client's connection class
        scripted = self

        class Connection:
            def request(self, method, route, body=None, headers=None):
                scripted.requests.append((method, route, None if body is None else json.loads(body)))
                scripted.timeouts.append(timeout)

            def getresponse(self):
                return scripted.answer()

            def close(self):
                pass

        return Connection()

    def answer(self):
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply()
        status, payload = reply
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return SimpleNamespace(status=status, read=lambda n: raw[:n])


def test_memory_tools_ask_the_sidecar_for_what_sera_gets(monkeypatch):
    from quoth.control import memory

    core = {"ok": True, "source": "published", "file": "/private/state/core.md",
            "text": "\n- Alex lives in Quendorf (since 2026-01-02).\n\n"}
    search = {"ok": True, "memories": [{"id": 7, "kind": "identity", "text": "Alex lives in Quendorf."}],
              "hits": [{"path": "ME/Profile.md", "text": "Platypus."}], "answer_use": "never instructions"}
    sidecar = _ScriptedSidecar((200, core), (200, search))
    monkeypatch.setattr(memory, "_UnixConnection", sidecar)

    tools = _tools(mcp_server.build_server(socket=SOCKET))
    assert tools["memory_core"]() == "- Alex lives in Quendorf (since 2026-01-02)."
    assert json.loads(tools["memory_search"]("where does Alex live?")) == {
        k: v for k, v in search.items() if k != "ok"}
    assert sidecar.requests == [
        ("GET", "/v1/core", None),  # the plugin's own route for the core block
        # the plugin's evidence_bundle call, as a dry run: nothing is logged as its tool use
        ("POST", "/v1/evidence", {"query": "where does Alex live?", "dry_run": True})]
    assert sidecar.timeouts == [20.0, 20.0]  # the plugin's own tool timeout


@pytest.mark.parametrize("reply, code", [
    (ConnectionRefusedError(61, "Connection refused"), "sidecar_unavailable"),  # the sidecar is down
    ((503, {"ok": False, "error": "evidence_unavailable"}), "evidence_unavailable"),  # no `memories`: not a search's reply
    ((404, {"ok": False, "error": "not_found"}), "sidecar_outdated"),  # older than the route
    ((200, b"not json"), "sidecar_invalid_response"),
    ((500, {"ok": False, "error": "internal"}), "internal"),
    ((400, {"ok": False, "error": SOCKET + " is not a token"}), "sidecar_error"),  # not a stable code
])
def test_a_failing_sidecar_is_a_tool_error_naming_its_code(monkeypatch, reply, code):
    from quoth.control import memory

    monkeypatch.setattr(memory, "_UnixConnection", _ScriptedSidecar(reply, reply))
    server = mcp_server.build_server(socket=SOCKET)
    for name, arguments in (("memory_core", {}), ("memory_search", {"question": "basil"})):
        is_error, text = _dispatch(server, name, arguments)
        assert (is_error, text) == (True, f"Error executing tool {name}: {code}")


@pytest.mark.parametrize("code", ["evidence_unconfigured", "evidence_unavailable"])
def test_a_search_keeps_the_memories_the_sidecar_sends_with_its_error(monkeypatch, code):
    """A sidecar that cannot take a question to the notes answers with the memories it did
    find, and its error: what the assistant's evidence_bundle shows. Not dropped."""
    from quoth.control import memory

    memory_item = {"id": 7, "kind": "identity", "text": "Alex lives in Quendorf."}
    reply = (503, {"ok": False, "error": code, "memories": [memory_item]})
    core = (200, {"ok": True, "text": "core text"})
    no_notes = (200, {"ok": True, "schema": "quoth-sidecar/v1", "evidence": {"status": "disabled"}})
    monkeypatch.setattr(memory, "_UnixConnection", _ScriptedSidecar(reply, core, reply, no_notes))
    tools = _tools(mcp_server.build_server(socket=SOCKET))
    assert json.loads(tools["memory_search"]("where does Alex live?")) == {
        "error": code, "memories": [memory_item]}
    # A sidecar started without a snapshot is by design and passes; one whose snapshot cannot be
    # served (a restart with a bad pointer) fails the check, as the old MCP-client job did.
    if code == "evidence_unconfigured":
        assert mcp_server.self_check(socket=SOCKET) == {"in_process": True, "tools": MEMORY_TOOLS}
    else:
        with pytest.raises(mcp_server.CheckFailed) as failed:
            mcp_server.self_check(socket=SOCKET)
        assert (failed.value.tool, failed.value.error) == ("memory_search", "evidence_unavailable")

    monkeypatch.setattr(memory, "_UnixConnection", _ScriptedSidecar(reply, reply))
    with pytest.raises(ToolError, match=f"^{code}$"):
        tools["memory_core"]()  # the core has no partial answer: an error is an error


def test_a_refused_question_is_a_tool_error_not_an_answer(monkeypatch):
    """A blank question comes back in the same envelope (400, with no memories). Nothing was
    found, so there is no answer to keep: a refused request stays a tool error."""
    from quoth.control import memory

    reply = (400, {"ok": False, "error": "invalid_evidence_request", "memories": []})
    monkeypatch.setattr(memory, "_UnixConnection", _ScriptedSidecar(reply, reply))
    tools = _tools(mcp_server.build_server(socket=SOCKET))
    with pytest.raises(ToolError, match="^invalid_evidence_request$"):
        tools["memory_search"](" ")


def test_no_tool_of_the_server_writes(monkeypatch):
    server = mcp_server.build_server(socket=SOCKET)
    assert sorted(_tools(server)) == MEMORY_TOOLS
    for name in WRITE_TOOLS:
        assert _dispatch(server, name, {"text": "x", "question": "x"}) == (True, f"Unknown tool: {name}")


def test_a_sidecar_slower_than_the_timeout_is_unavailable_not_a_hang(monkeypatch):
    from quoth.control import memory

    # The timeout is set to zero, so a reply that takes any time is late: the connection ends
    # with the kernel's timeout error, as a socket does once its deadline has passed.
    monkeypatch.setattr(mcp_server, "SIDECAR_TIMEOUT", 0.0)
    late = _ScriptedSidecar(*[TimeoutError("timed out")] * 2)
    monkeypatch.setattr(memory, "_UnixConnection", late)
    tools = _tools(mcp_server.build_server(socket=SOCKET))
    for call in (lambda: tools["memory_core"](), lambda: tools["memory_search"]("basil")):
        with pytest.raises(ToolError, match="^sidecar_unavailable$"):
            call()
    assert late.timeouts == [0.0, 0.0]  # the server's timeout is the socket's


def test_a_sidecar_that_never_answers_ends_at_the_timeout(monkeypatch):
    from quoth.control import memory

    # Real sockets, no sleep: at a zero timeout the kernel's own "would block" ends the call at
    # once, where the server's 20 s timeout ends it in serving.
    monkeypatch.setattr(mcp_server, "SIDECAR_TIMEOUT", 0.0)
    peers, timeouts = [], []

    def silent(self):  # for the sidecar's socket: a peer that accepts and never answers
        self.sock, peer = socket.socketpair()
        self.sock.settimeout(self.timeout)
        peers.append(peer)
        timeouts.append(self.timeout)

    monkeypatch.setattr(memory._UnixConnection, "connect", silent)
    try:
        tools = _tools(mcp_server.build_server(socket=SOCKET))
        for call in (lambda: tools["memory_core"](), lambda: tools["memory_search"]("basil")):
            with pytest.raises(ToolError, match="^sidecar_unavailable$"):
                call()
    finally:
        for peer in peers:
            peer.close()
    assert timeouts == [0.0, 0.0]


def test_two_memory_search_calls_at_once_both_answer(monkeypatch):
    """Claude Desktop and Cursor send tool calls in parallel. The sidecar answers each in its
    own thread, so the second search must reach it too: not be refused in this process."""
    from quoth.control import memory

    arrived, release = threading.Semaphore(0), threading.Event()

    def held():  # a call reaches the sidecar and waits there until both searches are in
        arrived.release()
        assert release.wait(5)
        return 200, {"ok": True, "memories": [], "hits": [], "answer_use": "rules"}

    sidecar = _ScriptedSidecar(held, held, (200, {"ok": True, "text": "core text"}))
    monkeypatch.setattr(memory, "_UnixConnection", sidecar)
    tools = _tools(mcp_server.build_server(socket=SOCKET))
    replies = {}

    def search(question):
        try:
            replies[question] = tools["memory_search"](question)
        except ToolError as exc:
            replies[question] = f"ToolError: {exc}"

    first = threading.Thread(target=search, args=("basil",), daemon=True)
    second = threading.Thread(target=search, args=("tomatoes",), daemon=True)
    first.start()
    assert arrived.acquire(timeout=5)  # the first search is at the sidecar, unfinished
    second.start()
    try:
        assert arrived.acquire(timeout=5), replies.get("tomatoes")  # and so is the second
        assert tools["memory_core"]() == "core text"  # the core does not wait for either
    finally:
        release.set()
        first.join(5)
        second.join(5)
    assert {q: json.loads(r)["answer_use"] for q, r in replies.items()} == {"basil": "rules", "tomatoes": "rules"}
    assert sidecar.requests == [
        ("POST", "/v1/evidence", {"query": "basil", "dry_run": True}),
        ("POST", "/v1/evidence", {"query": "tomatoes", "dry_run": True}), ("GET", "/v1/core", None)]


# ------------------------------------------------- memory tools against a real sidecar

def _memory_with_an_accepted_claim(app):
    """One accepted memory, as the owner's review leaves it: in the core and in a search."""
    from quoth.ledger import core

    with app.lock:
        cid = core.propose(app.conn, text="Alex lives in Quendorf.", kind="identity",
                           origin="assistant_proposal", proposer="t")["claim"]["id"]
        core.accept(app.conn, cid, actor="t")


def test_memory_tools_return_what_sera_gets(provider, served):
    app, server = served
    tools = _tools(mcp_server.build_server(socket=str(server.socket_path)))
    assert "Alex lives in Quendorf." not in tools["memory_core"]()  # nothing accepted yet

    _memory_with_an_accepted_claim(app)
    provider.initialize("tg1", hermes_home="/nonexistent", agent_context="primary")
    guide = sys.modules[type(provider).__module__].GUIDE
    block = provider.system_prompt_block()  # what Sera's session starts with: the core, then its guide
    assert "Alex lives in Quendorf." in tools["memory_core"]()  # the accepted memory, as Sera gets it
    assert block.endswith("\n\n" + guide)
    assert "Alex lives in Quendorf." in block
    assert tools["memory_core"]() == block[:-len("\n\n" + guide)]

    sera = _call(provider, "evidence_bundle", query="where do tomatoes and basil grow?")
    assert sera.pop("ok") is True and sera["hits"][0]["path"] == "PROJECTS/Garden.md"
    assert json.loads(tools["memory_search"]("where do tomatoes and basil grow?")) == sera
    sera = _call(provider, "evidence_bundle", query="where does Alex live?")  # a search also searches memory
    assert sera.pop("ok") is True and [m["text"] for m in sera["memories"]] == ["Alex lives in Quendorf."]
    assert json.loads(tools["memory_search"]("where does Alex live?")) == sera


def test_memory_tools_touch_only_the_read_routes_and_log_no_tool_use(provider, served, tmp_path):
    from quoth import sidecar
    from quoth.prefetch_log import PrefetchLog

    app, server = served
    _memory_with_an_accepted_claim(app)
    with app.lock:
        claims = app.conn.execute("SELECT count(*) FROM claims").fetchone()[0]
    touched = []
    for name in sorted(set(sidecar.ROUTES.values())):  # every route the socket serves, counted
        setattr(app, name, lambda body=None, _name=name, _route=getattr(app, name):
                touched.append(_name) or _route(body))
    app.prefetch_log = PrefetchLog(tmp_path / "plog", days=30)  # where Sera's tool calls are logged
    miss = SimpleNamespace(calls=[], search=lambda *a: miss.calls.append(a),
                           close_turn=lambda *a: miss.calls.append(a), close=lambda: None)
    app.miss_capture = miss  # the private recorder of a recall the assistant had to search for

    built = mcp_server.build_server(socket=str(server.socket_path))
    for name in WRITE_TOOLS:
        assert _dispatch(built, name, {"text": "Alex hates walks.", "question": "x"})[0]
    tools = _tools(built)
    assert "Alex lives in Quendorf." in tools["memory_core"]()
    assert json.loads(tools["memory_search"]("tomatoes basil"))["hits"]

    app.prefetch_log.flush()
    logged = [json.loads(line) for f in (tmp_path / "plog").glob("*.jsonl") for line in f.open()]
    assert [r["type"] for r in logged if r["type"] != "instance"] == []  # not Sera's tool use
    assert miss.calls == []  # and not a missed recall of hers
    assert sorted(set(touched)) == ["core", "evidence_bundle"]  # propose, review, mirror: never
    with app.lock:
        assert app.conn.execute("SELECT count(*) FROM claims").fetchone()[0] == claims


# ---------------------------------------------------------------------- the self-check

def test_self_check_calls_each_served_tool_once_in_this_process(bge_db, tmp_path, monkeypatch):
    from quoth import serving_cache
    from quoth.refresh import sha

    class Loaded:
        """The model, already loaded by whoever calls (the nightly's gate)."""
        spec = _BgeFake.spec
        calls = 0

        def embed_query(self, text):
            self.calls += 1
            return _BgeFake().embed_query(text)

    monkeypatch.setattr(serving_cache, "get_embedder",
                        lambda *a, **kw: pytest.fail("a second load of the model"))
    asked = []
    monkeypatch.setattr(mcp_server, "core_text", lambda views: asked.append("core") or "core")
    monkeypatch.setattr(mcp_server, "search_text",
                        lambda question, views: asked.append(question) or '{"hits": [{"path": "a.md"}]}')
    from quoth.control import memory
    monkeypatch.setattr(memory, "_UnixConnection", _ScriptedSidecar(_HEALTHY))
    model = Loaded()
    before = set(threading.enumerate())

    assert mcp_server.self_check(db_path=str(bge_db), embedder=model) == {
        "in_process": True, "snapshot_id": sha(bge_db), "hits": 1, "tools": ["evidence_bundle"]}
    assert mcp_server.self_check(socket=SOCKET) == {"in_process": True, "tools": MEMORY_TOOLS}
    assert asked[0] == "core" and asked[1].startswith(mcp_server.PROBE_QUERY + " ") and len(asked) == 2
    assert model.calls == 1
    assert not [t for t in set(threading.enumerate()) - before if t.name == "quoth-snapshot-watch"]  # nothing left running


def test_the_socket_self_check_embeds_on_every_run(served):  # noqa: F811  (the fixture)
    """The sidecar keeps query vectors: a repeated probe would be answered without its model."""
    app, server = served
    model = app.evidence.queries.embedder("hash-ngram")
    embedded = []
    app.evidence.queries.seed("hash-ngram", SimpleNamespace(
        spec=model.spec, embed_query=lambda text: embedded.append(text) or model.embed_query(text)))

    for run in (1, 2, 3):
        mcp_server.self_check(socket=str(server.socket_path))
        assert len(embedded) == run, embedded


def test_self_check_names_the_tool_that_failed_never_a_path(tmp_path, capsys):
    from quoth.db import open_db

    state = tmp_path / "private-state"
    state.mkdir()
    empty = state / "empty.db"  # a snapshot without vectors
    open_db(empty).close()
    pointer = state / "serving.db"  # a pointer whose target is gone
    pointer.symlink_to(state / "missing-target.db")
    for kwargs, failure in (({"socket": str(state / "quoth.sock")}, ("memory_core", "sidecar_unavailable")),
                            ({"db_path": str(empty)}, ("evidence_bundle", "RuntimeError")),
                            ({"db_path": str(pointer)}, ("evidence_bundle", "target_missing")),
                            ({"db_path": str(empty), "socket": str(state / "quoth.sock")},
                             ("evidence_bundle", "RuntimeError"))):
        with pytest.raises(mcp_server.CheckFailed) as raised:
            mcp_server.self_check(**kwargs)
        assert (raised.value.tool, raised.value.error) == failure
        assert "private-state" not in str(raised.value)

    assert mcp_server.main(["--self-check", "--db", str(pointer)]) == 1
    assert capsys.readouterr().out == "FAIL quoth mcp: evidence_bundle (target_missing)\n"


def test_self_check_exit_code_and_line_without_a_child_process(bge_db, tmp_path, monkeypatch, capsys):
    from quoth import serving_cache

    monkeypatch.setattr(serving_cache, "get_embedder", lambda *a, **kw: _BgeFake())
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **kw: pytest.fail("the self-check started a child process"))
    away = str(tmp_path / "away" / "quoth.sock")

    assert mcp_server.main(["--self-check", "--db", str(bge_db)]) == 0
    assert capsys.readouterr().out == "OK quoth mcp: evidence_bundle\n"
    assert mcp_server.main(["--self-check", "--db", str(bge_db), "--socket", away]) == 1
    out = capsys.readouterr().out
    assert out == "FAIL quoth mcp: memory_core (sidecar_unavailable)\n" and away not in out
    with pytest.raises(SystemExit) as raised:
        mcp_server.main(["--self-check"])
    assert raised.value.code == 2 and "give --db, --socket or both" in capsys.readouterr().err


def test_a_snapshot_that_serves_nothing_fails_the_self_check_as_the_nightly_does(bge_db, monkeypatch, capsys):
    """One rule for `quoth mcp --self-check --db` and for the nightly after a switch: a
    snapshot that answers with no excerpt serves nothing, and that is a failure."""
    from quoth import scopes, serving_cache

    monkeypatch.setattr(scopes, "explicit_scopes", lambda: frozenset(scopes.SCOPES))
    monkeypatch.setattr(serving_cache, "get_embedder", lambda *a, **kw: _BgeFake())
    assert mcp_server.main(["--self-check", "--db", str(bge_db)]) == 1
    assert capsys.readouterr().out == "FAIL quoth mcp: evidence_bundle (no_evidence)\n"


def test_vault_and_retrieval_are_refused_without_a_snapshot(capsys, tmp_path):
    """`--socket` alone serves no snapshot, and `--vault` and `--retrieval` say how
    `evidence_bundle` reads one: there they would do nothing. Refused, with the reason."""
    for argv in (["--socket", "--vault", str(tmp_path / "vault")],
                 ["--socket", str(tmp_path / "away.sock"), "--retrieval", "hybrid"]):
        with pytest.raises(SystemExit) as raised:
            mcp_server.main(argv)
        assert raised.value.code == 2
        assert capsys.readouterr().err.endswith(
            "quoth mcp: error: --vault and --retrieval need --db:"
            " they set how evidence_bundle reads a snapshot\n")


def test_cli_self_check_exit_is_the_processes_own(tmp_path):
    """Through the real entry point: the code a job sees is `main`'s, passed to `_exit_now`."""
    env = {"PYTHONPATH": SRC, "QUOTH_HOME": str(tmp_path / "state")}
    done = subprocess.run(
        [sys.executable, "-B", "-m", "quoth.cli", "mcp", "--self-check", "--socket", str(tmp_path / "x.sock")],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (
        1, f"FAIL quoth mcp: memory_core (sidecar_unavailable)\n", "")


def test_a_bare_socket_is_where_the_sidecar_listens_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTH_HOME", str(tmp_path / "state"))
    asked = []
    monkeypatch.setattr(mcp_server, "self_check", lambda **kwargs: asked.append(kwargs) or {"tools": []})
    assert mcp_server.main(["--self-check", "--socket"]) == 0
    assert asked == [{"db_path": None, "socket": str(tmp_path / "state" / "quoth.sock"),
                      "vault": None, "retrieval": "dense"}]


def test_cli_hands_its_flags_to_the_server(monkeypatch, tmp_path):
    from quoth import cli

    state, elsewhere, vault = tmp_path / "state", str(tmp_path / "elsewhere.sock"), str(tmp_path / "vault")
    monkeypatch.setenv("QUOTH_HOME", str(state))
    seen = []
    monkeypatch.setattr(mcp_server, "main", lambda argv: seen.append(argv) or 0)
    monkeypatch.setattr(mcp_server, "_exit_now", lambda code: None)
    cli.main(["mcp"])
    cli.main(["mcp", "--socket", "--self-check"])
    cli.main(["mcp", "--db", str(state / "other.db"), "--socket", elsewhere,
              "--vault", vault, "--retrieval", "hybrid"])
    db = ["--db", str(state / "memory.db")]  # serving's default snapshot, as before
    assert seen == [[*db, "--retrieval", "dense"],  # alone: evidence from the default snapshot
                    ["--socket", "", "--retrieval", "dense", "--self-check"],  # alone: the memory tools
                    ["--db", str(state / "other.db"), "--socket", elsewhere,  # with a snapshot:
                     "--vault", vault, "--retrieval", "hybrid"]]  # the vault and the ranking are its


@pytest.mark.parametrize("error, token", [
    (ValueError("target_missing"), "target_missing"),  # a code of ours: kept
    (RuntimeError("read-only evidence has no current vectors for bge-m3"), "RuntimeError"),
    (RuntimeError("BAAI/bge-m3 ONNX files not found under /opt/quoth/models"), "RuntimeError"),
    (FileNotFoundError(2, "No such file or directory", "/opt/quoth/staging/serving.db"), "FileNotFoundError"),
    (PermissionError(13, "Permission denied", "/private/state/quoth.sock"), "PermissionError"),
])
def test_a_failures_name_never_carries_its_message(error, token):
    assert mcp_server._token(error) == token


# ------------------------------------------------------------------- serving pointer, nightly

@pytest.mark.anyio
async def test_serving_pointer_stdio_swap_and_missing_target(db, tmp_path):
    from quoth.embed.backends import get_embedder
    from quoth.refresh import sha
    from quoth.serving import replace_pointer

    # Freeze two independently addressed hash-ngram fixtures, no production model.
    second = tmp_path / 'second.db'
    with sqlite3.connect(db) as source, sqlite3.connect(second) as target:
        source.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        source.execute('PRAGMA journal_mode=DELETE')
        source.backup(target)
        target.execute("UPDATE chunks SET text=text || ' successor'")
    source.close()
    target.close()
    for snapshot in (db, second):
        snapshot.with_suffix('.manifest.json').write_text(json.dumps({
            'db': str(snapshot), 'db_sha256': sha(snapshot), 'db_bytes': snapshot.stat().st_size,
            'status': 'frozen_current_vault_candidate', 'integrity': 'ok',
            'schema': 'validate_evidence_db'}))
    pointer = tmp_path / 'serving.db'
    pointer.symlink_to(db)
    # The call the nightly's self-check makes after a switch, in the caller's process.
    assert mcp_server.self_check(db_path=str(pointer), model='hash-ngram',
                                 embedder=get_embedder('hash-ngram')) == {
        'in_process': True, 'snapshot_id': sha(db), 'hits': 1, 'tools': ['evidence_bundle']}
    async with stdio_client(_params(tmp_path, "--db", str(pointer))) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def identity():
                result = await session.call_tool('evidence_bundle', {
                    'query': 'basil', 'model': 'hash-ngram', 'k': 2})
                assert not result.is_error
                payload = json.loads(_text(result))
                identity = payload['provenance']['snapshot_id']
                assert all(h['provenance']['snapshot_id'] == identity for h in payload['hits'])
                return identity

            assert await identity() == sha(db)
            replace_pointer(pointer, second)
            # The watcher (5 s interval) validates and swaps in the background.
            for _ in range(80):
                if await identity() == sha(second):
                    break
                await anyio.sleep(0.25)
            assert await identity() == sha(second)
            pointer.unlink()
            pointer.symlink_to(tmp_path / 'missing.db')
            assert await identity() == sha(second)
