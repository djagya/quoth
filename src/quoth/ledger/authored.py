"""Owner-authored text extraction from Hermes state.db rows, and quote verification.

The extraction rules (constants and the functions from `_clean_text` through
`_authored_payload`) follow Hermes' transport formats: what the gateway wraps around a
message (reply quotes, voice transcripts, attachment captions, runtime notes, the
`[<sender>] ` tag of shared sessions) is removed, and only what the owner typed or
dictated counts as the owner's own words. Unknown wrappers fail closed.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ..redact import redact

ALLOWED_SOURCES = {"telegram"}
SYNTHETIC_PREFIXES = (
    "[CONTEXT COMPACTION — REFERENCE ONLY]",
    "[Your active task list was preserved across context compression]",
    "[ASYNC DELEGATION",
    '[IMPORTANT: The user has invoked the "',
    "[IMPORTANT: MCP servers have been reloaded",
    "[IMPORTANT: Background process ",
    "[Telegram reaction update:",
    "[SYSTEM:",
    "[System note:",
    "[Note: model was just switched",
    # Hermes-injected "user" turns (kanban wakes, cron deliveries, goal nudges, process and
    # completion notices, compaction carriers). Formats from hermes-agent (gateway/wake.py,
    # cron/scheduler_delivery.py, hermes_cli/goals.py, tools/process_registry_notifications.py,
    # agent/context_compressor.py).
    "[kanban",
    "[Cron delivery:",
    "[Cronjob",
    "Cronjob Response:",
    "[Continuing toward",
    "[IMPORTANT:",
    "[ASYNC ",
    "[PRIOR CONTEXT",
    "[CONTEXT SUMMARY",
    "[Planning state preserved",
    "[OUT-OF-BAND USER MESSAGE",  # wrapper format not parsed: fail closed
    "[Telegram ",
    "A background subagent you dispatched earlier has finished.",
    "A background fan-out of ",
    "[Your ",
    "Continue from the compressed conversation context above.",
)
# Hermes display kinds of rows the gateway injects into a chat as role='user'.
INJECTED_DISPLAY_KINDS = ("internal_notification", "hidden", "async_delegation_complete")
STRIPPABLE_RUNTIME_NOTE_PREFIXES = (
    "[System note:",
    "[Note: model was just switched",
)

_WS_RE = re.compile(
    r"[ \t\r\f\v\x1e\x1f\x85\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+"
)

# The sender tag Hermes puts before a message in a shared session: `[<display name>] `.
# A bracketed name without a colon; Hermes' own bracketed markers are never a tag.
SENDER_TAG = (r"\[(?!(?:image attachment|non-text attachment|Image attached at|Replied-to image"
              r"|The user sent|Content of|Replying to)\b)[^\[\]\n:]{1,64}\]")
_LEADING_TAG_RE = re.compile(r"^" + SENDER_TAG + r"\s*")
_TRAILING_TAG_RE = re.compile(r"\n+" + SENDER_TAG + r"\s*$")

# Hermes's compaction handoff (agent/context_compressor.py): a carrier row holds the summary and the live
# user turn merged into it, after the summary's end marker or before the merged delimiter.
_SUMMARY_PREFIXES = ("[CONTEXT COMPACTION", "[CONTEXT SUMMARY")
_SUMMARY_END = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
_MERGED_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
_REPLAY_HEADER = "[STILL IN PROGRESS"
_TODO_HEADER = "\n[Your active task list was preserved across context compression]"
_MERGED_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"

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
    while any(raw.startswith(prefix) for prefix in STRIPPABLE_RUNTIME_NOTE_PREFIXES):
        boundary = raw.find("]\n\n")
        if boundary < 0:
            return ""
        raw = raw[boundary + 3 :].strip()
    return raw


# A runtime note may also be appended after the authored payload (session-reset
# and gateway-restart notes). Only a trailing standalone note is stripped:
# mid-message mentions of these markers are user content. The note may follow
# transport markers separated by a single newline.
TRAILING_RUNTIME_NOTE_RE = re.compile(
    r"\n+\[(?:System note|Note: model was just switched)[^\]]*\]\s*$"
)


def _strip_trailing_runtime_notes(text: str) -> str:
    while True:
        stripped = TRAILING_RUNTIME_NOTE_RE.sub("", text)
        if stripped == text:
            return stripped
        text = stripped


def _synthetic_reason(text: str, source: str) -> str | None:
    if source not in ALLOWED_SOURCES:
        return f"excluded_source:{source}"
    text = _strip_leading_runtime_notes(text)
    if not text or re.fullmatch(r"[\s\u200b]*", text):
        return "empty"
    # A leading transport sender tag does not make an injected payload authored.
    bare = _LEADING_TAG_RE.sub("", text, count=1)
    if any(text.startswith(prefix) or bare.startswith(prefix) for prefix in SYNTHETIC_PREFIXES):
        return "runtime_generated"

    # Scheduled executions have their own non-Telegram session sources and are
    # excluded above. Do not classify conversational Telegram text by phrases it
    # happens to quote; those phrases are legitimate subjects of discussion.
    return None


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
    """Remove Hermes' multimodal JSON envelope without decoding media payloads.

    Historical message rows can contain ``NUL + json:`` followed by content
    parts. Image data URLs make those rows hundreds of kilobytes even when
    the owner authored one sentence. Only text parts belong in the semantic packet;
    binary/data-URL parts remain represented by their text attachment markers.
    """
    raw = text.strip()
    if not raw.startswith("\x00json:"):
        return raw
    try:
        parts = json.loads(raw[len("\x00json:") :])
    except json.JSONDecodeError as exc:
        raise ValueError("transport_envelope_invalid") from exc
    if not isinstance(parts, list):
        raise ValueError("transport_envelope_invalid")
    text_parts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            text_parts.append(part["text"])
    return "\n".join(text_parts).strip()


def _live_turn(raw: str) -> str:
    """The user turn a compaction carrier holds, read as Hermes's `split_user_originated_turn` reads it: the
    text before the merged delimiter, or the tail after the summary's end marker; "" for a carrier with
    neither (a standalone handoff, or a format not parsed: fail closed), or with a second end marker (one is
    not Hermes's: a summary quoting it, or a forwarded file holding it). Hermes restates a still-running task
    after the carrier's end marker or as its own row, behind a one-line header:
    that is no message of the owner's (the original row, archived, still is), so "" for it. The todo list Hermes
    appends to the live turn is cut, as its `_strip_stale_todo_snapshot` does. Any other text as it is."""
    turn = raw
    if _MERGED_DELIMITER in raw:
        prior, _, summary = raw.partition(_MERGED_DELIMITER)
        if summary.lstrip().startswith(_SUMMARY_PREFIXES):
            prior = prior.strip()
            turn = prior[len(_MERGED_HEADER):].strip() if prior.startswith(_MERGED_HEADER) else prior
    elif raw.startswith(_SUMMARY_PREFIXES):
        turn = raw.partition(_SUMMARY_END)[2].strip() if raw.count(_SUMMARY_END) == 1 else ""
    return "" if turn.startswith(_REPLAY_HEADER) else turn.partition(_TODO_HEADER)[0].rstrip()


def _authored_payload(text: str) -> tuple[str, str | None]:
    """Separate transport/context wrappers from owner-authored text.

    Known wrappers are parsed narrowly. Unknown or structurally ambiguous
    attachment wrappers fail closed so machine captions and document prose can
    never become quote-level evidence.
    """
    raw = _transport_text(text)
    if not raw:
        return "[non-text attachment]", None
    raw = _strip_leading_runtime_notes(raw)
    if not raw:
        return "", None
    bare = _LEADING_TAG_RE.sub("", raw, count=1)
    if any(raw.startswith(prefix) or bare.startswith(prefix) for prefix in SYNTHETIC_PREFIXES):
        return "", None

    reply_context: str | None = None
    had_reply_wrapper = raw.startswith("[Replying to:")
    if had_reply_wrapper:
        marker = '"]\n\n'
        # The first unescaped terminator closes the assistant quotation. A later
        # identical sequence may belong to the owner's own payload.
        pos = -1
        escaped = False
        for index in range(len("[Replying to:"), len(raw) - len(marker) + 1):
            char = raw[index]
            if char == "\\" and not escaped:
                escaped = True
                continue
            if raw.startswith(marker, index) and not escaped:
                pos = index
                break
            escaped = False
        if pos < 0:
            return "", None
        reply_context = raw[len("[Replying to:") : pos + 2].strip()
        raw = raw[pos + len(marker) :].strip()

    voice_match = re.match(
        r'^\[The user sent (?:a voice|an audio) message~ Here\'s what they said: "',
        raw,
    )
    if voice_match:
        marker = '"]\n\n'
        boundary = raw.find(marker, voice_match.end())
        if boundary < 0:
            if not raw.endswith('"]'):
                return "", reply_context
            transcript = raw[voice_match.end() : -2]
            suffix = ""
        else:
            transcript = raw[voice_match.end() : boundary]
            suffix = raw[boundary + len(marker) :].strip()
            suffix = _LEADING_TAG_RE.sub("", suffix, count=1).strip()
            suffix = _TRAILING_TAG_RE.sub("", suffix).strip()
        transcript = transcript.replace(r'\"', '"').strip()
        if re.fullmatch(SENDER_TAG, suffix):
            suffix = ""
        authored_parts = [part for part in (transcript, suffix) if part]
        if not authored_parts:
            return "[non-text attachment]", reply_context
        return "\n\n".join(authored_parts), reply_context

    # Machine-generated image descriptions are context, never owner-authored
    # evidence. There is no durable historical boundary after these captions.
    if re.search(r"\[The user sent (?:an image|images|multiple images)", raw):
        return "", reply_context

    if raw.startswith("[The user sent"):
        if "[Content of " in raw:
            return "", reply_context
        # Non-inlined attachment wrappers are one generated header line followed
        # by an explicit sender-tagged instruction. Anything else is ambiguous.
        boundary = raw.find("]\n\n")
        if boundary < 0:
            return "", reply_context
        suffix = raw[boundary + 3 :].strip()
        if not _LEADING_TAG_RE.match(suffix):
            return "", reply_context
        raw = _LEADING_TAG_RE.sub("", suffix, count=1).strip()
        if not raw:
            return "[non-text attachment]", reply_context

    if had_reply_wrapper:
        raw = _TRAILING_TAG_RE.sub("", raw).strip()
        if raw.startswith('"') and raw.endswith('"]'):
            raw = raw[1:-2].strip()
        elif len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1].strip()

    # A leading sender tag belongs to Hermes transport. Later bracketed lines are user
    # content and must not truncate the message.
    raw = _LEADING_TAG_RE.sub("", raw, count=1).strip()
    raw = re.sub(
        r"(?m)^\[(?:Image attached at|Replied-to image)[^\]]*\]\s*$",
        "[image attachment]",
        raw,
    ).strip()
    # A trailing bare sender tag is transport residue after an appended runtime
    # note; remove it so the note itself can be recognized and stripped.
    # Repeat: transport can append multiple note+tag blocks after the payload.
    while True:
        stripped = _TRAILING_TAG_RE.sub("", raw).strip()
        stripped = _strip_trailing_runtime_notes(stripped).strip()
        if stripped == raw:
            break
        raw = stripped
    return (raw or "[non-text attachment]"), reply_context


def not_injected_sql(db: sqlite3.Connection, alias: str = "m") -> str:
    """SQL clause excluding injected display kinds, when this state.db records them."""
    columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    if "display_kind" not in columns:
        return ""
    kinds = ", ".join(f"'{k}'" for k in INJECTED_DISPLAY_KINDS)
    return f" AND COALESCE({alias}.display_kind, '') NOT IN ({kinds})"


def injected_sql(db: sqlite3.Connection, alias: str = "m") -> str | None:
    """SQL clause selecting only injected display kinds; None when state.db does not record them."""
    columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    if "display_kind" not in columns:
        return None
    kinds = ", ".join(f"'{k}'" for k in INJECTED_DISPLAY_KINDS)
    return f" AND COALESCE({alias}.display_kind, '') IN ({kinds})"


def _user_message(db: sqlite3.Connection, session_id: str, message_id: int):
    """(content, timestamp, source) of one primary user message, or None if not eligible."""
    return db.execute(
        "SELECT m.content, m.timestamp, s.source FROM messages m JOIN sessions s ON s.id = m.session_id"
        " WHERE m.id = ? AND m.session_id = ? AND m.role = 'user'"
        " AND (m.active = 1 OR m.compacted = 1)" + not_injected_sql(db),
        (message_id, session_id)).fetchone()


def authored_text(state_db: str | Path, session_id: str, message_id: int) -> str | None:
    """owner-authored payload of one primary user message, or None if not eligible."""
    db = sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)
    try:
        row = _user_message(db, session_id, message_id)
    finally:
        db.close()
    return None if row is None else _authored(row[0], str(row[2]))


def _authored(content: str | None, source: str) -> str | None:
    """The owner-authored payload of a user message's `content` from a session of `source`: the owner's own text,
    the turn a compaction carrier holds, as listed and quoted."""
    try:
        text = _live_turn(_transport_text(_clean_text(content)))
        if _synthetic_reason(text, source) is not None:
            return None
        authored, _ = _authored_payload(text)
    except ValueError:
        return None
    if not authored or authored in ("[non-text attachment]",):
        return None
    return authored


class StateDbVerifier:
    """Verify `hermes:<session_id>:<message_id>` + quote against owner-authored text."""

    def __init__(self, state_db: str | Path):
        self.state_db = Path(state_db)

    def __call__(self, locator: str, quote: str) -> bool:
        match = LOCATOR_RE.fullmatch(locator or "")
        normalized = _normalize_quote(quote or "")
        if match is None or not MIN_QUOTE_CHARS <= len(normalized) <= MAX_QUOTE_CHARS:
            return False
        try:
            authored = authored_text(self.state_db, match["session"], int(match["message"]))
        except sqlite3.Error:
            return False
        return authored is not None and normalized in _normalize_quote(authored)


def message_time(state_db: str | Path, locator: str) -> str | None:
    """When the message at `hermes:<session>:<message>` was written (UTC ISO time), or None."""
    match = LOCATOR_RE.fullmatch(locator or "")
    if match is None:
        return None
    try:  # a missing state.db is no message either
        db = sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)
        try:
            row = db.execute("SELECT timestamp FROM messages WHERE id = ? AND session_id = ?",
                             (int(match["message"]), match["session"])).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    return _utc(row[0]) if row and row[0] else None


def _key(db: sqlite3.Connection, session_id: str, message_id: int) -> tuple[float, str] | None:
    """A message's identity: (timestamp, owner-authored text), which Hermes keeps when it compacts or carries a
    message into another row. Read even from a row Hermes hid: identity grants no authority."""
    row = db.execute("SELECT m.content, s.source, m.timestamp FROM messages m JOIN sessions s ON s.id = m.session_id"
                     " WHERE m.id = ? AND m.session_id = ? AND m.role = 'user'" + not_injected_sql(db),
                     (message_id, session_id)).fetchone()
    text = row and _authored(row[0], str(row[1]))
    return (row[2], text) if text else None


def message_copies(state_db: str | Path, locator: str) -> list[str]:
    """The locators of every row holding the message at `locator` (its `_key`: a compaction kept or carried it,
    hidden rows included), `locator` first; [locator] for anything else (a note, a tap, no owner's message)."""
    match = LOCATOR_RE.fullmatch(locator or "")
    if match is None:
        return [locator]
    try:
        db = sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)
        try:
            key = _key(db, match["session"], int(match["message"]))
            rows = db.execute(  # sessions first: SQLite reaches messages through a (session_id, timestamp) index
                "SELECT m.id, m.session_id, m.content, s.source FROM sessions s CROSS JOIN messages m"
                " ON m.session_id = s.id WHERE m.role = 'user' AND m.timestamp = ?" + not_injected_sql(db),
                key[:1]).fetchall() if key else []
        finally:
            db.close()
    except sqlite3.Error:
        return [locator]
    return [locator, *(f"hermes:{sid}:{mid}" for mid, sid, content, source in rows
                       if f"hermes:{sid}:{mid}" != locator and _authored(content, str(source)) == key[1])]


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


MAX_LISTED_CHARS = 4000  # text per listed message


def _user_rows(db: sqlite3.Connection, bounds: str, params: tuple, tail: str = "", tail_params: tuple = ()):
    """(id, session_id, timestamp, source) of the user rows within `bounds`, by (timestamp, id), without their text:
    sessions first, so SQLite reaches messages through a (session_id, timestamp) index and sorts only these columns."""
    return db.execute(
        "SELECT m.id, m.session_id, m.timestamp, s.source FROM sessions s CROSS JOIN messages m ON m.session_id = s.id"
        " WHERE m.role = 'user' AND (m.active = 1 OR m.compacted = 1) AND " + bounds + not_injected_sql(db)
        + " ORDER BY m.timestamp, m.id" + tail, params + tail_params)


def owner_messages(state_db: str | Path, since: float, until: float, *, limit: int, offset: int = 0) -> dict:
    """The owner's messages written in [since, until) (epoch seconds), oldest first, a page at a time.

    {messages: [{locator, timestamp, text}], next_offset}: what `authored_text` accepts (a user turn of a
    primary chat, never injected, synthetic or runtime text), each with its authored payload, so a locator
    with a quote from its text verifies. Short messages count. A message is listed once: the rows of one `_key`
    (a compaction kept or carried it) by the lowest id among the visible ones. The same words sent at another
    time are another message. Credentials are redacted as `episode_search` does (a quote copied from
    redacted text does not verify). Text over MAX_LISTED_CHARS is cut (`truncated`; `owner_message` reads it
    whole). `offset` is a position in the range's user rows, not a count of messages: pass `next_offset`
    back for the next page; it is None when no more remain.
    """
    db = sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)
    try:
        listed, next_offset = [], None
        rows = _user_rows(db, "m.timestamp >= ? AND m.timestamp < ?", (since, until), " LIMIT -1 OFFSET ?", (offset,))
        for position, (message_id, session_id, ts, source) in enumerate(rows, offset):
            locator = f"hermes:{session_id}:{message_id}"  # the text is read only for the rows a page walks
            text = _authored(db.execute("SELECT content FROM messages WHERE id = ?", (message_id,)).fetchone()[0],
                             str(source)) if LOCATOR_RE.fullmatch(locator) else None
            if text is None or any(  # an earlier visible row holds this message: it is the one listed
                    LOCATOR_RE.fullmatch(f"hermes:{sid}:{mid}") and _key(db, sid, mid) == (ts, text) for mid, sid, _, _
                    in _user_rows(db, "m.timestamp = ? AND m.id < ?", (ts, message_id)).fetchall()):
                continue
            if len(listed) == limit:  # one more message exists past this page
                next_offset = position
                break
            text = redact(text)[0]
            listed.append({"locator": locator, "timestamp": _utc(ts), "text": text[:MAX_LISTED_CHARS]}
                          | ({"truncated": True} if len(text) > MAX_LISTED_CHARS else {}))
    finally:
        db.close()
    return {"messages": listed, "next_offset": next_offset}


