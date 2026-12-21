"""The review card: the owner's unreviewed memories, one at a time, on one Telegram message.

`/quoth review` posts the card in the owner's private chat; each button tap edits it in place
to the next memory (oldest first) and ends on a short summary. Keep marks the memory reviewed,
Drop rejects it, Skip passes over it for this card, Undo reverses the last tap.

Who may tap: only the Telegram user who opened the card (Hermes ran the command, so its user
allowlist admitted them), in the chat and on the message the card was posted to. The command
gets only its arguments, so the chat and user are read from the session variables the gateway
binds around it (`gateway.session_context.get_session_env`); any of them empty, no card. Anyone else,
a card the plugin no longer holds (a newer card, a gateway restart) and a second tap on a memory
already decided change nothing and say so in the tap's answer.

How a tap is approved: the sidecar's review route takes `tap` (`tap:<card>:<n>`, one per tap)
instead of the owner's verbatim words. It is the batch of the decision it makes, so the ledger
shows it was a tap and Undo reverses exactly it; a tap decides one unreviewed memory once. Model
tools never send `tap`: only this handler does (the sidecar trusts it as it trusts any caller of
its socket). A tap counts once: after it is applied the card no longer accepts its buttons.

Needs the Hermes fork's `register_telegram_handler`; without it there is no card and the review
goes on in text. python-telegram-bot is imported inside the handler only (the gateway has it).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import html
import logging
import secrets
from typing import Any, Callable

from .client import SidecarClient, SidecarUnavailable

logger = logging.getLogger(__name__)

PATTERN = r"^qr:"  # callback_data `qr:<card>:<k|d|s|u>:<claim id shown>`, under Telegram's 64 bytes
ACTIONS = {"k": "keep", "d": "drop", "s": "skip", "u": "undo"}
TIMEOUT = 20.0
MAX_SOURCES = 5  # source labels shown in the header
IN_TEXT = ("Review cards work in your private Telegram chat with the assistant. To review in text, "
           "say \"review my unreviewed memories\".")
NO_CARD = ("The review card needs the gateway's Telegram handler: it is wired when the gateway starts "
           "(restart it after a plugin install or reload). To review in text, say \"review my unreviewed memories\".")
NOT_SENT = ("ConnectionRefusedError", "FileNotFoundError")  # the request never reached the sidecar
NOTHING = "Nothing to review: every memory added without review has been reviewed."
UNREACHABLE = "Quoth sidecar is not reachable right now."
LOST = "Quoth did not answer; the card shows where things stand."
RESTART = "Send /quoth review to go on."
REASONS = {"not_unreviewed": "That memory is no longer waiting for review.",
           "tap_spent": "That tap was already used.",
           "approval_spent": "That memory was already undone once.",
           "nothing_to_undo": "That tap was already undone."}
SESSION = ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_USER_ID", "HERMES_SESSION_CHAT_TYPE")
NOT_YOURS = "Only the person who opened this review can use it."
STALE = "This card is closed. Send /quoth review for a new one."
ALREADY = "Already done."


@dataclass
class Card:
    id: str
    chat_id: str
    user_id: str
    message_id: int | None = None
    shown: int | None = 0  # the memory on the card; 0 on the summary; None once a tap is applied, until redrawn
    taps: list[tuple[str, int, str | None]] = field(default_factory=list)  # (action, claim, tap locator)
    seq: int = 0

    def count(self, action: str) -> int:
        return sum(1 for a, _, _ in self.taps if a == action)

    def skipped(self) -> list[int]:
        return [cid for a, cid, _ in self.taps if a == "skip"]

    def next_tap(self) -> str:
        self.seq += 1
        return f"tap:{self.id}:{self.seq}"


class Refused(Exception):
    """The sidecar answered `ok: false`."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ReviewCards:
    """Open cards (in memory: a gateway restart closes them) and the Telegram handler."""

    def __init__(self, client: Callable[[], SidecarClient], on_reply: Callable[[dict], None]):
        self._client = client
        self._on_reply = on_reply  # sees each review reply (the plugin asks Hermes to refresh the core)
        self.bot: Any = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.cards: dict[str, Card] = {}
        self._lock = asyncio.Lock()  # taps run one at a time

    # ------------------------------------------------------------ Hermes contract

    def factory(self, native: Any, adapter: Any) -> None:
        """`register_telegram_handler` factory: called on the gateway loop with the PTB Application."""
        from telegram.ext import CallbackQueryHandler
        self.loop = asyncio.get_running_loop()
        self.bot = native.bot
        native.add_handler(CallbackQueryHandler(self.on_tap, pattern=PATTERN, block=False))  # taps take turns on _lock

    # ------------------------------------------------------------ opening

    def open(self) -> str | None:
        """`/quoth review` (a sync command on an executor thread; Hermes calls it with the
        arguments only): post a card; None once it is posted, else the text to reply with."""
        try:
            from gateway.session_context import get_session_env
        except ImportError:  # not the Hermes gateway
            return IN_TEXT
        platform, chat_id, user_id, chat_type = (get_session_env(name) for name in SESSION)
        if not (chat_id and user_id) or (platform, chat_type) != ("telegram", "dm"):
            return IN_TEXT
        if self.bot is None or self.loop is None:  # never wired here, or a reload made a new, unwired instance
            return NO_CARD
        card = Card(secrets.token_hex(6), chat_id, user_id)
        try:
            data = self._data(card)
        except SidecarUnavailable:
            return UNREACHABLE
        except Refused as exc:
            return f"Quoth refused: {exc.code}; nothing changed."
        if data.get("item") is None:
            return NOTHING
        text, markup = self._render(card, data)
        try:
            asyncio.run_coroutine_threadsafe(self._send(card, text, markup), self.loop).result(TIMEOUT)
        except Exception:
            logger.warning("quoth review card could not be posted", exc_info=True)
            return "Could not post the review card."
        # Not waited for: it queues behind a tap of the older card, which can run longer than TIMEOUT.
        asyncio.run_coroutine_threadsafe(self._register(card), self.loop)
        return None

    async def _send(self, card: Card, text: str, markup: Any) -> None:
        sent = await self.bot.send_message(chat_id=card.chat_id, text=text, parse_mode="HTML", reply_markup=markup)
        card.message_id = sent.message_id

    async def _register(self, card: Card) -> None:
        async with self._lock:  # waits for a tap of the older card still running
            # One open card per person and chat: an older one is closed.
            self.cards = {k: c for k, c in self.cards.items()
                          if (c.chat_id, c.user_id) != (card.chat_id, card.user_id)} | {card.id: card}

    # ------------------------------------------------------------ taps

    async def on_tap(self, update: Any, context: Any = None) -> None:
        query = update.callback_query
        note = await self._tap(query)
        try:  # every callback query is answered, or the button spins
            await (query.answer(text=note) if note else query.answer())
        except Exception:
            logger.debug("quoth review tap answer refused", exc_info=True)

    async def _tap(self, query: Any) -> str | None:
        parts = (query.data or "").split(":")
        if len(parts) != 4 or parts[2] not in ACTIONS or not parts[3].isdigit():
            return STALE
        card = self.cards.get(parts[1])
        if card is None:
            return STALE
        if str(getattr(query.from_user, "id", "")) != card.user_id:
            return NOT_YOURS
        message = query.message
        if message is None or str(message.chat_id) != card.chat_id or message.message_id != card.message_id:
            return STALE
        async with self._lock:
            if self.cards.get(card.id) is not card:
                return STALE
            if int(parts[3]) != card.shown:
                return ALREADY  # a second tap on a memory already decided (or an older view)
            action = ACTIONS[parts[2]]
            try:
                note = await asyncio.to_thread(self._apply, card, action)
            except Refused as exc:
                note = _say(exc.code)
            except SidecarUnavailable as exc:  # never sent (nothing changed), or a lost reply (it may have landed)
                note = UNREACHABLE if str(exc) in NOT_SENT else LOST
            if note in (None, LOST):
                card.shown = None  # applied, or maybe: these buttons count once, whatever the re-read brings
            try:
                data = await asyncio.to_thread(self._data, card)
            except (SidecarUnavailable, Refused) as exc:
                why = UNREACHABLE if isinstance(exc, SidecarUnavailable) else f"Quoth refused: {exc.code}."
                return f"Done, but the next memory could not be read. {why} {RESTART}" if note is None else f"{why} {RESTART}"
            text, markup = self._render(card, data)  # also after a refusal: it moves past a decided memory
            try:
                await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=markup)
            except Exception:
                logger.warning("quoth review card could not be edited", exc_info=True)
                # A refusal leaves the card as it was (Telegram refuses an identical edit): show its reason.
                return note or f"Done, but the card could not be updated. {RESTART}"
        return note

    def _apply(self, card: Card, action: str) -> str | None:
        """Record one tap; the refusal to show, or None. Keep and Drop go through the sidecar's
        review route with the tap as their approval; Undo reverses the last tap. A tap is recorded
        before the call: a lost reply may still have landed, so only a refusal or a request that never
        reached the sidecar drops the record."""
        if action == "skip":
            card.taps.append(("skip", card.shown, None))
            return None
        if action == "undo":
            if not card.taps:
                return "Nothing to undo."
            locator = card.taps[-1][2]
            if locator is not None:
                try:
                    reply = self._review({"action": "undo", "tap": card.next_tap(), "undo_of": locator})
                except Refused as exc:
                    if exc.code == "nothing_to_undo":  # undone already (an earlier reply was lost)
                        card.taps.pop()
                    return _say(exc.code)
                if reply.get("errors"):
                    return _say(reply["errors"][0].get("error"))
            card.taps.pop()
            return None
        locator = card.next_tap()
        card.taps.append((action, card.shown, locator))
        try:
            reply = self._review({"action": "accept" if action == "keep" else "reject", "ids": [card.shown],
                                  "tap": locator})
        except Refused:
            card.taps.pop()
            raise
        except SidecarUnavailable as exc:
            if str(exc) in NOT_SENT:
                card.taps.pop()
            raise
        if not reply.get("results"):
            card.taps.pop()
            return _say((reply.get("errors") or [{}])[0].get("error"))
        return None

    # ------------------------------------------------------------ sidecar and rendering

    def _review(self, body: dict) -> dict:
        """The sidecar's reply, or Refused when it says `ok: false` (a 400 or 500 is no answer to read)."""
        reply = self._client().post("/v1/review", {**body, "context": "primary"}, timeout=TIMEOUT)
        if not reply.get("ok"):
            raise Refused(str(reply.get("error") or "refused"))
        self._on_reply(reply)
        return reply

    def _data(self, card: Card) -> dict:
        return self._review({"action": "card", "ids": card.skipped()})

    def _render(self, card: Card, data: dict) -> tuple[str, Any]:
        """The card's HTML text and buttons; sets the memory it shows."""
        kept, dropped, skipped = card.count("keep"), card.count("drop"), len(card.skipped())
        left = int(data.get("unreviewed") or 0)
        item = data.get("item")
        card.shown = item["id"] if item else 0
        done = f"{kept} kept · {dropped} dropped" + (f" · {skipped} skipped" if skipped else "")
        if item is None:
            lines = ["<b>Memory review done</b>", done]
            if left:
                lines.append(f"{left} still unreviewed. /quoth review shows them again.")
            return "\n".join(lines), self._buttons(card, undo_only=True)
        e = lambda s: html.escape(str(s), quote=False)  # noqa: E731
        dates = data.get("dates") or []
        sources = list((data.get("by_source") or {}).items())
        source_line = " · ".join(f"{e(k[:40])} {v}" for k, v in sources[:MAX_SOURCES])
        if len(sources) > MAX_SOURCES:
            source_line += f" · other {sum(v for _, v in sources[MAX_SOURCES:])}"
        lines = [f"<b>Memory review</b> · {left} of {left + kept + dropped} left · {done}",
                 "Kinds: " + " · ".join(f"{e(k)} {v}" for k, v in (data.get("by_kind") or {}).items()),
                 "Sources: " + source_line,
                 "Dates: " + (" → ".join(dict.fromkeys(dates)) if dates else "–"),
                 "",
                 f"<b>{e(item['text'])}</b>"]
        when = f"since {item['since']}" + (f" until {item['until']}, replaced by #{item['replaced_by']}"
                                           if item.get("until") else "")
        lines.append(f"{e(item['kind'])} · {when} · #{item['id']}")
        if item.get("quote"):
            where = "chat" if item["source"] == "chat" else (item.get("locator") or item["source"])
            lines.append(f"<i>“{e(item['quote'])}”</i> ({e(where)})")
        return "\n".join(lines), self._buttons(card)

    @staticmethod
    def _buttons(card: Card, undo_only: bool = False) -> Any:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        labels = [] if undo_only else [("k", "Keep"), ("d", "Drop"), ("s", "Skip")]
        if card.taps:
            labels.append(("u", "Undo"))
        if not labels:
            return None
        return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"qr:{card.id}:{key}:{card.shown}")
                                      for key, label in labels]])


def _say(code: Any) -> str:
    return REASONS.get(code) or f"Quoth refused: {code or 'refused'}; nothing changed."
