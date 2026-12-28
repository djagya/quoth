"""Owner-authored text extraction from Hermes state.db rows, and quote verification.

The extraction rules (constants and the functions from `_clean_text` through
`_authored_payload`) follow Hermes' transport formats: what the gateway wraps around a
message (reply quotes, voice transcripts, attachment captions, runtime notes, the
`[<sender>] ` tag of shared sessions) is removed, and only what the owner typed or
dictated counts as the owner's own words. What begins with a bracket that is none of
these is Hermes's, whatever it says.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from ..redact import redact

ALLOWED_SOURCES = {"telegram"}
# What Hermes itself says in a chat as a user row, unmarked, and does not put in brackets (agent/conversation_loop.py,
# cron/scheduler_delivery.py, tools/process_registry_notifications.py).
HERMES_PROMPTS = (
    "Cronjob Response:",
    "A background subagent you dispatched earlier has finished.",
    "A background fan-out of ",
    "You've reached the maximum number of tool-calling iterations",
    "You just executed tool calls but returned an empty response.",
    "Your previous turn indicated a tool call but none was included.",
    "Continue from the compressed conversation context above.",
    "The interrupted request was:\n<interrupted_request>",
)
# Hermes display kinds of rows the gateway injects into a chat as role='user': what it wrote by itself (its MACHINERY_DISPLAY_KINDS,
# gateway/response_filters.py), and "hidden", which a message of the owner's can get too.
BY_ITSELF_KINDS = ("internal_notification", "async_delegation_complete", "process_complete")
INJECTED_DISPLAY_KINDS = ("hidden", *BY_ITSELF_KINDS)
STRIPPABLE_RUNTIME_NOTE_PREFIXES = ("[System note:", "[Note: ")
_LANGUAGE_SERVER = "[System note: the language server reported"  # what follows this one is Hermes's too

_WS_RE = re.compile(
    r"[ \t\r\f\v\x1e\x1f\x85\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+"
)

# The sender tag Hermes puts before a message in a shared session, `[<display name>] `: a name of at most 240 characters,
# brackets in it too, and a space (`[<name>|<id>]` and a new line in a group it only observes). Hermes has marks of that form,
# and the owner's "[2026-12-28 10:00] …" and "[[Garden]] …" are no names.
_NAME = r"(?:[^\[\]\n]|\[[^\[\]\n]{0,240}\]){1,240}"
SENDER_TAG = (r"\[(?!(?:Goal set|Delivered from|The user|SYSTEM|CONTEXT|OUT-OF-BAND|kanban|browser-control)\b"
              r"|(?:Discussion|IMPORTANT|Note|System(?: note)?):|/|\d{4}-\d|\d\d?:\d|\[[^\[\]\n]*\]\])" + _NAME + r"\]")
_LEADING_TAG_RE = re.compile(r"^(?:" + SENDER_TAG + r"(?: +|$)|\[" + _NAME + r"\|\d+\]\n)")
# With this Hermes goes on after a restart, under the id and the time of the message whose turn was cut.
_RESTARTED = "[System note: The previous turn was interrupted by "
# How Hermes starts a reply (gateway/inbound_reply_context.py): `[Replying to: "…"]`, or with what it replies to named
# ("your previous message", a scheduled report). Before the text it can also put where a message sent while it was at work
# came from, as JSON (gateway/run_busy.py), when it was sent (gateway/message_timestamps.py), and the skills that changed.
_REPLY, _REPLY_END = "[Replying to", '"]\n\n'
_ORIGIN = "Gateway message origin (JSON data"
_PREFACE_RE = re.compile(
    re.escape(_ORIGIN) + r"[^\n]*\n[^\n]*\nDo not guess a reply destination[^\n]*\n\n"
    r"|\[(?:[A-Z][a-z]{2} \d{4}-\d\d-\d\d |\d{4}-\d\d-\d\dT)\d\d:\d\d[^\]\n]*\]"
    r"|\[USER INITIATED SKILLS RELOAD:(?s:.*?)\nUse skills_list to see the updated catalog\.\]")
# What Hermes puts for a command of the owner's (`/blueprint` the last).
_COMMAND = r"\[/(?:init|learn|plan)\b|Set up the '[^\n]+' automation for me \(automation blueprint '|"
# A row Hermes wrote, whole, begins with a bracket ("[Continuing toward your standing goal]"), whatever form it adds next. A
# message of the owner's does not once the sender's tag is cut, a link ("[a](https://…)") and a label of one word before a
# text ("[TODO]: …") aside.
_HERMES_RE = re.compile(r"\[(?=[A-Za-z/][^\]])(?![^\]\n]*\]\(|(?!kanban\b|browser-control\b)[\w-]+\]\s*[^\s\[])|"
                        + _COMMAND + "|".join(map(re.escape, HERMES_PROMPTS)))
# A line inside a text that starts a neighbour of the message, joined to it by a Hermes that did not yet note it. The owner
# may write a bracket at the start of a line or paste a report: only what such a Hermes did join.
_JOINED_RE = re.compile(r"(?m)^(?:" + SENDER_TAG + r" )?(?:" + re.escape(_REPLY) + r"[^\n\"]*: \"|"
                        r"\[(?:ASYNC DELEGATION|IMPORTANT: Background process|IMPORTANT: The user has invoked|System: )|"
                        + _COMMAND + "|".join(map(re.escape, (_ORIGIN, *HERMES_PROMPTS[1:]))) + ")")
_VOICE_RE = re.compile(r'\[The user sent (?:a voice|an audio) message~ Here\'s what they said: "')
# A line of Hermes's about a file that came with the message.
_FILE_NOTE_RE = re.compile(
    r"(?m)^(?:" + SENDER_TAG + r"\s+)?\[(?:Replied-to \w+|User sent [\w ]+:"
    r"|Telegram [^\]\n]+ skipped:|The user attempted to send|voice message could not be transcribed)[^\]\n]*\]"
    r"(?: \[Any transcript quoted above[^\]\n]*\])?\s*$")
# What Hermes adds behind a message: lines that are brackets whole, and what the owner's "@file:" or "@url:" named.
_NOTE_RE = re.compile(r"(?:\[[^\]]*\] ?)+")
_ATTACHED_RE = re.compile(r"(?s)\n\n--- (?:Context Warnings|Attached Context) ---\n.*")

# Hermes's compaction handoff (agent/context_compressor.py): a carrier row holds the summary and the live
# user turn merged into it, after the summary's end marker or before the merged delimiter.
_SUMMARY_PREFIXES = ("[CONTEXT COMPACTION", "[CONTEXT SUMMARY")
_SUMMARY_END = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
_MERGED_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
_REPLAY_HEADER = "[STILL IN PROGRESS"
_TODO_HEADER = "\n[Your active task list was preserved across context compression]"
_MERGED_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
_CARRIERS = (*_SUMMARY_PREFIXES, _MERGED_HEADER)
# Where a message's pictures begin: the line that says where one is stored, the line in place of one, or that a compaction
# dropped it (/retry puts that behind the first without a new line). Hermes writes the words before the pictures
# (agent/image_routing.py), and what it recalled, a hook's text and its notes behind them (agent/turn_context.py).
_PICTURE = r"^\[(?:Image attached(?: at)?: |screenshot(?: detail=\w+)?\]\s*$|Attached image — stripped)"
# What Hermes adds to a turn: all from the pictures on, with its own question when no words came with them, and its todo list.
_ADDED_RE = re.compile(r"(?sm)(?:(?:\AWhat do you see in this image\?\s+)?(?:" + _PICTURE + ")|"
                       + re.escape(_TODO_HEADER) + ").*")

MIN_QUOTE_CHARS = 8
MAX_QUOTE_CHARS = 500
LOCATOR_RE = re.compile(r"^hermes:(?P<session>[A-Za-z0-9_.:-]{1,128}):(?P<message>[0-9]{1,18})$")


def _clean_text(text: str | None) -> str:
    # SQLite may return bytes when a row was stored as BLOB. A binary payload is
    # never owner-authored text; treat it as empty so the row is excluded as
    # non-text rather than crashing the manifest build.
    if isinstance(text, bytes):
        return ""
    return (text or "").strip()


def _strip_leading_runtime_notes(text: str) -> str:
    """Remove generated prefaces while preserving an appended real user payload."""
    raw = text.strip()
    while True:
        if preface := _PREFACE_RE.match(raw):
            raw = raw[preface.end() :].strip()
        elif raw.startswith(STRIPPABLE_RUNTIME_NOTE_PREFIXES):
            boundary = raw.find("]\n\n")
            if boundary < 0 or raw.startswith(_LANGUAGE_SERVER):
                return ""
            raw = raw[boundary + 3 :].strip()
        else:
            return raw


def _normalize_quote(text: str) -> str:
    # NFC first: NFC vs NFD spellings of the same visible text (e.g. é as one
    # codepoint vs base + combining accent) must compare equal, both for quote
    # containment and duplicate thread labels. Whitespace is collapsed after.
    normalized = unicodedata.normalize("NFC", text)
    # Only true Unicode whitespace collapses. Python's \s also matches file/record
    # separators (U+001C–U+001F), which let a control character "match" a space in
    # user_text — a quote that is not literally present.
    return _WS_RE.sub(" ", normalized).strip()


def _transport_text(text: str) -> str:
    """The text of a row that Hermes stored as ``NUL + json:`` and content parts, without decoding media payloads (image
    data URLs make those rows hundreds of kilobytes): as Hermes writes them where it stores text, a picture (here any other
    part) as a line (agent/session_persistence.py), so that every copy of a message reads the same. "" when unreadable."""
    raw = text.strip()
    if not raw.startswith("\x00json:"):
        return raw
    try:
        parts = json.loads(raw[len("\x00json:") :])
    except json.JSONDecodeError:
        return ""
    return "\n".join(part["text"] if part.get("type") == "text" and isinstance(part.get("text"), str) else "[screenshot]"
                     for part in parts if isinstance(part, dict)).strip() if isinstance(parts, list) else ""


def _carried_turn(raw: str) -> str:
    """The user turn a compaction carrier holds, read as Hermes's `split_user_originated_turn` reads it: the
    text before the merged delimiter, or the tail after the summary's end marker; "" for a carrier with
    neither (a standalone handoff, or a format not parsed: fail closed), or with a second end marker (one is
    not Hermes's: a summary quoting it, or a forwarded file holding it). Any other text as it is."""
    if _MERGED_DELIMITER in raw:
        prior, _, summary = raw.partition(_MERGED_DELIMITER)
        if summary.lstrip().startswith(_SUMMARY_PREFIXES):
            return prior.strip().removeprefix(_MERGED_HEADER).strip()
    elif raw.startswith(_SUMMARY_PREFIXES):
        return raw.partition(_SUMMARY_END)[2].strip() if raw.count(_SUMMARY_END) == 1 else ""
    return raw


def _live_turn(raw: str) -> str:
    """`_carried_turn` without what Hermes adds to it (`_ADDED_RE`): "" when nothing else is in it. Hermes restates a
    still-running task after the carrier's end marker or as its own row, behind a one-line header:
    that is no message of the owner's (the original row, archived, still is), so "" for it. What a reply
    quotes can hold any of these marks: when the quote may end behind the cut, a reply without an end (nobody's words)."""
    turn = _carried_turn(raw)
    if turn.startswith(_REPLAY_HEADER):
        return ""
    turn = _ADDED_RE.sub("", turn).rstrip()
    behind = raw[raw.index(turn) + len(turn):]
    return _REPLY if _REPLY in turn and _REPLY_END in f"{behind}\n\n" else turn


def _authored_payload(text: str) -> tuple[str, str | None]:
    """(the owner's own text, what it replies to) of a message: Hermes's wrappers around it are cut, and a text that is
    not one of the known forms is nobody's ("")."""
    raw = _strip_leading_runtime_notes(text)
    reply_context: str | None = None
    if raw.startswith(_REPLY):
        quoted, ended, raw = raw.partition(_REPLY_END)
        if not ended:
            return "", None
        reply_context = quoted.partition(': "')[2]
        raw = raw.strip()
        # Hermes escapes nothing in the text it quotes: with a second end, wherever it is, which one is the quote's is not
        # known. A reply by voice is one of these in the wrapper Hermes wrote until the summer of 2026 (`_VOICE_RE`).
        if _REPLY_END in f"{raw}\n\n":
            return "", reply_context
    raw = _ATTACHED_RE.sub("", raw).strip()
    replied_to_voice = "[Any transcript quoted above" in raw
    raw = _FILE_NOTE_RE.sub("", raw).strip()
    untagged = _LEADING_TAG_RE.sub("", raw)
    if replied_to_voice and untagged.startswith('"'):
        # What was said in the voice note replied to, in quotes, then the owner's words. Nothing in it is escaped either.
        reply_context, _, raw = untagged[1:].partition('"\n\n')
        if '"\n\n' in f"{raw}\n\n" or raw.startswith('"'):
            return "", reply_context

    said = []
    while voice := _VOICE_RE.match(raw):  # what the owner said, one clip after another, then what they typed with it
        clip, ended, raw = raw[voice.end():].partition(_REPLY_END)
        if not ended:
            if not clip.endswith('"]'):
                return "", reply_context
            clip = clip[:-2]
        said.append(clip.replace(r'\"', '"').strip())
    if said:  # (what a voice note replied to says stands behind them then: whose is whose is not known)
        words = "\n\n".join(filter(None, (*said, _typed(raw)))) or "[non-text attachment]"
        return "" if replied_to_voice else words, reply_context
    # Machine-generated image descriptions are context, never owner-authored
    # evidence. There is no durable historical boundary after these captions.
    if re.search(r"\[The user sent (?:an image|images|multiple images)", raw):
        return "", reply_context
    if raw.startswith("[The user sent"):
        # Non-inlined attachment wrappers are one generated header line followed
        # by an explicit sender-tagged instruction. Anything else is ambiguous
        # (a replied-to voice note's transcript stands behind the tag too).
        raw = "" if "[Content of " in raw else raw.partition("]\n\n")[2].strip()
        if not _LEADING_TAG_RE.match(raw) or replied_to_voice:
            return "", reply_context
    if reply_context is not None:
        raw = _said(raw)
        if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):  # what the owner said, in Hermes's quotes
            raw = raw[1:-1]
    return _typed(raw), reply_context