def owner_message(state_db: str | Path, locator: str) -> dict | None:
    """The owner's message at `locator` as `owner_messages` lists it, but whole (never cut), or None when it is
    not one: a long message (a voice-note transcript) is read in full this way."""
    match = LOCATOR_RE.fullmatch(locator or "")
    if match is None:
        return None
    db = sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)
    try:
        row = _user_message(db, match["session"], int(match["message"]))
    finally:
        db.close()
    text = row and _authored(row[0], str(row[2]))
    if not text:
        return None
    return {"locator": locator, "timestamp": _utc(row[1]), "text": redact(text)[0], "truncated": False}


def find_authored(state_db: str | Path, session_id: str, quote: str, scan: int = 200) -> str | None:
    """Locator of the newest owner-authored message in `session_id` that contains `quote`.

    Lets a caller that knows only its session (a Hermes tool call) cite the owner's words;
    the returned locator passes `StateDbVerifier` by construction. Scans the newest
    `scan` user messages of that session only.
    """
    normalized = _normalize_quote(quote or "")
    if not session_id or not MIN_QUOTE_CHARS <= len(normalized) <= MAX_QUOTE_CHARS:
        return None
    db = sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)
    try:
        ids = [r[0] for r in db.execute(
            "SELECT id FROM messages WHERE session_id = ? AND role = 'user'"
            " AND (active = 1 OR compacted = 1) ORDER BY id DESC LIMIT ?", (session_id, scan))]
    except sqlite3.Error:
        return None
    finally:
        db.close()
    for message_id in ids:
        locator = f"hermes:{session_id}:{message_id}"
        if LOCATOR_RE.fullmatch(locator) and StateDbVerifier(state_db)(locator, quote):
            return locator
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


