"""The review card: the owner's unreviewed memories, one at a time, on one Telegram message.

`/quoth review` posts the card in the owner's private chat; each button tap edits it in place
to the next memory (oldest first) and ends on a short summary. Keep marks the memory reviewed,
Drop rejects it, Skip passes over it for this card, Undo reverses the last tap.

Who may tap: only the Telegram user who opened the card (Hermes ran the command, so its user
allowlist admitted them), in the chat and on the message the card was posted to. Anyone else,
a card the plugin no longer holds (a newer card, a gateway restart) and a second tap on a memory
already decided change nothing and say so in the tap's answer.

How a tap is approved: the sidecar's review route takes `tap` (`tap:<card>:<n>`, one per tap)
instead of the owner's verbatim words. It is the batch of the decision it makes, so the ledger
shows it was a tap and Undo reverses exactly it; a tap decides one unreviewed memory once. Model
tools never send `tap`: only this handler does.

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
NOTHING = "Nothing to review: every memory added without review has been reviewed."
UNREACHABLE = "Quoth sidecar is not reachable right now."
NOT_YOURS = "Only the person who opened this review can use it."
STALE = "This card is closed. Send /quoth review for a new one."
ALREADY = "Already done."


@dataclass
class Card:
    id: str
    chat_id: str
    user_id: str
    message_id: int | None = None
    shown: int = 0  # the memory on the card; 0 on the summary
    taps: list[tuple[str, int, str | None]] = field(default_factory=list)  # (action, claim, tap locator)
    seq: int = 0

    def count(self, action: str) -> int:
        return sum(1 for a, _, _ in self.taps if a == action)

    def skipped(self) -> list[int]:
        return [cid for a, cid, _ in self.taps if a == "skip"]

    def next_tap(self) -> str:
        self.seq += 1
        return f"tap:{self.id}:{self.seq}"


class ReviewCards:
    """Open cards (in memory: a gateway restart closes them) and the Telegram handler."""

    def __init__(self, client: Callable[[], SidecarClient]):
        self._client = client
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
        native.add_handler(CallbackQueryHandler(self.on_tap, pattern=PATTERN))

    # ------------------------------------------------------------ opening

    def open(self, source: Any) -> str | None:
        """`/quoth review` (a sync command, off the loop): post a card; None once it is posted,
        else the text to reply with."""
        platform = getattr(getattr(source, "platform", None), "value", getattr(source, "platform", None))
        if self.bot is None or self.loop is None or platform != "telegram":
            return IN_TEXT
        if getattr(source, "chat_type", "dm") != "dm":
            return IN_TEXT
        card = Card(secrets.token_hex(6), str(source.chat_id), str(source.user_id))
        try:
            data = self._data(card)
        except SidecarUnavailable:
            return UNREACHABLE
        if data.get("item") is None:
            return NOTHING
        text, markup = self._render(card, data)
        try:
            sent = asyncio.run_coroutine_threadsafe(self.bot.send_message(
                chat_id=card.chat_id, text=text, parse_mode="HTML", reply_markup=markup), self.loop).result(TIMEOUT)
        except Exception:
            logger.warning("quoth review card could not be posted", exc_info=True)
            return "Could not post the review card."
        card.message_id = sent.message_id
        # One open card per person and chat: an older one is closed.
        self.cards = {k: c for k, c in self.cards.items()
                      if (c.chat_id, c.user_id) != (card.chat_id, card.user_id)} | {card.id: card}
        return None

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
            try:
                refused = await asyncio.to_thread(self._apply, card, ACTIONS[parts[2]])
                if refused:
                    return refused
                data = await asyncio.to_thread(self._data, card)
            except SidecarUnavailable:
                return UNREACHABLE
            text, markup = self._render(card, data)
            try:
                await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=markup)
            except Exception:
                logger.warning("quoth review card could not be edited", exc_info=True)
        return None

    def _apply(self, card: Card, action: str) -> str | None:
        """Record one tap; the refusal to show, or None. Keep and Drop go through the sidecar's
        review route with the tap as their approval; Undo reverses the last tap."""
        if action == "skip":
            card.taps.append(("skip", card.shown, None))
            return None
        if action == "undo":
            if not card.taps:
                return "Nothing to undo."
            last, claim, locator = card.taps[-1]
            if locator is not None:
                reply = self._review({"action": "undo", "tap": card.next_tap(), "undo_of": locator})
                if not reply.get("ok") or reply.get("errors"):
                    return f"Not undone: {_reason(reply)}"
            card.taps.pop()
            return None
        locator = card.next_tap()
        reply = self._review({"action": "accept" if action == "keep" else "reject", "ids": [card.shown],
                              "tap": locator})
        if not reply.get("ok") or not reply.get("results"):
            return f"Not changed: {_reason(reply)}"
        card.taps.append((action, card.shown, locator))
        return None

    # ------------------------------------------------------------ sidecar and rendering

    def _review(self, body: dict) -> dict:
        return self._client().post("/v1/review", {**body, "context": "primary"}, timeout=TIMEOUT)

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


def _reason(reply: dict) -> str:
    errors = reply.get("errors") or []
    return str(reply.get("error") or (errors[0].get("error") if errors else "") or "refused")