def _said(raw: str) -> str:
    """`raw` without the lines Hermes closes a message with."""
    raw = raw.strip()
    while raw.endswith("]") and _NOTE_RE.fullmatch(raw, start := raw.rfind("\n[") + 1):
        raw = raw[:start].rstrip()
    return raw


def _typed(raw: str) -> str:
    """What the owner typed, without the sender's tag and Hermes's closing lines; "" for a text of Hermes's."""
    raw = _LEADING_TAG_RE.sub("", _said(raw)).strip()
    return "" if _HERMES_RE.match(raw) else raw


def _authored(content: str | None, source: str) -> str | None:
    """The owner-authored payload of a user message's `content` from a session of `source`: the owner's own text,
    the turn a compaction carrier holds, as listed and quoted."""
    if source not in ALLOWED_SOURCES:
        return None
    authored, _ = _authored_payload(_live_turn(_transport_text(_clean_text(content))))
    return None if authored.strip("\u200b") in ("", "[non-text attachment]") else authored


# A chat's sessions, each up to where the next was split from it.
_CHAT_SQL = ("WITH RECURSIVE chat(id, split) AS (SELECT ?, 9223372036854775807 UNION SELECT s.parent_session_id,"
             " (SELECT min(id) FROM messages WHERE session_id = s.id) FROM chat JOIN sessions s ON s.id = chat.id)"
             " SELECT m.id FROM messages m JOIN chat ON m.session_id = chat.id AND m.id < chat.split"
             " WHERE m.role IN (?, ?) ORDER BY m.id DESC")