# A chat's sessions, each up to where the next was split from it.
_CHAT_SQL = ("WITH RECURSIVE chat(id, split) AS (SELECT ?, 9223372036854775807 UNION SELECT s.parent_session_id,"
             " (SELECT min(id) FROM messages WHERE session_id = s.id) FROM chat JOIN sessions s ON s.id = chat.id)")


def _as_sent(db: sqlite3.Connection, session_id: str):
    """A chat's user and assistant messages as first written, newest first: (locator, role, content, source, injected,
    calls tools, uid). Each comes from its first row, so no copy a compaction makes is read, whatever text, time or place it
    has: Hermes gives a message one `message_uid` and keeps it in every copy (agent/message_metadata.py), or, before
    that column, only its time. The chat goes on from the session before it (a split, a /branch, a /new), up to there."""
    columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    uid = "m.message_uid" if "message_uid" in columns else "NULL"
    tools = "coalesce(trim(m.tool_calls), '') NOT IN ('', '[]', 'null')" if "tool_calls" in columns else "0"
    first = db.execute(
        f"{_CHAT_SQL} SELECT min(m.id) FROM chat JOIN messages m ON m.session_id = chat.id AND m.id < chat.split"
        f" WHERE m.role IN ('user', 'assistant') GROUP BY m.role, coalesce({uid}, m.timestamp) ORDER BY 1 DESC",
        (session_id,)).fetchall()
    for (message_id,) in first:
        row = db.execute(f"SELECT m.session_id, m.role, m.content, s.source, NOT (1{not_injected_sql(db)}), {tools},"
                         f" {uid} FROM messages m JOIN sessions s ON s.id = m.session_id WHERE m.id = ?",
                         (message_id,)).fetchone()
        if row:
            yield f"hermes:{row[0]}:{message_id}", row[1], _clean_text(row[2]), str(row[3]), *row[4:]


