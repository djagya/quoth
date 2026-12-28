"""The review card: unreviewed memories on one Telegram message, decided by button taps.

Telegram is faked (no network): a PTB-shaped Application, bot, callback query and keyboard
classes. The sidecar is real, over its Unix socket.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import types
from types import SimpleNamespace

import pytest

from quoth.ledger.compile import core_input, memory_stamp, pick
from quoth import sidecar
from quoth.ledger import core
from test_sidecar import REPO, _load_plugin

NOW = "2026-12-14T09:00:00.000Z"
OWNER, STRANGER, CHAT = 42, 7, 555
# Hermes core callback prefixes (plugins/platforms/telegram/adapter.py `_handle_callback_query`).
CORE_PREFIXES = ("mp:", "mpg:", "mpv:", "mm:", "mc:", "mb", "mx", "mg:", "cp:", "gt:", "ea:", "pa:", "sc:",
                 "cl:", "update_prompt:")


# ------------------------------------------------------------------ fake Telegram

class Button:
    def __init__(self, text, callback_data):
        self.text, self.callback_data = text, callback_data


class Markup:
    def __init__(self, inline_keyboard):
        self.inline_keyboard = inline_keyboard


class CallbackQueryHandler:  # python-telegram-bot's signature: `block` is keyword-only, default True
    def __init__(self, callback, pattern=None, *, block=True):
        self.callback, self.pattern, self.block = callback, pattern, block


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, *, chat_id, text, parse_mode, reply_markup):
        self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, parse_mode=parse_mode, markup=reply_markup))
        return SimpleNamespace(message_id=100 + len(self.sent))


class Application:
    def __init__(self):
        self.bot, self.handlers = Bot(), []

    def add_handler(self, handler, group=0):
        self.handlers.append((group, handler))


class Query:
    def __init__(self, data, user, message_id, chat=CHAT):
        self.data, self.from_user = data, SimpleNamespace(id=user)
        self.message = SimpleNamespace(chat_id=chat, message_id=message_id)
        self.answers, self.edits = [], []

    async def answer(self, text=None):
        self.answers.append(text)

    async def edit_message_text(self, *, text, parse_mode, reply_markup):
        self.edits.append(SimpleNamespace(text=text, parse_mode=parse_mode, markup=reply_markup))


def _fake_telegram(monkeypatch):
    tg = types.ModuleType("telegram")
    tg.InlineKeyboardButton, tg.InlineKeyboardMarkup = Button, Markup
    ext = types.ModuleType("telegram.ext")
    ext.CallbackQueryHandler = CallbackQueryHandler
    tg.ext = ext
    monkeypatch.setitem(sys.modules, "telegram", tg)
    monkeypatch.setitem(sys.modules, "telegram.ext", ext)


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def app(tmp_path):
    a = sidecar.Quoth(ledger_path=tmp_path / "ledger.db")
    yield a
    a.close()


@pytest.fixture
def socket_path(app):
    short = Path(tempfile.mkdtemp(prefix="rc"))  # AF_UNIX paths are short on macOS
    server = sidecar.SidecarServer(short / "s.sock", app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield str(short / "s.sock")
    server.shutdown()
    server.server_close()
    shutil.rmtree(short, ignore_errors=True)


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    thread = threading.Thread(target=lp.run_forever, daemon=True)
    thread.start()
    yield lp
    lp.call_soon_threadsafe(lp.stop)
    thread.join(5)
    lp.close()


class Ctx:
    def __init__(self, with_telegram=True):
        self.commands, self.factories = {}, []
        if with_telegram:
            self.register_telegram_handler = self.factories.append

    def register_memory_provider(self, p):
        pass

    def register_command(self, name, handler, description, args_hint):
        self.commands[name] = handler


@pytest.fixture
def wired(monkeypatch, socket_path, loop):
    """The plugin registered on a Hermes with `register_telegram_handler`, its factory run by the
    'adapter' on the gateway loop: (plugin, ctx, Application)."""
    _fake_telegram(monkeypatch)
    monkeypatch.setenv("QUOTH_SOCKET", socket_path)
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    ctx = Ctx()
    plugin.register(ctx)
    ctx.loop, ctx.cards = loop, plugin.REVIEW_CARDS
    native = Application()

    async def connect():  # the adapter calls factory(native, adapter) from connect(), on its loop
        for factory in ctx.factories:
            factory(native, SimpleNamespace(name="telegram"))
    asyncio.run_coroutine_threadsafe(connect(), loop).result(5)
    return plugin, ctx, native


def _rc(plugin):
    return sys.modules[plugin.__name__ + ".review_card"]


SESSION_VARS = {name: contextvars.ContextVar(name, default=None) for name in (
    "HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_USER_ID", "HERMES_SESSION_CHAT_TYPE")}


@pytest.fixture(autouse=True)
def gateway_session_context(monkeypatch):
    """The fork's `gateway.session_context.get_session_env`: the ContextVar wins when set (even to
    ""), else os.environ, else the default."""
    def get_session_env(name, default=""):
        value = SESSION_VARS[name].get()
        return value if value is not None else os.getenv(name, default)
    pkg, mod = types.ModuleType("gateway"), types.ModuleType("gateway.session_context")
    mod.get_session_env, pkg.session_context = get_session_env, mod
    monkeypatch.setitem(sys.modules, "gateway", pkg)
    monkeypatch.setitem(sys.modules, "gateway.session_context", mod)


def _command(ctx, args, *, platform="telegram", chat=CHAT, user=OWNER, chat_type="dm"):
    """Run the plugin command as the Hermes fork's gateway does (run_inbound.py): the session
    variables bound for this message, then `plugin_handler(user_args)` positionally on an executor
    thread that carries the context."""
    bound = contextvars.copy_context()
    for name, value in zip(SESSION_VARS, (platform, chat, user, chat_type)):
        bound.run(SESSION_VARS[name].set, None if value is None else str(value))
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(bound.run, ctx.commands["quoth"], args).result(20)


def _memory(app, text, since, *, kind="identity", note=None):
    """An auto-added (unreviewed) memory: from chat, or from a note when `note` is its path."""
    with app.lock:
        out = core.propose(app.conn, text=text, kind=kind, origin="owner_note" if note else "owner_statement",
                           proposer="job", evidence_quote=f"my words: {text}", evidence_locator=note or "hermes:tg1:1",
                           verifier=lambda loc, q: True, valid_from=since, auto=True, now=NOW)
    assert out["auto_accepted"]
    return out["claim"]["id"]


def _open(ctx, **session):
    out = _command(ctx, "review", **session)
    if hasattr(ctx, "cards"):  # the card is registered on the gateway loop after the command returns
        asyncio.run_coroutine_threadsafe(_idle(ctx.cards._lock), ctx.loop).result(5)
    return out


async def _idle(lock):  # returns once the holders and waiters ahead of it are done
    async with lock:
        pass


def _tap(loop, native, data, user=OWNER, message_id=None, chat=CHAT):
    (_, handler), = native.handlers
    query = Query(data, user, message_id if message_id is not None else 100 + len(native.bot.sent), chat)
    asyncio.run_coroutine_threadsafe(handler.callback(SimpleNamespace(callback_query=query), None), loop).result(10)
    assert len(query.answers) == 1  # every callback query is answered
    return query


def _buttons(markup):
    return {b.text: b.callback_data for row in markup.inline_keyboard for b in row} if markup else {}


def _events(app, cid):
    with app.lock:
        return core.claim_events(app.conn, cid, detail=True)


def _state(app, cid):
    with app.lock:
        c = core.get(app.conn, cid)
    return c["review_status"], c["reviewed_at"] is not None


# ------------------------------------------------------------------ the owner's taps

def test_owner_taps_keep_drop_skip_through_to_the_summary(app, wired, loop):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    b = _memory(app, "Plays the cello.", "2026-11-02", kind="taste", note="ME/morning pages/2026-11-02.md")
    c = _memory(app, "Drinks green tea.", "2026-12-10", kind="preference")
    assert _open(ctx) is None  # posted: no text reply
    (card,) = native.bot.sent
    assert card.chat_id == str(CHAT) and card.parse_mode == "HTML"
    head = card.text.splitlines()
    assert head[0] == "<b>Memory review</b> · 3 of 3 left · 0 kept · 0 dropped"
    assert head[1] == "Kinds: identity 1 · taste 1 · preference 1"
    assert head[2] == "Sources: chat 2 · morning pages 1"
    assert head[3] == "Dates: 2026-03-01 → 2026-12-10"
    assert "<b>Lives in Quendorf.</b>" in card.text and "identity · since 2026-03-01" in card.text
    assert "<i>“my words: Lives in Quendorf.”</i> (chat)" in card.text
    keys = _buttons(card.markup)
    assert list(keys) == ["Keep", "Drop", "Skip"]  # no Undo before the first tap

    q = _tap(loop, native, keys["Keep"])
    assert q.answers == [None] and len(q.edits) == 1
    assert _state(app, a) == ("accepted", True)
    kept = [e for e in _events(app, a) if e["action"] == "reviewed"]
    assert len(kept) == 1 and re.fullmatch(r"tap:[0-9a-f]{12}:1", kept[0]["detail"]["batch"])
    view = q.edits[0]
    assert view.text.startswith("<b>Memory review</b> · 2 of 3 left · 1 kept · 0 dropped")
    assert "<b>Plays the cello.</b>" in view.text and "(ME/morning pages/2026-11-02.md)" in view.text

    q = _tap(loop, native, _buttons(view.markup)["Drop"])
    assert _state(app, b) == ("rejected", True)
    assert any(e["action"] == "rejected" and e["detail"].get("was_auto") for e in _events(app, b))
    view = q.edits[0]
    assert "<b>Drinks green tea.</b>" in view.text and list(_buttons(view.markup)) == ["Keep", "Drop", "Skip", "Undo"]

    q = _tap(loop, native, _buttons(view.markup)["Skip"])  # the last memory
    assert _state(app, c) == ("accepted", False)  # still unreviewed
    summary = q.edits[0]
    assert summary.text == ("<b>Memory review done</b>\n1 kept · 1 dropped · 1 skipped\n"
                            "1 still unreviewed. /quoth review shows them again.")
    assert list(_buttons(summary.markup)) == ["Undo"]
    assert len(native.bot.sent) == 1  # one message, edited in place


def test_a_tap_that_drops_a_core_line_asks_hermes_for_one_refresh(app, wired, loop, monkeypatch, tmp_path):
    plugin, ctx, native = wired
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    app.core_dir = tmp_path / "core"  # the sidecar publishes the core after a review, as it does when served
    calls = []
    monkeypatch.setattr(plugin, "_request_prompt_refresh", lambda h, chat: calls.append(h) or 0)
    monkeypatch.setattr(plugin, "spawn_context_thread", lambda target, *, name: SimpleNamespace(start=target))
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02", kind="taste")
    _memory(app, "Drinks green tea.", "2026-12-10", kind="preference")
    with app.lock:  # as the nightly job picks: the unreviewed lines are in the core
        ids = [i["id"] for i in core_input(app.conn)["items"]]
        pick(app.conn, ids, memory_stamp(app.conn), actor="assistant:cron")
    assert _open(ctx) is None
    (card,) = native.bot.sent
    assert calls == []  # opening a card changes nothing
    q = _tap(loop, native, _buttons(card.markup)["Drop"])  # the auto-added line leaves the core
    assert calls == [str(home)]
    q = _tap(loop, native, _buttons(q.edits[0].markup)["Skip"])  # no core change: no request
    assert len(calls) == 1
    q = _tap(loop, native, _buttons(q.edits[0].markup)["Undo"])  # undoing the skip changes nothing either
    assert len(calls) == 1
    q = _tap(loop, native, _buttons(q.edits[0].markup)["Keep"])  # reviewed: the line loses its mark
    assert len(calls) == 2


def test_nothing_to_review_posts_no_card(app, wired):
    _, ctx, native = wired
    assert _open(ctx).startswith("Nothing to review") and native.bot.sent == []


# ------------------------------------------------------------------ the sidecar fails

class Flaky:
    """The sidecar client with a rule: `rule(body)` is None (pass through), "lose" (the sidecar
    does it, the reply is lost), "down" (the sidecar never gets it) or an error code (the sidecar
    refuses, `ok` false)."""

    def __init__(self, real, unavailable):
        self.real, self.unavailable, self.rule = real, unavailable, None

    def post(self, path, body, timeout=None):
        verdict = self.rule(body) if self.rule else None
        if verdict == "down":
            raise self.unavailable("ConnectionRefusedError")  # what the client raises when nothing listens
        if verdict not in (None, "lose"):
            return {"ok": False, "error": verdict}
        reply = self.real.post(path, body, timeout=timeout)
        if verdict == "lose":
            raise self.unavailable("timeout")
        return reply


@pytest.fixture
def flaky(wired):
    plugin, _, _ = wired
    cards = plugin.REVIEW_CARDS
    client = Flaky(cards._client(), sys.modules[plugin.__name__ + ".client"].SidecarUnavailable)
    cards._client = lambda: client
    return client


def test_a_refused_read_is_an_error_not_an_empty_queue(app, wired, flaky):
    """An old sidecar answers `unknown_action` to the card read: that is not "nothing to review"."""
    _, ctx, native = wired
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    flaky.rule = lambda body: "unknown_action" if body["action"] == "card" else None
    assert _open(ctx) == "Quoth refused: unknown_action; nothing changed." and native.bot.sent == []


def test_a_refused_read_after_keep_is_not_a_finished_review(app, wired, loop, flaky):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    flaky.rule = lambda body: "internal" if body["action"] == "card" else None
    q = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"])
    assert _state(app, a) == ("accepted", True)  # the Keep landed
    assert q.edits == [] and "Quoth refused: internal" in q.answers[0] and "/quoth review" in q.answers[0]
    assert "review done" not in q.answers[0]


def _two_keeps_and_a_third(app, ctx, loop, native):
    ids = [_memory(app, f"Memory {n}.", f"2026-11-0{n}") for n in (1, 2, 3)]
    _open(ctx)
    view = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"]).edits[0]
    view = _tap(loop, native, _buttons(view.markup)["Keep"]).edits[0]
    return ids, view


def test_a_repeated_undo_after_a_read_failure_undoes_once(app, wired, loop, flaky):
    _, ctx, native = wired
    (a, b, _c), view = _two_keeps_and_a_third(app, ctx, loop, native)
    undo = _buttons(view.markup)["Undo"]
    flaky.rule = lambda body: "internal" if body["action"] == "card" else None
    q = _tap(loop, native, undo)
    assert q.edits == [] and _state(app, b) == ("accepted", False)  # the undo landed
    flaky.rule = None
    assert _tap(loop, native, undo).answers == ["Already done."]  # the same button again
    assert _state(app, a) == ("accepted", True)  # the keep before it is untouched
    assert sum(e["action"] == "review_undone" for e in _events(app, b) + _events(app, a)) == 1


def test_a_repeated_skip_after_a_read_failure_counts_once(app, wired, loop, flaky):
    plugin, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    skip = _buttons(native.bot.sent[0].markup)["Skip"]
    flaky.rule = lambda body: "internal" if body["action"] == "card" else None
    assert _tap(loop, native, skip).edits == []
    flaky.rule = None
    assert _tap(loop, native, skip).answers == ["Already done."]
    (card,) = plugin.REVIEW_CARDS.cards.values()
    assert card.skipped() == [a]


def test_a_refused_tap_redraws_the_card_past_a_decided_memory(app, wired, loop):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    keep = _buttons(native.bot.sent[0].markup)["Keep"]
    _review(app, action="reject", ids=[a], tap="tap:0123456789ab:1")  # decided elsewhere meanwhile
    q = _tap(loop, native, keep)
    assert q.answers == ["That memory is no longer waiting for review."]
    assert "<b>Plays the cello.</b>" in q.edits[0].text and _state(app, a) == ("rejected", True)


def test_a_lost_reply_redraws_the_card(app, wired, loop, flaky):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    flaky.rule = lambda body: "lose" if body["action"] == "accept" else None
    q = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"])
    assert _state(app, a) == ("accepted", True)  # it landed; the reply did not
    assert "<b>Plays the cello.</b>" in q.edits[0].text and q.answers[0].startswith("Quoth did not answer")


def test_a_refusal_that_leaves_the_card_unchanged_still_says_why(app, wired, loop, flaky, monkeypatch):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _open(ctx)
    shown = native.bot.sent[0].text

    async def edit(self, *, text, parse_mode, reply_markup):  # Telegram: "message is not modified"
        if text == shown:
            raise RuntimeError("Message is not modified")
        self.edits.append(text)
    monkeypatch.setattr(Query, "edit_message_text", edit)
    flaky.rule = lambda body: "internal" if body["action"] == "accept" else None
    q = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"])
    assert q.answers == ["Quoth refused: internal; nothing changed."] and _state(app, a) == ("accepted", False)


def test_a_lost_reply_keeps_the_tap_on_the_card_so_undo_reverses_it(app, wired, loop, flaky):
    plugin, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    flaky.rule = lambda body: "lose" if body["action"] == "accept" else None
    view = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"]).edits[0]
    flaky.rule = None
    (card,) = plugin.REVIEW_CARDS.cards.values()
    assert card.count("keep") == 1 and "1 kept" in view.text  # it landed, so the card counts it
    view = _tap(loop, native, _buttons(view.markup)["Undo"]).edits[0]
    assert _state(app, a) == ("accepted", False) and card.taps == []
    assert "<b>Lives in Quendorf.</b>" in view.text


def test_a_refused_keep_leaves_no_tap_on_the_card(app, wired, loop, flaky):
    plugin, ctx, native = wired
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    _open(ctx)
    flaky.rule = lambda body: "internal" if body["action"] == "accept" else None
    view = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"]).edits
    (card,) = plugin.REVIEW_CARDS.cards.values()
    assert card.taps == [] and "Undo" not in _buttons(view[0].markup if view else native.bot.sent[0].markup)


def test_an_undo_of_what_is_already_undone_drops_it_from_the_card(app, wired, loop, flaky):
    plugin, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    view = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"]).edits[0]
    flaky.rule = lambda body: "lose" if body["action"] == "undo" else None
    view = _tap(loop, native, _buttons(view.markup)["Undo"]).edits[0]  # landed; the reply did not
    assert _state(app, a) == ("accepted", False)
    flaky.rule = None
    q = _tap(loop, native, _buttons(view.markup)["Undo"])  # the card still holds the tap
    assert q.answers == ["That tap was already undone."]
    (card,) = plugin.REVIEW_CARDS.cards.values()
    assert card.taps == [] and "Undo" not in _buttons(q.edits[0].markup)


def test_opening_a_card_does_not_wait_for_a_tap_of_the_older_card(app, wired, loop):
    plugin, ctx, native = wired
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    _open(ctx)
    cards = plugin.REVIEW_CARDS
    (old,) = cards.cards.values()
    asyncio.run_coroutine_threadsafe(cards._lock.acquire(), loop).result(5)  # a tap holds the lock (up to ~40 s)
    assert _command(ctx, "review") is None  # the card is posted; it is not "Could not post"
    assert len(native.bot.sent) == 2 and list(cards.cards.values()) == [old]
    loop.call_soon_threadsafe(cards._lock.release)
    asyncio.run_coroutine_threadsafe(_idle(cards._lock), loop).result(5)  # the waiting registration ran first
    (new,) = cards.cards.values()
    assert new is not old and new.message_id == 102


def test_replacing_a_card_waits_for_a_tap_in_flight(app, wired, loop):
    plugin, ctx, native = wired
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    _open(ctx)
    cards = plugin.REVIEW_CARDS
    (old,) = cards.cards.values()
    new = _rc(plugin).Card("f" * 12, old.chat_id, old.user_id)
    asyncio.run_coroutine_threadsafe(cards._lock.acquire(), loop).result(5)  # a tap holds the lock
    posting = asyncio.run_coroutine_threadsafe(cards._register(new), loop)
    for _ in range(5):  # let the loop run: the post is waiting for the lock
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(5)
    assert not posting.done() and list(cards.cards.values()) == [old]
    loop.call_soon_threadsafe(cards._lock.release)
    posting.result(5)
    assert list(cards.cards.values()) == [new]


# ------------------------------------------------------------------ refusals change nothing

def test_a_tap_from_anyone_else_changes_nothing(app, wired, loop):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _open(ctx)
    keep = _buttons(native.bot.sent[0].markup)["Keep"]
    q = _tap(loop, native, keep, user=STRANGER)
    assert q.answers == ["Only the person who opened this review can use it."] and q.edits == []
    assert _state(app, a) == ("accepted", False)
    assert _tap(loop, native, keep).edits  # the owner's own tap still works


def test_a_tap_on_a_closed_card_changes_nothing(app, wired, loop):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _open(ctx)
    old = _buttons(native.bot.sent[0].markup)["Keep"]
    _open(ctx)  # a newer card closes the older one
    q = _tap(loop, native, old, message_id=101)
    assert q.answers == ["This card is closed. Send /quoth review for a new one."] and q.edits == []
    forged = old.replace(old.split(":")[1], "0" * 12)
    assert _tap(loop, native, forged, message_id=102).answers[0].startswith("This card is closed")
    new = _buttons(native.bot.sent[1].markup)["Keep"]
    assert _tap(loop, native, new, message_id=101).answers[0].startswith("This card is closed")  # wrong message
    assert _state(app, a) == ("accepted", False)


def test_a_double_tap_decides_once(app, wired, loop):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    b = _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    drop = _buttons(native.bot.sent[0].markup)["Drop"]
    assert _tap(loop, native, drop).edits
    q = _tap(loop, native, drop)
    assert q.answers == ["Already done."] and q.edits == []
    assert _state(app, a) == ("rejected", True) and _state(app, b) == ("accepted", False)
    assert sum(e["action"] == "rejected" for e in _events(app, a)) == 1


def test_undo_reverses_the_last_tap(app, wired, loop):
    _, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    b = _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    view = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"]).edits[0]
    view = _tap(loop, native, _buttons(view.markup)["Skip"]).edits[0]
    assert view.text.startswith("<b>Memory review done</b>")
    view = _tap(loop, native, _buttons(view.markup)["Undo"]).edits[0]  # the skip: b is back
    assert "<b>Plays the cello.</b>" in view.text
    view = _tap(loop, native, _buttons(view.markup)["Undo"]).edits[0]  # the keep: a is unreviewed again
    assert "<b>Lives in Quendorf.</b>" in view.text
    assert view.text.startswith("<b>Memory review</b> · 2 of 2 left · 0 kept · 0 dropped")
    assert _state(app, a) == ("accepted", False) and _state(app, b) == ("accepted", False)
    undone = [e for e in _events(app, a) if e["action"] == "review_undone"]
    assert len(undone) == 1 and undone[0]["detail"]["undo_of"].endswith(":1")
    assert undone[0]["detail"]["via"].startswith("tap:")
    assert list(_buttons(view.markup)) == ["Keep", "Drop", "Skip"]


# ------------------------------------------------------------------ the sidecar's tap approval

def _review(app, **body):
    return app.review({"context": "primary", **body})


def test_a_tap_approves_one_unreviewed_memory_once(app):
    auto = _memory(app, "Lives in Quendorf.", "2026-03-01")
    with app.lock:
        pending = core.propose(app.conn, text="Ari likes rain.", kind="taste", origin="assistant_proposal",
                               proposer="assistant", now=NOW)["claim"]["id"]
    tap = "tap:0123456789ab:1"
    for body, code in (({"action": "accept", "ids": [auto], "tap": "tap:XYZ:1"}, "invalid_tap"),
                       ({"action": "edit", "ids": [auto], "tap": tap, "text": "x"}, "tap_not_for_action"),
                       ({"action": "accept", "ids": [auto, pending], "tap": tap}, "tap_not_for_action"),
                       ({"action": "undo", "tap": tap, "undo_of": "tap:ba9876543210:1"}, "invalid_undo_of"),
                       ({"action": "undo", "tap": tap, "undo_of": "hermes:tg1:5"}, "invalid_undo_of")):
        with pytest.raises(sidecar.SidecarError) as err:
            _review(app, **body)
        assert err.value.code == code
    out = _review(app, action="accept", ids=[pending], tap=tap)  # a tap never accepts a pending claim
    assert out["results"] == [] and out["errors"] == [{"id": pending, "error": "not_unreviewed"}]
    assert _state(app, pending) == ("pending", False)
    out = _review(app, action="accept", ids=[auto], tap="tap:0123456789ab:2")
    assert [r["id"] for r in out["results"]] == [auto] and out["approval_locator"] == "tap:0123456789ab:2"
    with app.lock:
        assert core.get(app.conn, auto)["review_note"] == "approved via tap:0123456789ab:2"
    with pytest.raises(sidecar.SidecarError) as err:
        _review(app, action="reject", ids=[auto], tap="tap:0123456789ab:2")
    assert err.value.code == "tap_spent"


def test_model_tools_cannot_send_a_tap(app, socket_path, monkeypatch):
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    provider = plugin.QuothMemoryProvider(socket_path)
    provider._client = plugin.SidecarClient(socket_path)
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    out = json.loads(provider.handle_tool_call("review_claims", {
        "action": "accept", "ids": [a], "tap": "tap:0123456789ab:1"}))
    assert out == {"ok": False, "error": "approval_quote_required"}
    assert _state(app, a) == ("accepted", False)


# ------------------------------------------------------------------ Hermes contract

def test_register_telegram_handler_contract(app, wired):
    """Hermes fork: `ctx.register_telegram_handler(factory)`; the adapter calls `factory(native,
    adapter)` at connect, and PTB runs the first matching handler, so ours is scoped by pattern.
    The command is called as run_inbound.py does: `plugin_handler(user_args)`, no source, the chat
    read from the session variables the gateway binds."""
    plugin, ctx, native = wired
    assert ctx.factories == [plugin.REVIEW_CARDS.factory]
    ((group, handler),) = native.handlers
    assert group == 0 and isinstance(handler, CallbackQueryHandler) and handler.pattern
    for prefix in CORE_PREFIXES:
        assert not re.match(handler.pattern, prefix + "x")  # core button flows stay untouched
    _memory(app, "x" * 600, "2026-03-01")
    assert _command(ctx, "review") is None  # posted
    assert native.bot.sent[0].chat_id == str(CHAT)
    for data in _buttons(native.bot.sent[0].markup).values():
        assert re.match(handler.pattern, data) and len(data.encode()) <= 64


@pytest.mark.parametrize("session", [
    {"platform": None}, {"chat": None}, {"user": None}, {"chat_type": None},  # an unbound variable
    {"platform": ""}, {"chat": ""}, {"user": ""}, {"chat_type": ""},  # bound empty, as the gateway does
    {"platform": "discord"}, {"chat_type": "group"}, {"chat_type": "channel"}], ids=str)
def test_no_card_unless_the_session_is_a_telegram_private_chat(app, wired, session):
    plugin, ctx, native = wired
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    assert _open(ctx, **session) == _rc(plugin).IN_TEXT and native.bot.sent == []


def test_the_plugin_loads_without_the_telegram_api(app, socket_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "telegram", raising=False)
    monkeypatch.setenv("QUOTH_SOCKET", socket_path)
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    ctx = Ctx(with_telegram=False)
    plugin.register(ctx)
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    assert _open(ctx) == _rc(plugin).NO_CARD  # no card: review in text
    assert "/quoth review" in ctx.commands["quoth"]("")  # the other views work as before
    assert "telegram" not in sys.modules


def test_the_card_fits_one_telegram_message_and_escapes_html(app, wired):
    plugin, ctx, native = wired
    cards = plugin.REVIEW_CARDS
    card = _rc(plugin).Card("0123456789ab", str(CHAT), str(OWNER))
    data = {"unreviewed": 9999, "by_kind": {k: 999 for k in plugin.KINDS},
            "by_source": {f"folder {'x' * 200} {n}": 9 for n in range(40)},
            "dates": ["2026-01-01", "2026-12-31"],
            "item": {"id": 123456789, "text": "<b>&" + "y" * 600, "kind": "identity", "since": "2026-01-01",
                     "until": "2026-06-01", "replaced_by": 987654321, "quote": "<i>" + "q" * 500,
                     "source": "notes", "locator": "N/" + "z" * 500 + ".md"}}
    text, _ = cards._render(card, data)
    assert len(text) <= 4096 and "&lt;b&gt;&amp;" in text and "&lt;i&gt;" in text and "other 315" in text


def test_a_reloaded_plugin_says_the_card_needs_a_restart_in_the_owners_chat(app, socket_path, monkeypatch):
    # A Hermes plugin reload imports the plugin anew; the adapter keeps the first factory, so the new
    # instance is never wired. The owner's private chat must not be told to use a private chat.
    monkeypatch.setenv("QUOTH_SOCKET", socket_path)
    plugin = _load_plugin(monkeypatch, REPO / "hermes_plugin" / "quoth")
    ctx = Ctx(with_telegram=False)
    plugin.register(ctx)
    _memory(app, "Lives in Quendorf.", "2026-03-01")
    reply = _open(ctx)
    assert reply == _rc(plugin).NO_CARD and "restart" in reply


def test_a_lost_keep_that_never_landed_is_not_counted(app, wired, loop, flaky):
    plugin, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    flaky.rule = lambda body: "down" if body["action"] == "accept" else None
    q = _tap(loop, native, _buttons(native.bot.sent[0].markup)["Keep"])
    (card,) = plugin.REVIEW_CARDS.cards.values()
    assert _state(app, a) == ("accepted", False) and card.taps == [] and "1 kept" not in q.edits[0].text


def test_a_tap_does_not_hold_up_the_owners_other_messages(wired):
    _, _, native = wired
    ((_, handler),) = native.handlers
    assert handler.block is False  # PTB runs it beside other updates; the card's lock orders taps


def test_a_lost_reply_then_a_failed_read_does_not_let_the_old_buttons_count_twice(app, wired, loop, flaky):
    plugin, ctx, native = wired
    a = _memory(app, "Lives in Quendorf.", "2026-03-01")
    _memory(app, "Plays the cello.", "2026-11-02")
    _open(ctx)
    keep = _buttons(native.bot.sent[0].markup)["Keep"]
    flaky.rule = lambda body: "lose" if body["action"] == "accept" else "down" if body["action"] == "card" else None
    first = _tap(loop, native, keep)  # landed, reply lost, and the re-read failed
    assert first.answers[0].endswith("Send /quoth review to go on.")  # the card is spent: say how to go on
    flaky.rule = None
    assert _tap(loop, native, keep).answers == ["Already done."]  # the old button does not count it again
    (card,) = plugin.REVIEW_CARDS.cards.values()
    assert card.count("keep") == 1 and _state(app, a) == ("accepted", True)