_CHATS_SQL = f"(SELECT id FROM sessions WHERE source IN ({', '.join('?' * len(ALLOWED_SOURCES))}))"
# The sessions a message's rows can be in: a compaction or a /branch copies them into a child session.
_FAMILY_SQL = ("WITH RECURSIVE up(id) AS (SELECT ? UNION SELECT s.parent_session_id FROM up JOIN sessions s ON s.id = up.id"
               " WHERE s.parent_session_id IS NOT NULL), family(id) AS (SELECT id FROM up UNION SELECT s.id FROM family"
               " JOIN sessions s ON s.parent_session_id = family.id)"
               " SELECT json_group_array(id) FROM family")


class _Row(NamedTuple):
    id: int
    session: str
    role: str
    at: float
    uid: str | None
    joined: list[str]  # the uids of the messages Hermes joined to this one in this row
    visible: int
    content: str
    source: str
    kind: str | None  # Hermes's mark on a row that is not a message of the chat (`INJECTED_DISPLAY_KINDS`)
    tools: int  # it calls tools
    ident: str | None  # the chat platform's id of the message; a /branch copy has none
    branched: int  # a /branch copied it, without its id, mark and list of joined messages: it is older than its chat

    @property
    def locator(self) -> str:
        return f"hermes:{self.session}:{self.id}"

    @property
    def injected(self) -> bool:
        return self.kind in INJECTED_DISPLAY_KINDS

    @property
    def by_itself(self) -> bool:
        """Whether Hermes says it wrote this by itself. What it did not mark, or joined another message to, may be the owner's."""
        return self.kind in BY_ITSELF_KINDS and not self.joined