def _compaction_row(content: str) -> bool:
    """Whether a compaction wrote the whole row: no message of the chat."""
    return content.startswith(_COMPACTION_ROWS) or content.startswith(_SUMMARY_PREFIXES) and not _live_turn(content)


def _shown(db: sqlite3.Connection, session_id: str, locator: str, turn: str, uid: str | None) -> bool:
    """Whether the chat still shows a message (`_as_sent`): Hermes's /undo hides the newest row that holds it or was joined
    with it, never the originals a compaction archived. Without uids a visible row of `session_id` from it on must hold
    its words, and so must every one of its time."""
    row = int(locator.rsplit(":", 1)[1])
    if uid:
        return bool(db.execute(
            f"{_CHAT_SQL} SELECT m.active = 1 OR m.compacted = 1 FROM chat JOIN messages m ON m.session_id = chat.id"
            " WHERE m.id >= ? AND m.id < chat.split AND m.role = 'user'"
            " AND (m.message_uid = ? OR instr(m.absorbed_message_uids, ?)) ORDER BY m.id DESC LIMIT 1",
            (session_id, row, uid, uid)).fetchone()[0])
    rows = [(_transport_text(turn) in _transport_text(_clean_text(content)), copy) for content, copy in db.execute(
        "SELECT content, timestamp = (SELECT timestamp FROM messages WHERE id = ?) FROM messages"
        " WHERE session_id = ? AND id >= ? AND role = 'user' AND (active = 1 OR compacted = 1)", (row, session_id, row))]
    return any(holds for holds, _ in rows) and all(holds for holds, copy in rows if copy)


def _turn_message(state_db: str | Path, session_id: str) -> tuple[str, str] | None:
    """(locator, owner-authored text) of the message that opened the session's current turn, as it was sent, or None:
    the newest message (`_as_sent`) must be the owner's, with no completed reply after it. A compaction's own rows are
    no message; a first row a compaction wrote on (an older Hermes gave the copy a new time) approves nothing. One
    the owner took back (/undo hides its rows) approves nothing, nor, without uids, one sent in the same second as another."""
    try:
        with closing(sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)) as db:
            for locator, role, content, source, injected, tools, uid in _as_sent(db, session_id):
                if _compaction_row(content) or role == "assistant" and (tools or not content):
                    continue  # a row with tool calls is the turn at work
                turn = _live_turn(content)
                text = None if role == "assistant" or injected or not uid and turn != content else _authored(content, source)
                shown = text and _shown(db, session_id, locator, turn, uid)
                return (locator, text) if shown and LOCATOR_RE.fullmatch(locator) else None
    except (sqlite3.Error, ValueError):  # ValueError: a row whose parts cannot be read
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
    The claim-quote rules (`StateDbVerifier`, `find_authored`) are separate.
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
    """The owner's messages sent right before the one at `locator` in the same chat (`_as_sent`), newest first: those they
    took back, then the newest the chat still shows. Each by its first copy's locator, which decisions are recorded
    under: Hermes's /branch copies a chat's rows under new uids."""
    match, found = LOCATOR_RE.fullmatch(locator or ""), []
    if match is None:
        return found
    try:
        with closing(sqlite3.connect(f"file:{Path(state_db).resolve()}?mode=ro", uri=True)) as db:
            for sent, role, content, source, injected, _, uid in _as_sent(db, match["session"]):
                if (role == "user" and int(sent.rsplit(":", 1)[1]) < int(match["message"])
                        and not injected and _authored(content, source)):
                    found.append(min(message_copies(state_db, sent), key=lambda copy: int(copy.rsplit(":", 1)[1])))
                    if _shown(db, match["session"] if uid else sent.split(":")[1], sent, _live_turn(content), uid):
                        break
    except (sqlite3.Error, ValueError):
        return []
    return found