class _Sent:
    """The user and assistant messages of state.db as they were sent: the one reader of whose words a row holds. A
    message is read from its first row, so nothing a compaction writes is read, whatever role, text, time or place it
    has: Hermes gives a message one `message_uid` and keeps it in every copy (agent/message_metadata.py), also where it
    joins a neighbour to it, or folds the assistant's reply into a user row. A row that is the first to hold a message
    and joins another to it (Hermes's /retry, a message sent while the chat was busy) is nobody's words: which are whose
    is not known. So is one with the start of a reply or a notice inside (`_JOINED_RE`): an older Hermes joined without a note.
    So is a /branch copy with an empty line in it (behind the text a reply quotes), which Hermes puts between two, unless a message
    no /branch copied holds the same words.
    Hermes's /branch, and a Hermes from before `message_uid`, copy rows without the uid: a row with an earlier one's time
    that begins with its words is that row's message, unless the chat platform gave the two an id each or the row is a notice
    of Hermes's, which is known by its uid only. The database can be many GB: only the rows a question needs are read, and of
    the sessions they are in the ids."""

    def __init__(self, db: sqlite3.Connection):
        db.execute("BEGIN")  # one state of the database throughout
        self.db = db
        columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
        uid, joined, ident, kind = (f"m.{c}" if c in columns else "NULL"
                                    for c in ("message_uid", "absorbed_message_uids", "platform_message_id", "display_kind"))
        tools = "coalesce(trim(m.tool_calls), '') NOT IN ('', '[]', 'null')" if "tool_calls" in columns else "0"
        rows = "FROM messages m LEFT JOIN sessions s ON s.id = m.session_id WHERE m.role IN ('user', 'assistant') AND"
        self._sql = (f"SELECT m.id, m.session_id, m.role, m.timestamp, {uid}, {joined}, m.active = 1 OR m.compacted = 1,"
                     f" m.content, s.source, {kind}, {tools}, {ident},"
                     f" {ident} IS NULL AND m.timestamp < s.started_at AND instr(s.model_config, '\"_branched_from\"') > 0 {rows} ")
        self._family_rows = " m.session_id IN (SELECT value FROM json_each(?)) ORDER BY m.id"
        self._ids_sql = f"SELECT m.id, {uid}, {joined}, m.session_id IN {_CHATS_SQL} {rows}{self._family_rows}"
        self._families: dict[str, tuple[str, dict[str, list[tuple[int, bool, bool]]]]] = {}  # by session
        self._at: dict[float, list[_Row]] = {}
        self._messages: dict[int, _Row] = {}  # by row

    def rows(self, where: str, *args):
        for row in map(_Row._make, self.db.execute(f"{self._sql}{where}", args)):
            yield row._replace(joined=_uids(row.joined), content=_transport_text(_clean_text(row.content)))

    def row(self, row_id: int) -> _Row | None:
        return next(self.rows("m.id = ?", row_id), None)

    def _family(self, session: str) -> tuple[str, dict[str, list[tuple[int, bool, bool]]]]:
        """The session's family (ids, as JSON), and by message uid the rows in it that hold the message, oldest first:
        (id, whether the uid is the row's own, whether the row is in the owner's chats)."""
        if session not in self._families:
            family, = self.db.execute(_FAMILY_SQL, (session,)).fetchone()
            held: dict[str, list[tuple[int, bool, bool]]] = {}
            for row_id, own, joined, chats in self.db.execute(self._ids_sql, (*ALLOWED_SOURCES, family)):
                for each in filter(None, (own, *_uids(joined))):
                    held.setdefault(each, []).append((row_id, each == own, bool(chats)))
            self._families |= dict.fromkeys(json.loads(family), (family, held))
        return self._families[session]

    def _holding(self, session: str, uid: str | None) -> list[tuple[int, bool, bool]]:
        return self._family(session)[1].get(uid, [])

    def _first(self, session: str, uid: str | None) -> _Row | None:
        return next((self.row(row_id) for row_id, own, chats in self._holding(session, uid) if own and chats), None)

    def _sent_at(self, at: float) -> list[_Row]:
        """The rows of one time in the owner's chats, linked to each other or not, oldest first."""
        if at not in self._at:
            self._at[at] = list(self.rows(f"m.timestamp = ? AND m.session_id IN {_CHATS_SQL} ORDER BY m.id", at, *ALLOWED_SOURCES))
        return self._at[at]

    def message(self, row: _Row) -> _Row:
        """The row in which the message that `row` holds was sent. A row of no chat of the owner's (a terminal's) is its own:
        nobody's words, a copy of the owner's too."""
        if row.source not in ALLOWED_SOURCES:
            return row
        if row.id not in self._messages:
            first = self._first(row.session, row.uid) or row
            twin = next((r for r in self._sent_at(first.at) if r.id < first.id and _repeats(first, r)), None)
            sent = self.message(twin) if twin else first
            # A notice of Hermes's is known by its uid only: a copy without it can hold a message of the owner's too.
            self._messages[row.id] = first if sent.kind in BY_ITSELF_KINDS else sent
        return self._messages[row.id]

    def copies(self, sent: _Row) -> list[_Row]:
        """Every row that holds the message `sent`, oldest first."""
        same = [r for r in (sent, *self._sent_at(sent.at)) if self.message(r).id == sent.id]
        return [self.row(i) for i in sorted({r.id for r in same} | {i for r in same for i, _, chats in self._holding(r.session, r.uid) if chats})]

    def owners(self, sent: _Row) -> str | None:
        """The owner's words in the message `sent`, or None when it is not theirs. A row a compaction merged a summary onto can
        hold the assistant's reply: should the row that was sent be gone, nobody's."""
        words = _authored(sent.content, sent.source) if sent.role == "user" and not (sent.injected or sent.joined) else None
        if words is None or _MERGED_DELIMITER in sent.content or _JOINED_RE.search(words) or self._noticed(sent):
            return None
        turn = _live_turn(sent.content)
        if turn.startswith(_REPLY):
            turn = turn.partition(_REPLY_END)[2]
        if not (sent.branched and "\n\n" in turn):
            return words
        firsts = (self._first(r.session, r.uid) or r for r in self._sent_at(sent.at))
        return words if any(not r.branched and self.owners(r) == words for r in firsts) else None

    def _noticed(self, sent: _Row) -> bool:
        """Whether `sent` is a notice of Hermes's (or the assistant's text) that lost its mark: a /branch copies it without,
        and the row that has it can be a later one (/retry), a terminal's (a chat it handed to Telegram) or in a chat no longer linked."""
        family = self._family(sent.session)[0]
        for row in (*self._sent_at(sent.at), *self.rows(f"m.timestamp = ? AND{self._family_rows}", sent.at, family)):
            if _begins(sent, row) and any(r.injected or r.role == "assistant" for r in (
                    row, *(self.row(i) for i, own, _ in self._holding(row.session, row.uid) if own))):
                return True
        return False

    def quotable(self, sent: _Row) -> str | None:
        """`owners`, of a message some chat still shows (Hermes's /undo hides a message's rows)."""
        words = self.owners(sent)
        return words if words and any(r.visible for r in self.copies(sent)) else None

    def newest(self, session_id: str, *roles: str) -> list[int]:
        """The rows of the chat of `session_id`, newest first: it goes on from the session before it (a split, a /branch,
        a /new), up to there."""
        return [row_id for row_id, in self.db.execute(_CHAT_SQL, (session_id, roles[0], roles[-1]))]

    def chat(self, session_id: str, *roles: str):
        """(message, shown) of the chat of `session_id`, newest first by the oldest row the chat has of each, without a
        compaction's own rows and the replies at work (a tool call, no text). `shown`: the newest row that holds the message
        is visible (Hermes's /undo hides that one, never the originals a compaction archived). A row joined to a message
        that has no row of its own counts as a message, of nobody's words."""
        ids, newest = self.newest(session_id, *roles), {}
        here = set(ids)
        for row in map(self.row, ids):
            if row.role == "assistant" and (row.tools or not row.content):
                continue
            firsts = [self._first(row.session, uid) for uid in row.joined]
            held = {m.id: m for m in (self.message(row), *(self.message(first) if first else row for first in firsts))}
            for message in reversed(held.values()):  # the last one joined is the newest
                newest.setdefault(message.id, row.visible)
                if not _compaction_row(message.content) and (row.id == message.id or message.id not in here
                        and row.id == min(r.id for r in self.copies(message) if r.id in here)):
                    yield message, newest[message.id]


def _uids(joined: str | None) -> list[str]:
    return json.loads(joined or "[]") or []


def _repeats(row: _Row, earlier: _Row) -> bool:
    """Whether `row`, of the time of `earlier`, is that message again. Two ids of the chat platform are two messages."""
    if row.ident and earlier.ident and (row.ident != earlier.ident or row.content.startswith(_RESTARTED)):
        return row.ident == earlier.ident
    return _begins(row, earlier)


def _begins(row: _Row, earlier: _Row) -> bool:
    """Whether `row` holds the words of `earlier`, or begins with them and a blank line (a neighbour joined to them). Or
    its turn as it stands does: with a neighbour, what a reply quotes may end elsewhere, and a voice reply keeps its quotes."""
    words, begin = (_authored(r.content, "telegram") or r.content for r in (row, earlier))
    turn, first = (_live_turn(r.content) for r in (row, earlier))
    return f"{words}\n\n".startswith(f"{begin}\n\n") or bool(first) and f"{turn}\n\n".startswith(f"{first}\n\n")


def _open(state_db: str | Path):
    return closing(sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True))


class StateDbVerifier:
    """Verify `hermes:<session_id>:<message_id>` + quote against the owner's message there, as it was sent (`_Sent`)."""

    def __init__(self, state_db: str | Path):
        self.state_db = Path(state_db)

    def __call__(self, locator: str, quote: str) -> bool:
        match = LOCATOR_RE.fullmatch(locator or "")
        normalized = _normalize_quote(quote or "")
        if match is None or not MIN_QUOTE_CHARS <= len(normalized) <= MAX_QUOTE_CHARS:
            return False
        try:
            with _open(self.state_db) as db:
                sent = _Sent(db)
                row = sent.row(int(match["message"]))
                text = sent.quotable(sent.message(row)) if row and row.session == match["session"] else None
        except (sqlite3.Error, ValueError):  # ValueError: a list of joined messages that cannot be read
            return False
        return text is not None and normalized in _normalize_quote(text)


def message_time(state_db: str | Path, locator: str) -> str | None:
    """When the message at `hermes:<session>:<message>` was written (UTC ISO time), or None."""
    match = LOCATOR_RE.fullmatch(locator or "")
    if match is None:
        return None
    try:  # a missing state.db is no message either
        with _open(state_db) as db:
            row = db.execute("SELECT timestamp FROM messages WHERE id = ? AND session_id = ?",
                             (int(match["message"]), match["session"])).fetchone()
    except sqlite3.Error:
        return None
    return _utc(row[0]) if row and row[0] else None


def message_copies(state_db: str | Path, locator: str) -> list[str]:
    """The locators of the rows holding the owner's message at `locator`, hidden ones too: first the one it was sent in,
    which a memory cites. Message ids are unique, so a wrong session in `locator` is put right. [locator] for
    anything else (a note, a tap, no owner's message)."""
    match = LOCATOR_RE.fullmatch(locator or "")
    if match is None:
        return [locator]
    try:
        with _open(state_db) as db:
            sent = _Sent(db)
            row = sent.row(int(match["message"]))
            message = row and sent.message(row)
            if message and sent.owners(message):
                return [r.locator for r in sent.copies(message)]
    except (sqlite3.Error, ValueError):
        pass
    return [locator]


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


MAX_LISTED_CHARS = 4000  # text per listed message
MAX_REPLIED_CHARS = 1000  # of the text it replies to, half from each end: what is asked stands first or last


def _listed(sent: _Sent, message: _Row, words: str) -> dict:
    """The owner's `message` whole, credentials redacted: `text` is `words`; `replying_to` what they answer, as Hermes
    quoted it above them: anyone's words, to know what the owner's point to, never evidence."""
    replied = _authored_payload(_live_turn(message.content))[1]
    return {"locator": message.locator, "timestamp": _utc(message.at), "text": redact(words)[0],
            "copies": [r.locator for r in sent.copies(message)]} | ({"replying_to": redact(replied)[0]} if replied else {})


def owner_messages(state_db: str | Path, since: float, until: float, *, limit: int, offset: int = 0) -> dict:
    """The owner's messages sent in [since, until) (epoch seconds), oldest first, a page at a time.

    {messages: [{locator, timestamp, text, replying_to, copies}], next_offset}: each message once, as it was sent (`_Sent`),
    by the row it was sent in, so a locator with a quote from its text verifies; `copies` as `message_copies`, `replying_to`
    only on a reply (`_listed`), its middle cut past MAX_REPLIED_CHARS. Short messages
    count, and so do the same words sent at another time. Credentials are redacted as `episode_search` does (a quote
    copied from redacted text does not verify). Text over MAX_LISTED_CHARS is cut (`truncated`; `owner_message` reads it
    whole). `offset` is a position among the range's user messages, not a count of those listed: pass `next_offset`
    back for the next page; it is None when no more remain.
    """
    listed, next_offset = [], None
    with _open(state_db) as db:
        sent = _Sent(db)
        ids = db.execute("SELECT id FROM messages WHERE role = 'user' AND timestamp >= ? AND timestamp < ? AND session_id IN"
                         f" {_CHATS_SQL} ORDER BY timestamp, id LIMIT -1 OFFSET ?", (since, until, *ALLOWED_SOURCES, offset)).fetchall()
        for position, (row_id,) in enumerate(ids, offset):
            row = sent.row(row_id)
            text = sent.quotable(row) if sent.message(row).id == row.id and LOCATOR_RE.fullmatch(row.locator) else None
            if text is None:
                continue
            if len(listed) == limit:  # one more message exists past this page
                next_offset = position
                break
            listed.append(message := _listed(sent, row, text))
            if len(message["text"]) > MAX_LISTED_CHARS:
                message.update(text=message["text"][:MAX_LISTED_CHARS], truncated=True)
            if len(replied := message.get("replying_to", "")) > MAX_REPLIED_CHARS:
                half = MAX_REPLIED_CHARS // 2
                message["replying_to"] = f"{replied[:half]} […] {replied[-half:]}"
    return {"messages": listed, "next_offset": next_offset}


def owner_message(state_db: str | Path, locator: str) -> dict | None:
    """The owner's message at `locator` as `owner_messages` lists it, but whole (never cut), or None when it is
    not one: a long message (a voice-note transcript) is read in full this way. It is found by its id alone, which is
    unique: the `locator` in the answer is the true one."""
    match = LOCATOR_RE.fullmatch(locator or "")
    if match is None:
        return None
    with _open(state_db) as db:
        sent = _Sent(db)
        row = sent.row(int(match["message"]))
        message = row and sent.message(row)
        text = message and sent.quotable(message)
        return _listed(sent, message, text) | {"truncated": False} if text else None


def find_authored(state_db: str | Path, session_id: str, quote: str, scan: int = 200) -> str | None:
    """Locator of the owner's newest message in the chat of `session_id` that contains `quote`.

    Lets a caller that knows only its session (a Hermes tool call) cite the owner's words;
    the returned locator passes `StateDbVerifier`. Reads the newest `scan` user messages of that chat only.
    """
    normalized = _normalize_quote(quote or "")
    if not session_id or not MIN_QUOTE_CHARS <= len(normalized) <= MAX_QUOTE_CHARS:
        return None
    try:
        with _open(state_db) as db:
            sent = _Sent(db)
            for message in map(sent.message, map(sent.row, sent.newest(session_id, "user")[:scan])):
                if normalized in _normalize_quote(sent.owners(message) or "") and sent.quotable(message) \
                        and LOCATOR_RE.fullmatch(message.locator):
                    return message.locator
    except (sqlite3.Error, ValueError):
        pass
    return None


# the owner's review replies (the memory-review skill's grammar). Compared case-folded, without
# surrounding punctuation.
# An assent is one or more of these words, in any order, with optional fillers ("yes please",
# "да, давай", "ok all", "ок 👍"); 👍 ✅ 👌 count as "ok". At least one assent word is needed.
ASSENT_WORDS = frozenset((
    "ok", "okay", "k", "yes", "yep", "yeah", "sure", "fine", "go", "doit", "apply",
    "ок", "окей", "да", "ага", "угу", "го", "давай", "хорошо", "ладно", "конечно", "применяй"))
ASSENT_FILLERS = frozenset(("please", "all", "correct", "right", "все", "всё", "верно", "правильно", "пожалуйста"))
_ASSENT_EMOJI = ("👍", "✅", "👌")
_ASSENT_PHRASES = (("go ahead", "go"), ("do it", "doit"))
UNDO_REPLIES = frozenset(("undo", "undo it", "undo that", "revert", "отмени", "отмени это", "верни", "откати"))
DROP_WORDS = ("drop", "reject", "удали", "убери", "выкинь")
# Anywhere outside an edit's text, any of these refuses the whole reply.
NEGATION_WORDS = frozenset((
    "no", "not", "nope", "nah", "never", "don't", "dont", "stop", "skip", "wait", "cancel", "later",
    "нет", "не", "ни", "никогда", "отмена", "стоп", "хватит", "подожди", "погоди", "потом", "пропусти",
    "пропустить"))
# Words that drop, forget or undo what they name.
_OFF_WORDS = frozenset((*DROP_WORDS, *(r.split()[0] for r in UNDO_REPLIES), "delete", "remove", "erase",
                        "forget", "забудь", "забудьте", "удалите", "уберите", "выкиньте", "сотри", "сотрите"))
# The review's own words: a text of nothing else says nothing of the owner.
_REVIEW_WORDS = ASSENT_WORDS | ASSENT_FILLERS | NEGATION_WORDS | _OFF_WORDS | {
    "it", "this", "that", "это", "but", "and", "но", "и", "а"}
_AND = r"\b(?:but|and|но|и|а)"
_EDGE_RE = re.compile(r"^[\W_]+|[\W_]+$")
# "3: text" names item 3 of the round, "#12: text" the memory with id 12; "8:30" is a time.
_ITEM = r"(\d{1,3}|#\d+)\s*:(?!\d\d)"
_EDIT_START_RE = re.compile(r"(?:^|[\s,;])" + _ITEM)
_EDIT_SPLIT_RE = re.compile(r"(?:[,;\n]+|(?<=[.!?])\s)\s*(?:" + _AND + r"\s+)?(?=" + _ITEM.replace("(", "(?:", 1) + ")", re.I)
_EDIT_RE = re.compile(_ITEM + r"\s*(\S.*)", re.S)
_CLAUSE_RE = re.compile(r"[,;:.!?\n\u2013\u2014]|\s-\s")
_CORRECTS_RE = re.compile(r"^\W*(?:no|nope|nah|нет)\b")
_TRAILING_AND_RE = re.compile(r"(?<!\ball\s)(?<!\bвсе\s)(?<!\bвсё\s)" + _AND + r"[\s,]*$")  # "all but 3" leaves 3 out
_NUMS = r"\d{1,3}(?:\s*(?:,|and|и)?\s*\d{1,3})*"
_DROP = r"(?:" + _AND + r"\s+)?(?:" + "|".join(DROP_WORDS) + r")\s+"
_DROP_RE = re.compile(r"(?:^|[\s,;:.!])" + _DROP + "(" + _NUMS + r")[\s.!,;]*$")


def reply_key(text: str) -> str:
    return " ".join(_EDGE_RE.sub("", unicodedata.normalize("NFC", text).casefold()).split())


def _assent_head(head: str) -> tuple[bool, list[int]] | None:
    """(assented, numbers to drop) of a reply's part before any edits, or None if not the grammar."""
    text = unicodedata.normalize("NFC", head).casefold()
    for emoji in _ASSENT_EMOJI:
        text = text.replace(emoji, " ok ")
    text = re.sub(r"[\ufe0f\U0001f3fb-\U0001f3ff]", "", text)  # emoji variation and skin tone
    for phrase, word in _ASSENT_PHRASES:
        text = re.sub(rf"\b{phrase}\b", word, text)
    drop = _DROP_RE.search(text)
    words_part = text[:drop.start()] if drop else text
    if re.sub(r"[\w'\s,;:.!\u2013\u2014-]", "", words_part):
        return None  # anything else (another emoji, a symbol) is not the grammar
    words = re.findall(r"[\w']+", words_part)
    if any(w not in ASSENT_WORDS | ASSENT_FILLERS for w in words):
        return None
    assent = any(w in ASSENT_WORDS for w in words)
    if words and not assent:
        return None  # fillers alone ("please", "all") assent to nothing
    return assent, [int(n) for n in re.findall(r"\d+", drop[1])] if drop else []


def is_undo(message: str) -> bool:
    words = [w for w in re.findall(r"[\w']+", reply_key(message)) if w not in ("please", "пожалуйста")]
    return " ".join(words) in UNDO_REPLIES


def _words(text: str) -> list[str]:
    return re.findall(r"[\w']+", unicodedata.normalize("NFC", text).casefold().replace("\u2019", "'"))


def _negation(word: str) -> bool:
    return word in NEGATION_WORDS or word.endswith("n't")


def _negated(text: str) -> bool:
    return any(map(_negation, _words(text)))


def parse_review_reply(message: str) -> dict | None:
    """the owner's reply to a review round, or None when it is not the grammar.

    `ok` / `ok, drop 3 5` / `3: new text` / `#12: new text` (edits last, parted by a line, `;`, `,` or a full stop), or a
    combination; `edits` is {3: text, "#12": text}. This proves whose words they are and which item they name; the
    assistant judges what they mean ("3: not relevant" parses as an edit). So the defaults are opposite: assent and
    drop reach items the owner did not type, and any word outside their closed list refuses them; the text of an edit
    is one item in the owner's own words, and is taken as written but for what `_not_an_edit` names.
    """
    text = unicodedata.normalize("NFC", message or "").strip()
    start = _EDIT_START_RE.search(text)
    head, tail = (text[:start.start(1)], text[start.start(1):]) if start else (text, "")
    edits = {}
    for part in _EDIT_SPLIT_RE.split(tail) if tail else []:
        match = _EDIT_RE.fullmatch(part.strip())
        if match is None or _not_an_edit(match[2]):
            return None
        edits[match[1] if match[1][0] == "#" else int(match[1])] = match[2]
    parsed = _edit_head(head) if edits else None if _negated(head) else _assent_head(head)
    if parsed is None or not (parsed[0] or parsed[1] or edits):
        return None
    return {"assent": parsed[0], "drop": parsed[1], "edits": edits}


def _edit_head(head: str) -> tuple[bool, list[int]] | None:
    """`_assent_head` of what stands before a reply's edits, less a last "but" ("ok, but 3: …"). Outside that
    grammar ("update 3: …", "ok, except 3: …"), or after a "no" that corrects the item ("no, 3: …"), the words approve
    nothing and the edits stand; a negation, or a word that drops, forgets or undoes, refuses the reply (None)."""
    head = " ".join(unicodedata.normalize("NFC", head).casefold().replace("\u2019", "'").split())
    head, corrects = _CORRECTS_RE.subn("", head)
    if _negated(head):
        return None
    parsed = _assent_head(_TRAILING_AND_RE.sub("", head))
    if parsed is not None and not corrects:
        return parsed
    return None if _OFF_WORDS.intersection(_words(head)) else (False, [])


def _review_only(text: str) -> list[str]:
    """The words of `text`, numbers aside, when all are the review's own; else none."""
    words = [w for w in _words(text) if not w.isdigit()]
    return words if all(w in _REVIEW_WORDS or _negation(w) for w in words) else []


def _not_an_edit(text: str) -> bool:
    """Edit text that is a reply by its form: no word at all ("3: 👍"), review words alone ("3: no", "3: удали это"), or
    a clause of them that refuses or drops ("…; drop 4", "…, not 4", "no, leave it"). A "not" before a number too long
    for an item is the owner's fact ("…in 2019, not 2018")."""
    return (not reply_key(text) or bool(_review_only(text))
            or any(w in _OFF_WORDS or _negation(w) and not re.search(r"(?<![#\d])\d{4}", c)
                   for c in _CLAUSE_RE.split(text) for w in _review_only(c)))


def may_forget(message: str, reply: dict | None, claim_id: int) -> bool:
    """Whether the owner's message (`reply`: its `parse_review_reply`) lets memory `claim_id` be forgotten.

    When it names any memory by "#N", only one of those, whatever its words: what they mean is the assistant's to
    judge. Among a round's numbers one text must drop or forget ("1: forget this one"), for no number shows the id."""
    named = {int(n) for n in re.findall(r"#(\d+)", message)}
    if named:
        return claim_id in named
    if reply is None:
        return True
    return (any(not _OFF_WORDS.isdisjoint(_words(text)) for text in reply["edits"].values()) if reply["edits"]
            else not reply["drop"])


def _refusal(message: str) -> bool:
    # A message made only of refusal words ("no, stop") approves nothing, even as a free quote.
    words = re.findall(r"\w+", reply_key(message))
    return bool(words) and all(w in NEGATION_WORDS | {"this", "that", "it", "это"} for w in words)


# What a compaction writes on a row of its own, besides its summary: the todo list, the running task, "continue".
_COMPACTION_ROWS = (_TODO_HEADER.strip(), _REPLAY_HEADER, "Continue from the compressed conversation context above.")


def _compaction_row(content: str) -> bool:
    """Whether a compaction wrote the whole row: no message of the chat. (A picture without words is one, of nobody's words.)"""
    turn = _carried_turn(content)
    return turn.startswith(_COMPACTION_ROWS) or bool(content) and not turn


def _turn_message(state_db: str | Path, session_id: str) -> tuple[str, str] | None:
    """(locator, owner-authored text) of the message that opened the session's current turn, as it was sent, or None:
    the newest message (`_Sent`) must be the owner's, with no completed reply after it. One the owner took back (/undo
    hides its rows) approves nothing."""
    try:
        with _open(state_db) as db:
            sent = _Sent(db)
            row, shown = next(sent.chat(session_id, "user", "assistant"), (None, False))
            text = row and sent.owners(row)
            return (row.locator, text) if text and shown and row.uid and LOCATOR_RE.fullmatch(row.locator) else None
    except (sqlite3.Error, ValueError):  # ValueError: a list of joined messages that cannot be read
        pass
    return None


def approval(state_db: str | Path, session_id: str, quote: str, mode: str) -> tuple[str, str, dict | None] | None:
    """(locator, text, parsed review reply or None) of the owner's approving message in this turn, or None.

    The caller binds the reply to the action (assent for apply, drops for reject, the text for edit, `may_forget`).

    The message must open the session's current turn (`_turn_message`), so an approval never
    outlives the turn it was given in. By `mode`:
    - `review` (apply, accept, reject): `quote` is the whole message and it parses as the
      review grammar (`parse_review_reply`);
    - `edit`: `quote` is in the message, which parses as the review grammar with an "N: text";
    - `undo`: the whole message is an undo word ("undo", "отмени пожалуйста");
    - `free` (forget): `quote` is in the message (MIN_QUOTE_CHARS..MAX_QUOTE_CHARS); a message
      made only of refusals ("no, stop") approves nothing.
    """
    normalized = _normalize_quote(quote or "")
    if not session_id or not normalized:
        return None
    turn = _turn_message(state_db, session_id)
    if turn is None:
        return None
    locator, authored = turn
    message = _normalize_quote(authored)
    whole = normalized == message
    reply = parse_review_reply(authored)  # with its lines: each "N: text" ends at one
    if mode == "review":
        ok = whole and reply is not None
    elif mode == "edit":
        ok = normalized in message and reply is not None and bool(reply["edits"])
    elif mode == "undo":
        ok = whole and is_undo(message)
    else:
        ok = (MIN_QUOTE_CHARS <= len(normalized) <= MAX_QUOTE_CHARS and normalized in message
              and not _refusal(message))
    return (locator, authored, reply) if ok else None


def previous_authored(state_db: str | Path, locator: str) -> list[str]:
    """The owner's messages sent right before the one at `locator` in the same chat (`_Sent`), newest first: those they
    took back, then the newest the chat still shows, none behind one whose words are not known."""
    match, found = LOCATOR_RE.fullmatch(locator or ""), []
    if match is None:
        return found
    try:
        with _open(state_db) as db:
            sent = _Sent(db)
            for row, shown in sent.chat(match["session"], "user"):
                if row.id < int(match["message"]) and not row.by_itself:
                    if sent.owners(row):
                        found.append(row.locator)
                    if shown:
                        break
    except (sqlite3.Error, ValueError):
        return []
    return found
