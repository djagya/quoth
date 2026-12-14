"""Mutable core-memory ledger: typed claims, write-time reconcile, review, expiry, health.

The ledger lives in its own SQLite file beside the immutable evidence snapshot and
never touches it. Every claim records where its content comes from (`origin`): the
owner's own words (`owner_statement`, quote-verified against Hermes state.db), the
owner's notes (`owner_note`), the assistant's inference (`assistant_proposal`) or text
imported from the assistant's built-in memory files (`imported`). Nothing is deleted:
supersede, expire or forget.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Callable, Iterable

SCHEMA = "quoth-ledger/1"
KINDS = ("identity", "preference", "consent", "correction", "environment", "person", "taste",
         "project_state", "episode", "pointer")
ORIGINS = ("owner_statement", "owner_note", "assistant_proposal", "imported")
AUTHORITY = {"owner_statement": "owner", "owner_note": "owner", "assistant_proposal": "assistant",
             "imported": "imported"}
MAX_CLAIM_CHARS = 600
SIMILAR_MIN = 0.35
_MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_WORD = re.compile(r"\w+", re.UNICODE)

Verifier = Callable[[str, str], bool]


class LedgerRejected(ValueError):
    """A proposal or review action that the ledger refuses; `code` is stable."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _fmt(moment: datetime) -> str:
    # Same shape as SQLite's strftime('%Y-%m-%dT%H:%M:%fZ'): millisecond precision, UTC.
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _now() -> str:
    return _fmt(datetime.now(UTC))


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def normalize(text: str) -> str:
    folded = unicodedata.normalize("NFC", text).casefold()
    return re.sub(r"[\s.!?;:,]+$", "", re.sub(r"\s+", " ", folded)).strip()


def _tokens(text: str) -> set[str]:
    return set(_WORD.findall(unicodedata.normalize("NFC", text).casefold()))


def similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


# ---------------------------------------------------------------- connection

def _migrations() -> list[tuple[int, str, str]]:
    out = []
    for entry in files("quoth.ledger.migrations").iterdir():
        m = _MIGRATION_RE.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.name, entry.read_text("utf-8")))
    out.sort()
    if [v for v, _, _ in out] != list(range(1, len(out) + 1)):
        raise RuntimeError("ledger migration numbering must be contiguous from 0001")
    return out


def open_ledger(path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the mutable ledger and apply pending ledger migrations."""
    p = Path(path)
    if str(p) != ":memory:":
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("CREATE TABLE IF NOT EXISTS ledger_migrations (version INTEGER PRIMARY KEY,"
                 " name TEXT NOT NULL, applied_at TEXT NOT NULL"
                 " DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))")
    applied = {r[0]: r[1] for r in conn.execute("SELECT version, name FROM ledger_migrations")}
    if set(applied) - {v for v, _, _ in _migrations()}:
        conn.close()
        raise RuntimeError("ledger is newer than this code")
    # Foreign keys stay off while migrations run: a table rebuild drops and renames a table
    # that others reference (SQLite's documented procedure). Each migration checks them
    # before it commits.
    conn.execute("PRAGMA foreign_keys = OFF")
    for version, name, sql in _migrations():
        if version in applied:
            if applied[version] != name:
                conn.close()
                raise RuntimeError(f"ledger migration {version} name mismatch")
            continue
        with _tx(conn):
            for statement in _statements(sql):
                conn.execute(statement)
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError(f"ledger migration {version} breaks a foreign key")
            conn.execute("INSERT INTO ledger_migrations(version, name) VALUES (?, ?)", (version, name))
    # Subjects follow `supersedes` links both ways and the changed-claim checks look up the claims that
    # replaced one; without these a scan runs per row.
    conn.execute("CREATE INDEX IF NOT EXISTS claims_supersedes ON claims(supersedes)")
    conn.execute("CREATE INDEX IF NOT EXISTS claims_superseded_by ON claims(superseded_by)")
    _upgrade(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Claims 0.19 accepted: its `_accept` set valid_from to the instant of the accept event it wrote beside it,
# and nothing else wrote valid_from.
_DATED_BY_ACCEPTANCE = ("SELECT * FROM claims c WHERE EXISTS (SELECT 1 FROM ledger_events e WHERE e.claim_id = c.id"
                        " AND e.action IN ('accepted', 'auto_accepted') AND e.at = c.valid_from)")


def _upgrade(conn) -> None:
    """Once per ledger, marked in SQLite's user_version: date the claims 0.19 dated by their acceptance by when
    the owner said them (when their first wording was proposed; an edit carries its original's date, as `edit`
    does), so a date a caller gave later is never taken for an acceptance instant; file the values of each
    instant in the order they stood, the current one last (`day_place`); then settle each subject redated so
    the current and past values follow statement order."""
    if conn.execute("PRAGMA user_version").fetchone()[0]:
        return
    with _tx(conn):
        if conn.execute("PRAGMA user_version").fetchone()[0]:
            return  # another process upgraded it while this one waited for the write lock
        redated = []
        for row in conn.execute(_DATED_BY_ACCEPTANCE).fetchall():
            first = row
            while first["proposer"] == "review_edit" and first["supersedes"] is not None:
                first = conn.execute("SELECT * FROM claims WHERE id = ?", (first["supersedes"],)).fetchone()
            conn.execute("UPDATE claims SET valid_from = ? WHERE id = ?", (first["recorded_at"], row["id"]))
            redated.append(row["id"])
        accepted = conn.execute(f"SELECT *, {_FORGOTTEN} AS forgotten FROM claims WHERE review_status = 'accepted'").fetchall()
        values, by_id = _values(accepted)[0], {r["id"]: r for r in accepted}
        stood = sorted(values, key=lambda v: (v[2]["superseded_by"] is None and v[2]["valid_to"] is None, v[0], v[1]))
        for place, (_, _, row) in enumerate(stood):
            while row is not None:  # each wording of the value: an undone edit leaves the one before it
                conn.execute("UPDATE claims SET day_place = ? WHERE id = ?", (place, row["id"]))
                row = by_id.get(row["supersedes"]) if row["proposer"] == "review_edit" else None
        settled = set()
        for claim_id in redated:  # dates changed: settle each subject touched once
            if claim_id not in settled:
                settled.update(r["id"] for r in _subject(conn, claim_id))
                _settle(conn, claim_id, "upgrade", _now())
        conn.execute("PRAGMA user_version = 1")


def _statements(sql: str) -> Iterable[str]:
    buf = ""
    for line in sql.splitlines(keepends=True):
        if line.lstrip().startswith("--") and not buf.strip():
            continue
        buf += line
        if sqlite3.complete_statement(buf):
            yield buf
            buf = ""
    if buf.strip():
        raise RuntimeError("incomplete ledger migration statement")


@contextmanager
def _tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _event(conn, claim_id, action, actor, now, **detail):
    conn.execute("INSERT INTO ledger_events(claim_id, action, actor, at, detail) VALUES (?,?,?,?,?)",
                 (claim_id, action, actor, now,
                  json.dumps(detail, ensure_ascii=False, sort_keys=True) if detail else None))


def get(conn: sqlite3.Connection, claim_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    return _view(row) if row else None


def _view(row: sqlite3.Row) -> dict:
    d = {k: row[k] for k in row.keys()}
    d["authority"] = AUTHORITY[d["origin"]]
    d["current"] = (d["review_status"] in ("pending", "accepted")
                    and d["valid_to"] is None and d["superseded_by"] is None)
    return d


_CURRENT = ("review_status IN ('pending', 'accepted') AND valid_to IS NULL"
            " AND superseded_by IS NULL")


def _current(conn) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM claims WHERE {_CURRENT} ORDER BY id").fetchall()


# ---------------------------------------------------------------- proposals

def propose(conn: sqlite3.Connection, *, text: str, kind: str, origin: str, proposer: str,
            reason: str | None = None, evidence_quote: str | None = None,
            evidence_locator: str | None = None, confidence: float | None = None,
            subject_key: str | None = None, supersedes: int | None = None,
            scope: str = "general", verifier: Verifier | None = None,
            valid_from: str | None = None, auto: bool = False, now: str | None = None,
            restate: bool = True) -> dict:
    """Record a claim after write-time reconcile: pending, or with `auto` accepted at once, unreviewed.

    `valid_from` is when the fact became true (a date or an ISO time; default: when it was
    proposed, the time the words were recorded). The claim joins a subject: its `subject_key`, or with `supersedes` the subject
    of that claim. Which accepted value of a subject is current, and which are past, follows
    from their dates (`_settle`): an older-dated claim never replaces a newer one, unless it names it in `supersedes`.

    `auto` needs the owner's verified words: an `owner_statement`, or an `owner_note` whose quote
    `verifier` finds in that note (an `owner_note` with a quote is verified with `auto` or when a `verifier` is given). An auto-added
    claim is served by recall at once and enters the core only after the owner's review
    (`accept`); the owner's `reject` drops it. It stays pending, with `auto_refused`, when it or
    its subject's current value is `consent` ("consent_needs_review"), or as `_identity` finds
    ("has_history", "same_source"), when its subject's current value has the same date and time
    ("same_date": a tie is never settled by which arrived first; a date-only value ties its whole day), or when it names in `supersedes`
    a claim dated after it ("dated_before_named": the owner confirms such a correction).

    Returns {decision, claim, closest, auto_accepted}. decision is one of
    add | noop_duplicate | replace_pending | supersede_proposed. A `noop_duplicate` repeats a live claim: its
    words, or its quote of the same source with its kind in any words (`_identity`); `closest` names it. One the
    owner's verified words date earlier than the claim it repeats carries `restated`, that date (`_restate`).
    """
    now = now or _now()
    text = (text or "").strip()
    if not text or len(text) > MAX_CLAIM_CHARS:
        raise LedgerRejected("text_length")
    if kind not in KINDS and not (kind == "unclassified" and origin == "imported"):
        raise LedgerRejected("unknown_kind")
    if origin not in ORIGINS:
        raise LedgerRejected("unknown_origin")
    if not proposer:
        raise LedgerRejected("proposer_required")
    if confidence is not None and not 0 <= confidence <= 1:
        raise LedgerRejected("confidence_range")
    valid_from = _valid_from(valid_from, now)
    verified = 0
    if origin == "owner_statement" or (origin == "owner_note" and (auto or evidence_quote and verifier)):
        if not evidence_quote or not evidence_locator:
            raise LedgerRejected("quote_required")
        if verifier is None or not verifier(evidence_locator, evidence_quote):
            raise LedgerRejected("quote_not_verified")
        verified = 1
    elif origin == "owner_note" and not evidence_locator:
        raise LedgerRejected("locator_required")
    elif auto:
        raise LedgerRejected("auto_needs_owner_words")  # inferences and imports always wait
    with _tx(conn):
        same, refused = _identity(conn, normalize(text), evidence_locator, valid_from, subject_key, supersedes,
                                  evidence_quote if verified else None, kind)
        if same is not None:  # a restatement takes what an auto-add takes: verified words without a history
            restated = _restate(conn, same, valid_from or now, evidence_locator, proposer, now, origin,
                                restate and verified and refused is None)
            return {"decision": "noop_duplicate", "claim": _view(same), "closest": [_near(same, text)],
                    "auto_accepted": False, **restated}
        current = _current(conn)
        if supersedes is not None:
            target = conn.execute(f"SELECT * FROM claims WHERE id = ? AND {_CURRENT}", (supersedes,)).fetchone()
            if target is None:
                raise LedgerRejected("supersedes_not_current")
            subject_key = subject_key or target["subject_key"]  # it joins its target's subject either way
        # Latest-wins collapse: older pending proposals for the key expire; a newer one stays. A pending
        # correction (it names what it replaces) expires only for one naming the same claim, and a
        # proposal that itself waits as a second value from its source expires nothing.
        replaced_pending = [r["id"] for r in current if subject_key and r["subject_key"] == subject_key
                            and r["review_status"] == "pending" and refused != "same_source"
                            and r["supersedes"] in (None, supersedes)
                            and (valid_from or now) >= (r["valid_from"] or r["recorded_at"])]
        cur = conn.execute(
            "INSERT INTO claims(text, kind, origin, proposer, subject_key, reason, evidence_quote,"
            " evidence_locator, quote_verified, confidence, scope, supersedes, valid_from, recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (text, kind, origin, proposer, subject_key, reason, evidence_quote, evidence_locator,
             verified, confidence, scope, supersedes, valid_from, now))
        claim_id = cur.lastrowid
        standing = [r for r in _subject(conn, claim_id) if r["review_status"] == "accepted"
                    and r["valid_to"] is None and r["superseded_by"] is None]
        decision = ("supersede_proposed" if standing or supersedes is not None
                    else "replace_pending" if replaced_pending else "add")
        if kind == "consent" or any(r["kind"] == "consent" for r in standing):
            refused = "consent_needs_review"  # consent and boundaries are the owner's call, always reviewed
        elif refused is None and any(r["id"] != supersedes and _tie(r["valid_from"], valid_from or now) for r in standing):
            refused = "same_date"  # two values at one instant (or a date-only one on a day): the owner's call
        elif refused is None and supersedes is not None and (
                (valid_from or now) < (target["valid_from"] or target["recorded_at"])):
            refused = "dated_before_named"  # it replaces a value dated after it: the owner confirms the correction
        refused, auto = (refused, refused is None) if auto else (None, False)
        _event(conn, claim_id, "proposed", proposer, now, origin=origin, kind=kind, decision=decision)
        for old in replaced_pending:
            conn.execute("UPDATE claims SET review_status = 'expired', superseded_at = ?,"
                         " superseded_by = ? WHERE id = ?", (now, claim_id, old))
            _event(conn, old, "expired_latest_wins", proposer, now, by=claim_id)
            # Not the owner's decision: copies dropped in its favour return to review.
            _restore_duplicates_of(conn, old, proposer, now, None)
        closest = sorted((_near(r, text) for r in current if r["id"] not in replaced_pending),
                         key=lambda c: (-c["similarity"], c["id"]))
        closest = [c for c in closest if c["similarity"] >= SIMILAR_MIN][:3]
        if auto:
            _accept(conn, claim_id, "auto", now, None, auto=True)
    return {"decision": decision, "claim": get(conn, claim_id), "closest": closest,
            "auto_accepted": bool(auto), **({"auto_refused": refused} if refused else {})}


def _near(row, text) -> dict:
    """A claim as a proposal's reply lists it among the `closest`."""
    return {"id": row["id"], "text": row["text"], "kind": row["kind"], "review_status": row["review_status"],
            "authority": AUTHORITY[row["origin"]], "similarity": round(similarity(text, row["text"]), 3)}


def parse_time(value: str) -> datetime:
    """A date or an ISO time, UTC unless it says otherwise; ValueError when it is neither."""
    moment = _parse(str(value).strip())
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _valid_from(value: str | None, now: str) -> str | None:
    """`value` (see `parse_time`) as a ledger time; at most a day ahead of `now`."""
    if value is None or not str(value).strip():
        return None
    try:
        moment = parse_time(value)
    except ValueError:
        raise LedgerRejected("valid_from_invalid") from None
    if moment > _parse(now) + timedelta(days=1):  # a day of slack for the owner's time zone
        raise LedgerRejected("valid_from_future")
    return _fmt(moment)


# ---------------------------------------------------------------- subjects

# A claim the owner forgot: it ended without a newer value (forgetting keeps its place in the
# subject's order, so nothing older comes back). `forget_reason` also marks it once superseded.
_FORGOTTEN = "(forget_reason IS NOT NULL OR (valid_to IS NOT NULL AND superseded_by IS NULL))"
# An accepted claim the owner changed since: forgot it, or reworded it (an accepted edit).
_CHANGED = (f"({_FORGOTTEN} OR EXISTS (SELECT 1 FROM claims e WHERE e.supersedes = claims.id"
            " AND e.proposer = 'review_edit' AND e.review_status = 'accepted'))")
# The claims that join others into a subject: accepted and not forgotten (past values and old
# wordings too), or a pending wording the owner's accepted edit replaced. A pending claim waits for
# the owner, and a rejected, expired or forgotten one joins nothing: its link has no effect.
_STANDING = (f"SELECT id FROM claims WHERE review_status = 'accepted' AND NOT {_FORGOTTEN}"
             " OR EXISTS (SELECT 1 FROM claims e WHERE e.supersedes = claims.id"
             " AND e.proposer = 'review_edit' AND e.review_status = 'accepted')")
# The claims of one subject: linked by `supersedes` (an edit, an explicit replacement) or sharing
# a `subject_key`, through claims that stand. The claim asked about always follows its own links
# (a proposal finds the subject it would join).
_SUBJECT = (f"WITH RECURSIVE standing(id) AS ({_STANDING}), subject(id) AS (SELECT ?1 UNION SELECT c.id"
            " FROM subject JOIN claims s ON s.id = subject.id AND (s.id = ?1 OR s.id IN standing)"
            " JOIN claims c ON c.id = s.supersedes OR c.supersedes = s.id OR c.subject_key = s.subject_key)"
            f" SELECT claims.*, {_FORGOTTEN} AS forgotten FROM claims JOIN subject USING (id)")
# Where `_settle` starts: the claim if it stands, and each standing claim it links to directly
# (a claim that left memory joins nothing now: each subject it joined settles on its own).
_SETTLE_FROM = (f"WITH standing(id) AS ({_STANDING}) SELECT c.id FROM claims s JOIN claims c ON c.id = s.id"
                " OR c.id = s.supersedes OR c.supersedes = s.id OR c.subject_key = s.subject_key"
                " WHERE s.id = ? AND c.id IN standing ORDER BY c.id <> s.id, c.id")


def _subject(conn, claim_id) -> list[sqlite3.Row]:
    return conn.execute(_SUBJECT + " ORDER BY coalesce(valid_from, recorded_at), id", (claim_id,)).fetchall()


def subject(conn, claim_id: int) -> list[dict]:
    """Every claim of `claim_id`'s subject, any status, in date order (read-only)."""
    return [_view(r) for r in _subject(conn, claim_id)]


def _day(moment: str | None) -> str:
    """The day of a ledger time: a re-run of a day's source may state its time or only its date."""
    return (moment or "")[:10]


def _tie(a: str | None, b: str) -> bool:
    """Two ledger times that cannot be told apart: one instant, or one day when either is only a date
    (stored as that day's midnight, so a chat message at 00:30 would otherwise beat its day's note)."""
    return a == b or (_day(a) == _day(b) and "00:00:00.000Z" in (a[11:], b[11:]))


def _values(rows) -> tuple[list[tuple[str, int, sqlite3.Row]], dict[int, sqlite3.Row]]:
    """(values, rewordings) of a subject's claims `rows`.

    A value is an accepted claim no accepted edit rewords: (start, first wording's id, the
    claim), oldest first; `start` is when its first wording became true. `rewordings` maps
    each reworded claim to the edit that rewords it. Values are ordered by the instant they start,
    then by their place among that instant's values (`day_place` of their wording, filed once at the
    accept: `_place`). A value that a standing value (accepted, not forgotten) names in `supersedes`
    (any wording of it) goes just before the value that names it when that one sorts at or before its
    start (a correction dated before what it names); otherwise it sorts by its own date, so a value
    with no link dated between the two lands between them.
    """
    by_id = {r["id"]: r for r in rows}
    accepted = {i: r for i, r in by_id.items() if r["review_status"] == "accepted"}
    rewordings = {r["supersedes"]: r for r in accepted.values()
                  if r["proposer"] == "review_edit" and r["supersedes"] in accepted}
    values, value_of, root = {}, {}, {}
    for i, row in accepted.items():
        if i not in rewordings:
            wordings, w = [], row
            while w is not None:  # back through the owner's edits, a pending wording an edit reworded too
                wordings.append(w)
                w = by_id.get(w["supersedes"]) if w["proposer"] == "review_edit" else None
            first = row
            while first["proposer"] == "review_edit" and first["supersedes"] in accepted:
                first = accepted[first["supersedes"]]
            values[first["id"]] = (first["valid_from"] or "", first["id"], row)
            root[first["id"]] = wordings[-1]
            value_of.update((w["id"], first["id"]) for w in wordings)
    replaced_by = {}  # value -> the standing value that names it
    for i in sorted(values):
        named = root[i]["supersedes"] if root[i]["proposer"] != "review_edit" else None
        if named in value_of and not values[i][2]["forgotten"]:
            replaced_by.setdefault(value_of[named], i)

    keys = {}  # value -> (start, place, the value it sorts beside, -hops before that one)

    def order(i):
        path = [i]  # replacers first: one that is itself placed before its own replacer takes its value along
        while path[-1] not in keys and path[-1] in replaced_by:
            path.append(replaced_by[path[-1]])
        for j in reversed(path):
            own, by = (values[j][0], values[j][2]["day_place"] or 0, j, 0), keys.get(replaced_by.get(j))
            keys.setdefault(j, (*by[:3], by[3] - 1) if by and by[0] <= own[0] else own)
        return keys[i]

    return sorted(values.values(), key=lambda v: (*order(v[1]), v[0], v[2]["day_place"] or 0, v[1])), rewordings


def _place(conn, claim_id) -> None:
    """File the value `claim_id` starts among its subject's values of the same instant (two values
    dated the same day, for one), once, as it is accepted: a tie is the owner's call, never arrival's.
    It goes last (the newest of the instant) when it names one of them in `supersedes` (through the
    pending wording an edit reworded), is dated when it was recorded (no date stated: the clock says
    it is the newest) or the instant's last value was forgotten; else first, under the value that
    stands. A rewording takes its value's place: each wording keeps it, so the value keeps it
    whichever wording a subject still holds."""
    rows = _subject(conn, claim_id)
    values = _values(rows)[0]
    by_id = {r["id"]: r for r in rows}
    me = by_id[claim_id]
    if me["day_place"] is not None:
        return  # filed before (accepted again after an undo): the value keeps its place
    if me["proposer"] == "review_edit" and by_id[me["supersedes"]]["day_place"] is not None:
        conn.execute("UPDATE claims SET day_place = ? WHERE id = ?", (by_id[me["supersedes"]]["day_place"], claim_id))
        return  # a rewording takes its value's place, even one an undo returned to review

    def wordings(row):
        """A value's wordings, back through the owner's edits to the words first proposed."""
        while row is not None:
            yield row
            row = by_id.get(row["supersedes"]) if row["proposer"] == "review_edit" else None

    at = me["valid_from"]
    *_, said = wordings(me)  # no date stated is judged on the first wording: an edit stamps a new recorded_at
    mates = {first: row for start, first, row in values if first != claim_id and start == at}
    held = {first for _, first, _ in values}
    for row in sorted(rows, key=lambda r: r["id"]):  # a value an undo returned to review holds its place: a mate too
        *_, root = wordings(row)
        if (row["review_status"] == "pending" and row["day_place"] is not None
                and (row["valid_from"] or row["recorded_at"]) == at
                and root["id"] not in held):
            mates[root["id"]] = row  # the newest wording
    mates = [row for _, row in sorted(mates.items(), key=lambda m: (m[1]["day_place"] or 0, m[0]))]
    named = {w["supersedes"] for w in wordings(me)}
    last = (said["valid_from"] in (None, said["recorded_at"]) or not mates or mates[-1]["forgotten"]
            or any(w["id"] in named for m in mates for w in wordings(m)))
    places = [r["day_place"] for r in rows if r["id"] != claim_id and r["day_place"] is not None
              and (r["valid_from"] or r["recorded_at"]) == at]
    place = max(places, default=-1) + 1 if last else min(places, default=1) - 1
    for w in wordings(me):  # every wording keeps it, the pending one an edit reworded too: an undo of the edit
        conn.execute("UPDATE claims SET day_place = ? WHERE id = ?", (place, w["id"]))  # returns it to review


def _settle(conn, claim_id, actor, now, **detail) -> list[int]:
    """Rewrite the current and past values of `claim_id`'s subject from its accepted claims.

    The one place that decides them, after every change: the newest value (`_values`) is
    current, unless the owner forgot it; each older one ends where the next begins
    (`superseded_by` = the next value's first wording); an edited wording points at its edit.
    Forgotten claims are left as they are. A claim that no longer stands (`_STANDING`) joins
    nothing: each subject it linked settles on its own. Returns the claims that became current again.
    """
    restored, done = [], set()
    for (start,) in conn.execute(_SETTLE_FROM, (claim_id,)).fetchall():
        if start in done:
            continue
        rows = _subject(conn, start)
        done.update(r["id"] for r in rows)
        values, rewordings = _values(rows)
        want = {old: (edit["id"], edit["valid_from"]) for old, edit in rewordings.items()}
        recorded = {r["id"]: r["recorded_at"] for r in rows}
        for n, ((start, _, row), newer) in enumerate(zip(values, [*values[1:], None])):
            if not row["forgotten"]:  # it ends where the next value dated at or after it starts; if none
                # is (a correction dated before what it names), when the next one was made, never before it began
                until = newer and next((v[0] for v in values[n + 1:] if v[0] >= start),
                                       max(recorded[newer[1]], start))
                want[row["id"]] = (newer[1], until) if newer else (None, None)
        for row in rows:
            if row["id"] not in want or (row["superseded_by"], row["valid_to"]) == want[row["id"]]:
                continue
            by, until = want[row["id"]]
            conn.execute("UPDATE claims SET superseded_by = ?, valid_to = ?, superseded_at = ? WHERE id = ?",
                         (by, until, now if by else None, row["id"]))
            if by is None:
                _event(conn, row["id"], "restored", actor, now, **detail)
                restored.append(row["id"])
            else:
                _event(conn, row["id"], "superseded", actor, now, by=by)
    return restored


def _identity(conn, key, locator, valid_from, subject_key, supersedes, quote, kind) -> tuple[sqlite3.Row | None, str | None]:
    """What a proposal (normalized words `key`, source `locator`, `kind`, and `quote` when it is the owner's verified
    words from that source) restates, in one lookup over all claims: (live claim, None) is a no-op that may restate
    its date, (live claim, "has_history") one that may not: these words or this source have a history; (None, reason)
    stays pending (docs/LEDGER.md, "The same fact again"). A live claim whose verified quote of the same source
    is the same in any words is the same fact; of another kind it waits ("same_source"), and a correction naming
    that claim (through the owner's edits) is no repeat."""
    rows = conn.execute(f"SELECT *, {_CURRENT} AS cur, review_status = 'accepted' AND NOT {_FORGOTTEN}"
                        f" OR review_status = 'pending' AND {_CURRENT} AS live FROM claims").fetchall()
    by_id, cited = {r["id"]: r for r in rows}, [r for r in rows if locator and r["evidence_locator"] == locator]
    quoted = normalize(quote) if quote else None
    removed, same, sourced = False, None, None

    def worded(row):  # the claim the owner's edits word this value as now
        while (edit := by_id.get(row["superseded_by"])) and edit["supersedes"] == row["id"] \
                and edit["proposer"] == "review_edit" and edit["review_status"] == "accepted":
            row = edit
        return row
    target = worded(by_id[supersedes]) if supersedes in by_id else None
    for match in (r for r in rows if normalize(r["text"]) == key or locator and r["evidence_locator"] == locator):
        row = worded(match)
        if same is None and row["live"] and normalize(match["text"]) == key \
                and (match["cur"] or valid_from and _day(row["valid_from"]) == _day(valid_from)):
            same = row
        if row["live"] and quoted and match["evidence_locator"] == locator and match["quote_verified"] and (target is None or row["id"] != target["id"]) \
                and (sourced is None or sourced["kind"] != kind) and normalize(match["evidence_quote"] or "") == quoted:
            sourced = row  # the same quote of the same source: one of that kind first
        removed = removed or row is not match or not match["live"]  # anything but a live value
    if same is not None:
        return same, "has_history" if removed else None
    if sourced is not None and sourced["kind"] == kind:  # the same fact in other words or another language: never a second memory
        return sourced, "has_history" if removed else None
    if removed:
        return None, "has_history"  # these words or this source have a history: the owner decides
    if sourced is not None:
        return None, "same_source"  # the same quote as another kind: the owner tells which
    if supersedes is None and subject_key and valid_from and any(
            r["live"] and r["subject_key"] == subject_key and _day(r["valid_from"]) == _day(valid_from) for r in cited):
        return None, "same_source"  # a second value or a rewording: the owner tells which
    return None, None


def _restate(conn, row, at, locator, actor, now, origin, verified) -> dict:
    """`row`, a live claim (`_identity`), said again as true since `at`. Backed by the owner's verified words
    whose words and source have no history but live values (`verified`, the rule of an auto-add) and earlier
    than its start, it is recorded on the claim: one `restated` event with the date,
    the source and the origin, read by `spans` (the value's start and order never change). Anything else is
    a re-proposal (`re_proposed`). Returns the reply's `restated` (the date), or nothing."""
    if verified and at < (row["valid_from"] or row["recorded_at"]):
        _event(conn, row["id"], "restated", actor, now, origin=origin, locator=locator, valid_from=at)
        return {"restated": at}
    _event(conn, row["id"], "re_proposed", actor, now, origin=origin)
    return {}


def _spans(conn, rows) -> dict[int, tuple[str, str | None]]:
    """{claim id: (since, until)} as shown, for every wording of each value of a subject's claims `rows` (`_values`).

    `since` is the earliest of the value's start and the dates the owner restated it to (`restated`, on any
    wording, through the owner's edits both ways) after the start of every value that sorts before it. A value
    that sorts before a value dated earlier (a correction dated before what it names placed it there) keeps its
    own date. `until` is its `valid_to`, or the shown since of the next value dated at or after it (the one
    `_settle` ends it at) when that is earlier. Read, never stored."""
    values, _ = _values(rows)
    family = {r["id"]: {r["id"]} for r in rows}
    for r in rows:
        if r["proposer"] == "review_edit" and r["supersedes"] in family:
            merged = family[r["id"]] | family[r["supersedes"]]
            family.update((i, merged) for i in merged)
    restated: dict[int, list[str]] = {}
    for claim_id, detail in conn.execute("SELECT claim_id, detail FROM ledger_events WHERE action = 'restated'"
                                         f" AND claim_id IN ({','.join('?' * len(family))})", list(family)):
        restated.setdefault(claim_id, []).append(json.loads(detail)["valid_from"])
    since = []
    for n, (start, first, _) in enumerate(values):
        floor = max((s for s, _, _ in values[:n]), default="")
        if any(s < start for s, _, _ in values[n + 1:]):  # placed before a correction dated earlier
            floor = start
        since.append(min((d for i in family[first] for d in restated.get(i, ()) if floor < d < start), default=start))
    out = {}
    for n, (start, first, row) in enumerate(values):
        until, newer = row["valid_to"], next((m for m in range(n + 1, len(values)) if values[m][0] >= start), None)
        if until and newer is not None:
            until = min(until, since[newer])
        out.update((i, (since[n], until)) for i in family[first])
    return out


def spans(conn, claim_ids: Iterable[int]) -> dict[int, tuple[str, str | None]]:
    """{claim id: (since, until)}: when the value each accepted claim words held, as recall, the review card
    and the ledger views show it (`_spans`). Claims that word no value (pending, dropped) get no entry."""
    out = {}
    for claim_id in claim_ids:
        shown = _spans(conn, _subject(conn, claim_id)).get(claim_id)
        if shown is not None:
            out[claim_id] = shown
    return out


def _changed(conn, claim_id) -> bool:
    return conn.execute(f"SELECT 1 FROM claims WHERE id = ? AND {_CHANGED}", (claim_id,)).fetchone() is not None


# An auto-added claim the owner has not reviewed yet: accepted, out of the core until reviewed.
# Past values count; one the owner forgot or edited (its edit is reviewed) does not.
_UNREVIEWED = f"review_status = 'accepted' AND auto_accepted = 1 AND reviewed_at IS NULL AND NOT {_CHANGED}"


def _unreviewed(conn, claim_id) -> sqlite3.Row | None:
    return conn.execute(f"SELECT * FROM claims WHERE id = ? AND {_UNREVIEWED}", (claim_id,)).fetchone()


# ---------------------------------------------------------------- review

def _pending(conn, claim_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if row is None:
        raise LedgerRejected("not_found")
    if row["review_status"] != "pending" or row["superseded_by"] is not None:
        raise LedgerRejected("not_pending")
    return row


def _batch(batch):
    # A review decision's batch is the locator of the owner's approving message; undo reverts one.
    return {"batch": batch} if batch else {}


def _accept(conn, claim_id, actor, now, note, *, auto=False, batch=None):
    row = _pending(conn, claim_id)
    if row["kind"] == "unclassified":
        raise LedgerRejected("kind_required")
    # An auto-add is not the owner's review: reviewed_at stays empty until the owner accepts it.
    conn.execute("UPDATE claims SET review_status = 'accepted', reviewed_at = ?, review_note = ?,"
                 " auto_accepted = ?, valid_from = coalesce(valid_from, recorded_at) WHERE id = ?",
                 (None if auto else now, note, int(auto), claim_id))
    if row["supersedes"] is not None:
        # A pending claim this one replaces (or rewords) leaves review.
        if conn.execute("UPDATE claims SET review_status = 'expired', superseded_at = ?, superseded_by = ?"
                        f" WHERE id = ? AND review_status = 'pending' AND {_CURRENT}",
                        (now, claim_id, row["supersedes"])).rowcount:
            _event(conn, row["supersedes"], "superseded", actor, now, by=claim_id)
    _event(conn, claim_id, "auto_accepted" if auto else "accepted", actor, now, **_batch(batch))
    _place(conn, claim_id)
    _settle(conn, claim_id, actor, now)


def accept(conn, claim_id: int, actor: str = "owner", note: str | None = None, now: str | None = None,
           batch: str | None = None) -> dict:
    """Accept a pending claim, or mark an unreviewed auto-added one reviewed (it may enter the core)."""
    now = now or _now()
    with _tx(conn):
        if _unreviewed(conn, claim_id) is not None:
            conn.execute("UPDATE claims SET reviewed_at = ?, review_note = ? WHERE id = ?", (now, note, claim_id))
            _event(conn, claim_id, "reviewed", actor, now, **_batch(batch))
        else:
            _accept(conn, claim_id, actor, now, note, batch=batch)
    return get(conn, claim_id)


def reject(conn, claim_id: int, actor: str = "owner", note: str | None = None, now: str | None = None,
           batch: str | None = None, duplicate_of: int | None = None) -> dict:
    """Reject a pending claim, or drop an unreviewed auto-added one (`was_auto` in its event).

    A dropped auto-added claim leaves memory; when it was current, the value it replaced comes
    back. `duplicate_of` records that a claim was dropped as a copy of that claim.

    The owner's drop takes its confirmed copies with it (`family`, see `duplicate_family`), in
    the same transaction and under the same batch: copies already rejected stay rejected, and
    copies that are pending only because the system restored them are rejected again
    (`family_of`). Nothing else changes: a claim with only a pending `duplicate` suggestion,
    a copy the owner decided again, and accepted claims are left alone.
    """
    now = now or _now()
    with _tx(conn):
        family = _reject(conn, claim_id, actor, now, note, batch, duplicate_of)
    return {**get(conn, claim_id), "family": family}


def _reject(conn, claim_id, actor, now, note, batch, duplicate_of) -> dict:
    auto = _unreviewed(conn, claim_id)
    if auto is None:
        _pending(conn, claim_id)
    conn.execute("UPDATE claims SET review_status = 'rejected', reviewed_at = ?, review_note = ?"
                 " WHERE id = ?", (now, note, claim_id))
    if auto is not None:
        _reopen(conn, claim_id, actor, now, dropped=claim_id)
    _event(conn, claim_id, "rejected", actor, now, **_batch(batch),
           **({"duplicate_of": duplicate_of} if duplicate_of is not None else {}),
           **({"was_auto": True} if auto is not None else {}))
    return _drop_family(conn, claim_id, actor, now, note, batch)


# Events that record no decision: presort suggestions and re-proposals of the same text (one may restate a date).
_NO_DECISION = ("suggested", "re_proposed", "restated")


def _last_decision(conn, claim_id) -> tuple[str | None, dict]:
    _, action, detail = _last_decision_event(conn, claim_id)
    return action, detail


def _last_decision_event(conn, claim_id) -> tuple[int | None, str | None, dict]:
    """(event id, action, decoded detail) of the claim's latest decision event."""
    row = conn.execute(f"SELECT id, action, detail FROM ledger_events WHERE claim_id = ?"
                       f" AND action NOT IN {_NO_DECISION} ORDER BY id DESC LIMIT 1", (claim_id,)).fetchone()
    if row is None:
        return None, None, {}
    try:
        detail = json.loads(row[2]) if row[2] else {}
    except ValueError:
        detail = {}
    return row[0], row[1], detail if isinstance(detail, dict) else {}


def duplicate_family(conn, root: int) -> dict:
    """The claims confirmed as copies of `root`, transitively: what dropping `root` drops with it.

    A claim C belongs when its latest decision is a rejection as a duplicate of a member
    (`already_rejected`), or a system restore after that member was dropped (`restored`, with
    `target_dropped`) and the owner has decided nothing about C since (`to_reject`, as
    (id, original target) pairs). The walk starts at `root`, keeps a visited set (so a cycle
    ends) and skips superseded claims. Pending `duplicate` suggestions are not confirmations;
    accepted claims, and copies the owner accepted, edited, undid or dropped for another
    reason, are never members. Read-only.
    """
    seen, frontier = {root}, [root]
    already, to_reject = [], []
    while frontier:
        target = frontier.pop(0)
        candidates = conn.execute(
            "SELECT DISTINCT claim_id FROM ledger_events WHERE (action = 'rejected'"
            " AND json_extract(detail, '$.duplicate_of') = ?) OR (action = 'restored'"
            " AND json_extract(detail, '$.target_dropped') = ?) ORDER BY claim_id",
            (target, target)).fetchall()
        for (cid,) in candidates:
            if cid in seen:
                continue
            row = conn.execute("SELECT review_status, superseded_by FROM claims WHERE id = ?",
                               (cid,)).fetchone()
            if row is None or row["superseded_by"] is not None:
                continue
            action, detail = _last_decision(conn, cid)
            if row["review_status"] == "rejected" and action == "rejected" \
                    and detail.get("duplicate_of") == target:
                already.append(cid)
            elif row["review_status"] == "pending" and action == "restored" \
                    and detail.get("target_dropped") == target:
                to_reject.append((cid, target))
            else:
                continue  # the owner decided this claim again, or it is not a copy of `target`
            seen.add(cid)
            frontier.append(cid)
    return {"root": root, "already_rejected": sorted(already), "to_reject": sorted(to_reject)}


def _drop_family(conn, root: int, actor, now, note, batch) -> dict:
    family = duplicate_family(conn, root)
    rejected_now = []
    for cid, target in family["to_reject"]:
        why = f"duplicate of #{target}, dropped with #{root}"
        conn.execute("UPDATE claims SET review_status = 'rejected', reviewed_at = ?, review_note = ?"
                     " WHERE id = ?", (now, why + (f"; {note}" if note else ""), cid))
        _event(conn, cid, "rejected", actor, now, duplicate_of=target, family_of=root, **_batch(batch))
        rejected_now.append(cid)
    # Read back inside the transaction: no confirmed copy of the dropped claim is left pending.
    if duplicate_family(conn, root)["to_reject"]:
        raise RuntimeError("duplicate family left pending")
    return {"root": root, "ids": sorted(rejected_now + family["already_rejected"]),
            "rejected_now": rejected_now, "already_rejected": family["already_rejected"]}


def family_rejects(conn, claim_ids: Iterable[int]) -> set[int]:
    """Ids that rejecting `claim_ids` would reject as well (their families' restored copies)."""
    ids = set(claim_ids)
    return {cid for root in ids for cid, _ in duplicate_family(conn, root)["to_reject"]} - ids


def _copy_of_dropped(conn, claim_id) -> tuple[int, int] | None:
    """(original id, restore event id) when `claim_id` is a copy left behind by an owner's drop.

    Releases before 0.18.1 restored an original's confirmed copies when the owner rejected the
    original. Such a copy is pending (not superseded), its latest decision is `restored` with
    `target_dropped` = X, and X's latest decision is the owner's `rejected`. Expiry by age and
    latest-wins write `expired_age` / `expired_latest_wins` for X, so their restores never
    match; nor does a copy the owner decided again after the restore, or an X whose drop was
    undone.
    """
    row = conn.execute("SELECT review_status, superseded_by FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if row is None or row["review_status"] != "pending" or row["superseded_by"] is not None:
        return None
    event, action, detail = _last_decision_event(conn, claim_id)
    target = detail.get("target_dropped")
    if action != "restored" or not isinstance(target, int) or target == claim_id:
        return None
    original = conn.execute("SELECT review_status FROM claims WHERE id = ?", (target,)).fetchone()
    if original is None or original["review_status"] != "rejected" \
            or _last_decision(conn, target)[0] != "rejected":
        return None
    return target, event


def dropped_copies(conn) -> list[dict]:
    """Pending copies of originals the owner dropped (see `_copy_of_dropped`), oldest first.

    Each is {id, copy_of, event}: `copy_of` is the dropped original, `event` the restore that
    brought the copy back. Read-only; the `dropped_copies` junk bucket clears them.
    """
    out = []
    for (cid,) in conn.execute(
            "SELECT c.id FROM claims c WHERE c.review_status = 'pending' AND c.superseded_by IS NULL"
            " AND EXISTS (SELECT 1 FROM ledger_events e WHERE e.claim_id = c.id AND e.action = 'restored'"
            " AND json_extract(e.detail, '$.target_dropped') IS NOT NULL)"
            " ORDER BY c.recorded_at, c.id").fetchall():
        hit = _copy_of_dropped(conn, cid)
        if hit is not None:
            out.append({"id": cid, "copy_of": hit[0], "event": hit[1]})
    return out


def clear_dropped_copies(conn, claim_ids: Iterable[int], *, actor: str = "owner", note: str | None = None,
                         now: str | None = None, batch: str | None = None) -> list[dict]:
    """Reject each copy of a dropped original as its duplicate (one transaction per claim).

    The owner confirmed the copy as the same fact when they first dropped it as a duplicate,
    and later dropped the original: this finishes that drop. Each rejection is `rejected` with
    `duplicate_of` = the original and `batch`, so `undo_batch` returns the lot to pending. A
    claim that is no longer such a copy is refused (`not_a_dropped_copy`) and left alone.
    """
    now = now or _now()
    results = []
    for claim_id in claim_ids:
        try:
            with _tx(conn):
                hit = _copy_of_dropped(conn, claim_id)
                if hit is None:
                    raise LedgerRejected("not_a_dropped_copy")
                why = f"duplicate of #{hit[0]}, which the owner dropped"
                family = _reject(conn, claim_id, actor, now, why + (f"; {note}" if note else ""),
                                 batch, hit[0])
            out = get(conn, claim_id)
            results.append({"id": claim_id, "applied": "dropped_copies", "duplicate_of": hit[0],
                            "result_id": claim_id, "review_status": out["review_status"],
                            "text": _short(out["text"]), "family": family})
        except LedgerRejected as exc:
            results.append({"id": claim_id, "error": exc.code})
    return results


def _restore_duplicates_of(conn, target: int, actor, now, batch) -> list[int]:
    """Return to review the copies rejected as duplicates of `target`, which just ended without
    the owner's decision (expired by age, or replaced by a newer proposal for its slot).

    The owner confirmed each copy as the same fact as `target`, never that the fact is wrong:
    with `target` gone and nothing else holding it, the copies come back (`restored`,
    `target_dropped`). An owner's reject never calls this: dropping a claim drops its copies.
    """
    restored = []
    for (cid,) in conn.execute("SELECT DISTINCT claim_id FROM ledger_events WHERE action = 'rejected'"
                               " AND json_extract(detail, '$.duplicate_of') = ? ORDER BY claim_id",
                               (target,)).fetchall():
        row = conn.execute("SELECT review_status, superseded_by FROM claims WHERE id = ?", (cid,)).fetchone()
        last = conn.execute("SELECT json_extract(detail, '$.duplicate_of') FROM ledger_events"
                            " WHERE claim_id = ? AND action = 'rejected' ORDER BY id DESC LIMIT 1",
                            (cid,)).fetchone()
        if row["review_status"] != "rejected" or row["superseded_by"] is not None or last[0] != target:
            continue  # back in review already, or rejected again for another reason
        conn.execute("UPDATE claims SET review_status = 'pending', reviewed_at = NULL, review_note = NULL"
                     " WHERE id = ?", (cid,))
        _event(conn, cid, "restored", actor, now, target_dropped=target, **_batch(batch))
        restored.append(cid)
    return restored


def edit(conn, claim_id: int, *, text: str | None = None, kind: str | None = None,
         actor: str = "owner", note: str | None = None, now: str | None = None,
         batch: str | None = None) -> dict:
    """The owner rewrites a pending or accepted claim: a new accepted claim rewords it.

    The same value in new words, true since the same date; the old wording leaves review."""
    now = now or _now()
    with _tx(conn):
        old = conn.execute(f"SELECT * FROM claims WHERE id = ? AND {_CURRENT}", (claim_id,)).fetchone()
        if old is None:
            raise LedgerRejected("not_current")
        new_text = (text or old["text"]).strip()
        new_kind = kind or old["kind"]
        if not new_text or len(new_text) > MAX_CLAIM_CHARS:
            raise LedgerRejected("text_length")
        if new_kind not in KINDS:
            raise LedgerRejected("kind_required" if new_kind == "unclassified" else "unknown_kind")
        cur = conn.execute(
            "INSERT INTO claims(text, kind, origin, proposer, subject_key, reason, evidence_quote,"
            " evidence_locator, quote_verified, confidence, scope, supersedes, valid_from, recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_text, new_kind, old["origin"], "review_edit", old["subject_key"], old["reason"],
             old["evidence_quote"], old["evidence_locator"], old["quote_verified"],
             old["confidence"], old["scope"], claim_id, old["valid_from"] or old["recorded_at"], now))
        _event(conn, cur.lastrowid, "edited_from", actor, now, previous=claim_id, **_batch(batch))
        _accept(conn, cur.lastrowid, actor, now, note, batch=batch)
    return get(conn, cur.lastrowid)


def forget(conn, claim_id: int, reason: str, actor: str = "owner", now: str | None = None,
           batch: str | None = None) -> dict:
    now = now or _now()
    with _tx(conn):
        row = conn.execute(f"SELECT * FROM claims WHERE id = ? AND {_CURRENT}", (claim_id,)).fetchone()
        if row is None or row["review_status"] != "accepted":
            raise LedgerRejected("not_accepted")
        conn.execute("UPDATE claims SET valid_to = ?, forget_reason = ? WHERE id = ?",
                     (now, reason or None, claim_id))
        _event(conn, claim_id, "forgotten", actor, now, **_batch(batch))
        _settle(conn, claim_id, actor, now)  # a value it replaced by name stands again
    return get(conn, claim_id)


def undo_auto_accept(conn, claim_id: int, actor: str = "owner", now: str | None = None,
                     batch: str | None = None) -> dict:
    """Return an auto-accepted claim to review; the value it replaced stands again."""
    now = now or _now()
    with _tx(conn):
        row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
        if row is None or not row["auto_accepted"] or row["review_status"] != "accepted" or _changed(conn, claim_id):
            raise LedgerRejected("not_auto_accepted")
        conn.execute("UPDATE claims SET review_status = 'pending', reviewed_at = NULL, auto_accepted = 0,"
                     " valid_to = NULL, superseded_at = NULL, superseded_by = NULL WHERE id = ?", (claim_id,))
        _reopen(conn, claim_id, actor, now, undo_of=claim_id)
        _event(conn, claim_id, "auto_accept_undone", actor, now, **_batch(batch))
    return get(conn, claim_id)


def _reopen(conn, claim_id, actor, now, **detail) -> list[int]:
    """`claim_id` left accepted memory: the pending claims its arrival expired return to review,
    and its subject is settled again (what it replaced stands again). Returns what came back."""
    restored = []
    for (target,) in conn.execute("SELECT id FROM claims WHERE superseded_by = ? AND review_status = 'expired'",
                                  (claim_id,)).fetchall():
        conn.execute("UPDATE claims SET review_status = 'pending', superseded_at = NULL, superseded_by = NULL"
                     " WHERE id = ?", (target,))
        _event(conn, target, "restored", actor, now, **detail)
        restored.append(target)
    # A pending claim an undone edit had reworded joins nothing again: the subjects it linked settle too.
    return restored + [r for cid in (claim_id, *restored) for r in _settle(conn, cid, actor, now, **detail)]


def expirable(conn, max_age_days: float = 30, now: str | None = None) -> list[int]:
    """Ids of pending claims older than `max_age_days`: what `expire_pending` would expire."""
    cutoff = _fmt(_parse(now or _now()) - timedelta(days=max_age_days))
    return [r[0] for r in conn.execute(
        "SELECT id FROM claims WHERE review_status = 'pending' AND superseded_by IS NULL"
        " AND recorded_at < ? ORDER BY id", (cutoff,))]


def expire_pending(conn, max_age_days: float = 30, actor: str = "expiry", now: str | None = None) -> list[int]:
    now = now or _now()
    with _tx(conn):
        ids = expirable(conn, max_age_days, now)
        for claim_id in ids:
            conn.execute("UPDATE claims SET review_status = 'expired' WHERE id = ?", (claim_id,))
            _event(conn, claim_id, "expired_age", actor, now, max_age_days=max_age_days)
            _restore_duplicates_of(conn, claim_id, actor, now, None)  # aged out: copies return
    return ids


# ---------------------------------------------------------------- presort suggestions

SUGGEST_ACTIONS = ("accept", "reject", "duplicate", "stale", "keep", "covered")
# Buckets the owner may clear in one step (`bucket_state` + `apply_suggestions`); none adds memory.
# `dropped_copies` holds copies of originals the owner dropped (`dropped_copies`, cleared by
# `clear_dropped_copies`), whatever their suggestion; the other buckets leave those out.
# BUCKET_CAP bounds what one approving message may decide, bucket or ids.
SUGGESTION_BUCKETS = ("duplicate", "covered", "stale", "reject")
DROPPED_COPIES = "dropped_copies"
JUNK_BUCKETS = SUGGESTION_BUCKETS + (DROPPED_COPIES,)
MAX_TOPIC_CHARS = 40
MAX_LOCATOR_CHARS = 300
BUCKET_CAP = 200


def suggest(conn, claim_id: int, *, action: str, by: str, suggested_kind: str | None = None,
            rewrite: str | None = None, duplicate_of: int | None = None, note: str | None = None,
            topic: str | None = None, evidence_locator: str | None = None,
            now: str | None = None) -> dict:
    """Record a non-binding presort suggestion for a pending claim; the latest one per claim wins.

    Nothing about the claim changes. `apply_suggestions` (with the owner's approval) acts on it.
    A re-suggestion without a topic keeps the previous one. `covered` needs the vault locator
    of the note that already says it.
    """
    now = now or _now()
    if action not in SUGGEST_ACTIONS:
        raise LedgerRejected("unknown_action")
    if not by:
        raise LedgerRejected("proposer_required")
    if suggested_kind is not None and suggested_kind not in KINDS:
        raise LedgerRejected("unknown_kind")
    rewrite = (rewrite or "").strip() or None
    if rewrite is not None and len(rewrite) > MAX_CLAIM_CHARS:
        raise LedgerRejected("text_length")
    topic = " ".join((topic or "").split()) or None
    if topic is not None and len(topic) > MAX_TOPIC_CHARS:
        raise LedgerRejected("topic_length")
    evidence_locator = (evidence_locator or "").strip() or None
    if action == "covered" and evidence_locator is None:
        raise LedgerRejected("locator_required")
    if evidence_locator is not None and len(evidence_locator) > MAX_LOCATOR_CHARS:
        raise LedgerRejected("locator_length")
    with _tx(conn):
        row = _pending(conn, claim_id)
        if action == "accept" and row["kind"] == "unclassified" and suggested_kind is None:
            raise LedgerRejected("kind_required")
        if action == "duplicate":
            target = conn.execute(f"SELECT id FROM claims WHERE id = ? AND {_CURRENT}",
                                  (duplicate_of,)).fetchone() if duplicate_of is not None else None
            if target is None or duplicate_of == claim_id:
                raise LedgerRejected("duplicate_of_not_current")
        previous = conn.execute("SELECT id, topic FROM claim_suggestions WHERE claim_id = ?"
                                " AND replaced_by IS NULL", (claim_id,)).fetchone()
        if topic is None and previous is not None:
            topic = previous["topic"]
        cur = conn.execute(
            "INSERT INTO claim_suggestions(claim_id, action, suggested_kind, rewrite, duplicate_of, note,"
            " suggested_by, suggested_at, topic, evidence_locator) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (claim_id, action, suggested_kind, rewrite, duplicate_of if action == "duplicate" else None,
             note, by, now, topic, evidence_locator if action == "covered" else None))
        if previous is not None:
            conn.execute("UPDATE claim_suggestions SET replaced_by = ? WHERE id = ?", (cur.lastrowid, previous[0]))
        _event(conn, claim_id, "suggested", by, now, suggestion=action)
    return current_suggestion(conn, claim_id)


def presort_summary(conn) -> dict:
    """Pending claims by current suggestion action ('none' = not presorted yet)."""
    rows = conn.execute(
        "SELECT coalesce(s.action, 'none'), count(*) FROM claims c LEFT JOIN claim_suggestions s"
        " ON s.claim_id = c.id AND s.replaced_by IS NULL"
        " WHERE c.review_status = 'pending' AND c.superseded_by IS NULL GROUP BY 1").fetchall()
    return {action: n for action, n in sorted(tuple(r) for r in rows)}


def current_suggestion(conn, claim_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM claim_suggestions WHERE claim_id = ? AND replaced_by IS NULL",
                       (claim_id,)).fetchone()
    return {k: row[k] for k in row.keys()} if row else None


def apply_suggestions(conn, claim_ids: Iterable[int], *, actor: str = "owner", note: str | None = None,
                      now: str | None = None, batch: str | None = None) -> list[dict]:
    """Apply each pending claim's current suggestion as the owner's decision (one transaction per claim).

    accept -> accept, or edit (new accepted claim) when the suggestion sets a kind or rewrite;
    reject / stale / duplicate / covered -> reject with the reason in the review note;
    keep -> left pending. `batch` (the approving message) lets `undo_batch` revert the lot.
    """
    results = []
    for claim_id in claim_ids:
        tip = current_suggestion(conn, claim_id)
        try:
            if tip is None:
                raise LedgerRejected("no_suggestion")
            action = tip["action"]
            why = {"reject": "suggested reject", "stale": "stale",
                   "duplicate": f"duplicate of #{tip['duplicate_of']}",
                   "covered": f"already in notes: {tip['evidence_locator']}"}.get(action)
            review_note = "; ".join(x for x in (why, note) if x) or None
            if action == "keep":
                raise LedgerRejected("suggestion_is_keep")
            if action == "duplicate" and kept_target(conn, tip["duplicate_of"]) is None:
                # Never drop a copy unless the claim it folds into stays (no mutual or rejected targets).
                raise LedgerRejected("duplicate_target_not_kept")
            if action == "accept":
                row = get(conn, claim_id)
                if tip["rewrite"] or (tip["suggested_kind"] and tip["suggested_kind"] != row["kind"]):
                    out = edit(conn, claim_id, text=tip["rewrite"], kind=tip["suggested_kind"],
                               actor=actor, note=note, now=now, batch=batch)
                else:
                    out = accept(conn, claim_id, actor=actor, note=note, now=now, batch=batch)
            else:
                out = reject(conn, claim_id, actor=actor, note=review_note, now=now, batch=batch,
                             duplicate_of=tip["duplicate_of"] if action == "duplicate" else None)
            results.append({"id": claim_id, "applied": action, "result_id": out["id"],
                            "review_status": out["review_status"], "text": _short(out["text"])}
                           | ({"family": out["family"]} if "family" in out else {}))
        except LedgerRejected as exc:
            results.append({"id": claim_id, "error": exc.code})
    return results


def bucket_state(conn, bucket: str, copies: list[dict] | None = None) -> tuple[list[int], str]:
    """(oldest-first ids of the pending claims in junk bucket `bucket`, stamp).

    A suggestion bucket holds the claims whose current suggestion is `bucket`, except copies of
    dropped originals; `dropped_copies` holds those copies (`copies`: a `dropped_copies` result
    already in hand). The stamp hashes the sorted (claim id, suggestion id) pairs, or (claim id,
    restore event id) for `dropped_copies`, so it changes whenever a claim enters or leaves the
    bucket or is re-sorted: an approval for what the owner saw cannot widen to more.
    """
    if bucket not in JUNK_BUCKETS:
        raise LedgerRejected("unknown_bucket")
    copies = dropped_copies(conn) if copies is None else copies
    if bucket == DROPPED_COPIES:
        rows = [(c["id"], c["event"]) for c in copies]
    else:
        skip = {c["id"] for c in copies}
        rows = [tuple(r) for r in conn.execute(
            "SELECT c.id, s.id FROM claims c JOIN claim_suggestions s ON s.claim_id = c.id"
            " AND s.replaced_by IS NULL WHERE c.review_status = 'pending' AND c.superseded_by IS NULL"
            " AND s.action = ? ORDER BY c.recorded_at, c.id", (bucket,)) if r[0] not in skip]
    pairs = json.dumps(sorted([r[0], r[1]] for r in rows))
    return [r[0] for r in rows], hashlib.sha256(pairs.encode()).hexdigest()[:16]


def kept_target(conn, claim_id: int | None, depth: int = 8) -> dict | None:
    """The claim a duplicate folds into, if it stays: accepted and current (following edits),
    or pending with a current `accept` suggestion. None when nothing would be kept."""
    for _ in range(depth):
        row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone() if claim_id else None
        if row is None:
            return None
        if row["superseded_by"] is not None:
            claim_id = row["superseded_by"]
            continue
        if row["review_status"] == "accepted" and row["valid_to"] is None:
            return _view(row)
        tip = current_suggestion(conn, claim_id) if row["review_status"] == "pending" else None
        return _view(row) | {"suggestion": tip} if tip and tip["action"] == "accept" else None
    return None


def _short(text: str, n: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


# ---------------------------------------------------------------- undo a review batch

DECISION_EVENTS = ("accepted", "rejected", "reviewed", "forgotten", "auto_accept_undone")
UNDOABLE_EVENTS = ("accepted", "rejected", "reviewed")


def batch_decisions(conn, batch: str) -> list[tuple[int, str]]:
    """(claim_id, event) of the decisions made under `batch` since it was last undone, newest first."""
    since = conn.execute(
        "SELECT coalesce(max(id), 0) FROM ledger_events WHERE action = 'review_undone'"
        " AND json_extract(detail, '$.undo_of') = ?", (batch,)).fetchone()[0]
    return [(r[0], r[1]) for r in conn.execute(
        f"SELECT claim_id, action FROM ledger_events WHERE action IN {DECISION_EVENTS}"
        " AND id > ? AND json_extract(detail, '$.batch') = ? ORDER BY id DESC", (since, batch))]


def batch_used(conn, batch: str) -> dict:
    """How an approving message has been used: decisions recorded under it, and whether undone."""
    total = conn.execute(f"SELECT count(*) FROM ledger_events WHERE action IN {DECISION_EVENTS}"
                         " AND json_extract(detail, '$.batch') = ?", (batch,)).fetchone()[0]
    undone = conn.execute("SELECT 1 FROM ledger_events WHERE action = 'review_undone'"
                          " AND json_extract(detail, '$.undo_of') = ? LIMIT 1", (batch,)).fetchone()
    return {"decisions": total, "undone": undone is not None}


def _via(via):
    return {"via": via} if via else {}


def undo_batch(conn, batch: str, *, actor: str = "owner", via: str | None = None,
               now: str | None = None) -> dict:
    """Revert the decisions made under one approving message (`batch`) as new ledger events.

    Rejected and accepted claims return to pending (and what an accept retired comes back);
    a claim an edit created is rejected and the claim it replaced returns to review. A claim
    that changed since (forgotten, superseded) is left alone and reported. Undoing the same
    batch again refuses (`nothing_to_undo`), and so does a batch holding a forget or an
    undo_auto (`not_undoable`); nothing is ever deleted. `via` is the locator of the message
    that asked for the undo.
    """
    now = now or _now()
    results, errors = [], []
    with _tx(conn):
        decisions = batch_decisions(conn, batch) if batch else []
        if not decisions:
            raise LedgerRejected("nothing_to_undo")
        if any(event not in UNDOABLE_EVENTS for _, event in decisions):
            raise LedgerRejected("not_undoable")
        for claim_id, decision in decisions:
            row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            if decision == "rejected":
                # A dropped auto-added claim returns to memory, unreviewed, in its place by date.
                dropped_auto = bool(row["auto_accepted"])
                if row["review_status"] != "rejected" or (not dropped_auto and row["superseded_by"] is not None):
                    errors.append({"id": claim_id, "error": "changed_since"})
                    continue
                status = "accepted" if dropped_auto else "pending"
                conn.execute("UPDATE claims SET review_status = ?, reviewed_at = NULL,"
                             " review_note = NULL WHERE id = ?", (status, claim_id))
                if dropped_auto:
                    _settle(conn, claim_id, actor, now, undo_of=batch)
                _event(conn, claim_id, "review_undone", actor, now, undo_of=batch, was="rejected", **_via(via))
                results.append({"id": claim_id, "undone": "rejected", "review_status": status})
                continue
            if row["review_status"] != "accepted" or _changed(conn, claim_id) \
                    or decision == "reviewed" and row["reviewed_at"] is None:
                errors.append({"id": claim_id, "error": "changed_since"})
                continue
            if decision == "reviewed":
                # The owner's "ok" on an auto-added claim: it is unreviewed again, out of the core.
                conn.execute("UPDATE claims SET reviewed_at = NULL, review_note = NULL WHERE id = ?", (claim_id,))
                _event(conn, claim_id, "review_undone", actor, now, undo_of=batch, was="reviewed", **_via(via))
                results.append({"id": claim_id, "undone": "reviewed", "review_status": "accepted"})
                continue
            edited = row["proposer"] == "review_edit" and row["supersedes"] is not None
            if edited:
                # The claim the owner's edit created leaves memory; the one it replaced returns.
                conn.execute("UPDATE claims SET review_status = 'rejected', reviewed_at = ?,"
                             " review_note = ? WHERE id = ?",
                             (now, "edit undone" + (f" via {via}" if via else ""), claim_id))
            else:
                conn.execute("UPDATE claims SET review_status = 'pending', reviewed_at = NULL, review_note = NULL,"
                             " valid_to = NULL, superseded_at = NULL, superseded_by = NULL WHERE id = ?",
                             (claim_id,))
            restored = _reopen(conn, claim_id, actor, now, undo_of=batch)
            was = "edited" if edited else "accepted"
            _event(conn, claim_id, "review_undone", actor, now, undo_of=batch, was=was, **_via(via))
            results.append({"id": claim_id, "undone": was, "restored": restored,
                            "review_status": "rejected" if edited else "pending"})
    return {"batch": batch, "results": results, "errors": errors}


# ---------------------------------------------------------------- guided review digest

ROUND_SIZE = 10
MAX_GROUP_ITEMS = 50
OTHER_TOPIC = "Other"
# Order inside a group: what would become memory first, then what would be dropped.
ITEM_ORDER = ("accept", "keep", "none", "duplicate", "covered", "stale", "reject")
TO_READ = ("accept", "keep", "none")


def _pending_with_tips(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT c.id, c.text, c.kind, s.action, s.suggested_kind, s.rewrite, s.duplicate_of, s.note,"
        " s.topic, s.evidence_locator FROM claims c LEFT JOIN claim_suggestions s"
        " ON s.claim_id = c.id AND s.replaced_by IS NULL"
        " WHERE c.review_status = 'pending' AND c.superseded_by IS NULL ORDER BY c.recorded_at, c.id")
    return [{**{k: r[k] for k in r.keys()}, "action": r["action"] or "none",
             "topic": r["topic"] or OTHER_TOPIC} for r in rows]


def digest(conn, *, topic: str | None = None, bucket: str | None = None,
           limit: int = ROUND_SIZE) -> dict:
    """The guided-review plan: pending counts per suggestion and per topic, and one group's items.

    The group is `topic`, else `bucket` (a suggestion action or 'none'), else the first topic
    (by name, 'Other' last) that still has items to read. Items are numbered from 1 for one
    chat message; `text` is the suggested rewrite when there is one.
    """
    rows = _pending_with_tips(conn)
    copies = dropped_copies(conn)
    copy_of = {c["id"]: c["copy_of"] for c in copies}
    by_suggestion: dict[str, int] = {}
    topics: dict[str, dict] = {}
    for r in rows:
        by_suggestion[r["action"]] = by_suggestion.get(r["action"], 0) + 1
        t = topics.setdefault(r["topic"], {"topic": r["topic"], "total": 0, "to_read": 0,
                                           "by_suggestion": {}})
        t["total"] += 1
        t["to_read"] += r["action"] in TO_READ and r["id"] not in copy_of
        t["by_suggestion"][r["action"]] = t["by_suggestion"].get(r["action"], 0) + 1
    ordered = sorted(topics.values(), key=lambda t: (t["topic"] == OTHER_TOPIC, t["topic"].casefold()))
    buckets = {}  # what a bucket apply must name: count and stamp as the owner saw them
    for b in JUNK_BUCKETS:
        ids, stamp = bucket_state(conn, b, copies)
        buckets[b] = {"count": len(ids), "stamp": stamp}
    cleanup = sum(b["count"] for b in buckets.values())
    if topic is not None:
        name = next((t["topic"] for t in ordered if t["topic"].casefold() == topic.strip().casefold()), None)
        if name is None:
            raise LedgerRejected("unknown_topic")
        group, members = {"topic": name}, [r for r in rows if r["topic"] == name]
    elif bucket == DROPPED_COPIES:
        group, members = {"bucket": bucket}, [r for r in rows if r["id"] in copy_of]
    elif bucket == UNREVIEWED:
        group, members = {"bucket": bucket}, []
    elif bucket is not None:
        if bucket not in ITEM_ORDER:
            raise LedgerRejected("unknown_bucket")
        group, members = {"bucket": bucket}, [r for r in rows if r["action"] == bucket]
    else:
        first = next((t for t in ordered if t["to_read"]), ordered[0] if ordered else None)
        group = {"topic": first["topic"]} if first else {}
        members = [r for r in rows if first and r["topic"] == first["topic"]]
    if bucket != DROPPED_COPIES:
        members.sort(key=lambda r: ITEM_ORDER.index(r["action"]))  # stable: oldest first per action
    by_id = {r["id"]: r for r in rows}
    items = []
    cap = max(1, min(int(limit), MAX_GROUP_ITEMS))
    for n, r in enumerate(members[:cap], 1):
        item = {"n": n, "id": r["id"], "text": r["rewrite"] or r["text"], "suggestion": r["action"],
                "kind": r["suggested_kind"] or r["kind"], "topic": r["topic"]}
        if r["rewrite"]:
            item["original"] = r["text"]
        if r["note"]:
            item["note"] = r["note"]
        if r["action"] == "duplicate":
            # What stays: the kept claim's suggested rewrite or text; None when nothing would stay.
            kept = kept_target(conn, r["duplicate_of"])
            kept_text = kept and ((by_id.get(kept["id"]) or {}).get("rewrite") or kept["text"])
            item.update(duplicate_of=r["duplicate_of"], duplicate_target_kept=kept is not None,
                        duplicate_of_text=kept_text or None)
        if r["action"] == "covered":
            item["evidence_locator"] = r["evidence_locator"]
        if r["id"] in copy_of:
            # A copy of a memory the owner already dropped: the dropped original's id and text.
            original = get(conn, copy_of[r["id"]])
            item.update(copy_of=copy_of[r["id"]], copy_of_text=original["text"] if original else None)
        items.append(item)
    waiting = unreviewed(conn)
    if bucket == UNREVIEWED:
        # Auto-added memories in the order they became true: "ok" keeps, "drop N" drops, "N: text" edits.
        shown = spans(conn, [c["id"] for c in waiting[:cap]])
        members, items = waiting, [_unreviewed_item(n, c, shown[c["id"]]) for n, c in enumerate(waiting[:cap], 1)]
    to_read = len(rows) - cleanup
    return {"pending": len(rows), "unreviewed": len(waiting),
            "by_suggestion": dict(sorted(by_suggestion.items())), "topics": ordered, "buckets": buckets,
            "plan": {"cleanup": cleanup, "to_read": to_read, "unsorted": by_suggestion.get("none", 0),
                     "round_size": ROUND_SIZE, "rounds": math.ceil(to_read / ROUND_SIZE)},
            "group": {**group, "total": len(members), "items": items}}


UNREVIEWED = "unreviewed"


def unreviewed(conn) -> list[dict]:
    """Auto-added claims waiting for the owner's review, oldest fact first (see `_UNREVIEWED`)."""
    return [_view(r) for r in conn.execute(f"SELECT * FROM claims WHERE {_UNREVIEWED} ORDER BY valid_from, id")]


def _unreviewed_item(n: int, c: dict, shown: tuple[str, str | None]) -> dict:
    item = {"n": n, "id": c["id"], "text": c["text"], "kind": c["kind"], "since": shown[0][:10]}
    if not c["current"]:
        # A past value (replaced, or recorded as history): it can be kept or dropped, not edited.
        item.update(until=(shown[1] or "")[:10], replaced_by=c["superseded_by"])
    return item


# ---------------------------------------------------------------- reading

def review_queue(conn, limit: int = 20, *, suggested: bool | None = None, offset: int = 0) -> list[dict]:
    """Oldest-first pending claims, each with its current presort suggestion (or None).

    `suggested=False` lists only claims nobody has presorted yet (the presort worklist);
    `suggested=True` only presorted ones (the batch the owner confirms).
    """
    where = ""
    if suggested is not None:
        where = (" AND " + ("" if suggested else "NOT ") + "EXISTS (SELECT 1 FROM claim_suggestions s"
                 " WHERE s.claim_id = claims.id AND s.replaced_by IS NULL)")
    rows = conn.execute(
        "SELECT * FROM claims WHERE review_status = 'pending' AND superseded_by IS NULL" + where +
        " ORDER BY recorded_at, id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    return [{**_view(r), "suggestion": current_suggestion(conn, r["id"])} for r in rows]


def recall(conn, query: str, k: int = 5, *, mark_used: bool = False, now: str | None = None) -> list[dict]:
    """Accepted current claims that share a content word with the query, best first.

    The relevance gate's lexical measure (`relevance.terms`: casefolded, function words of
    en/ru/pt/de dropped, light stems): a claim needs at least one of the query's content
    words and ranks by the share it holds (coverage), then newest first. A query of function
    words only matches nothing. Pending claims are never served.
    """
    from ..relevance import overlap, terms
    query_terms = terms(query)
    if not query_terms:
        return []
    scored = []
    for row in conn.execute(f"SELECT * FROM claims WHERE review_status = 'accepted' AND {_CURRENT}"):
        share, matched = overlap(query_terms, row["text"])
        if matched:
            scored.append((share, row["id"], row))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    hits = [_view(r) for _, _, r in scored[:k]]
    if mark_used:
        mark_claims_used(conn, [h["id"] for h in hits], now=now)
    return hits


def pending_current(conn) -> list[tuple[int, str]]:
    """(id, text) of every claim waiting for review, oldest first."""
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT id, text FROM claims WHERE review_status = 'pending' AND superseded_by IS NULL"
        " ORDER BY recorded_at, id")]


def accepted_current(conn) -> list[tuple[int, str]]:
    """(id, text) of every claim that recall may serve."""
    return [(r[0], r[1]) for r in conn.execute(
        f"SELECT id, text FROM claims WHERE review_status = 'accepted' AND {_CURRENT} ORDER BY id")]


def servable(conn, claim_ids: Iterable[int]) -> list[dict]:
    """The given claims that are still accepted and current, in the given order."""
    out = []
    for claim_id in claim_ids:
        row = conn.execute(f"SELECT * FROM claims WHERE id = ? AND review_status = 'accepted' AND {_CURRENT}",
                           (claim_id,)).fetchone()
        if row is not None:
            out.append(_view(row))
    return out


MAX_HISTORY_STEPS = 32  # past values returned for one current claim


def history(conn, claim_ids: Iterable[int]) -> dict[int, list[dict]]:
    """The past values of accepted current claims: {claim id: [past value, newest first]}.

    The values of the claim's subject dated before it (`_values`, the source `_settle` uses):
    an owner's edit rewords a value, so its old wordings are not past values of their own and
    the value starts when its first wording did; forgotten values are left out. Each past value
    is the claim's view (its latest wording) plus `valid_from` and `valid_to` (when it held, as shown: `spans`),
    `superseded_by` (the next newer value's first wording) and `history_of` (the current claim asked about). Claims that
    are not accepted and current get no entry. Read-only.
    """
    out: dict[int, list[dict]] = {}
    for anchor in sorted({int(i) for i in claim_ids}):
        if conn.execute(f"SELECT 1 FROM claims WHERE id = ? AND review_status = 'accepted' AND {_CURRENT}",
                        (anchor,)).fetchone() is None:
            continue
        rows = _subject(conn, anchor)
        values, shown = _values(rows)[0], _spans(conn, rows)
        before = next((i for i, v in enumerate(values) if v[2]["id"] == anchor), None)
        if before is None:  # legacy state: a current claim an accepted edit rewords is no value of its own
            continue
        past = [_view(row) | {"valid_from": shown[row["id"]][0], "valid_to": shown[row["id"]][1],
                              "superseded_by": row["superseded_by"], "history_of": anchor, "current": False}
                for _, _, row in reversed(values[:before]) if not row["forgotten"]][:MAX_HISTORY_STEPS]
        if past:
            out[anchor] = past
    return out


def claim_events(conn, claim_id: int, *, detail: bool = False) -> list[dict]:
    """A claim's audit trail, oldest first; `detail` adds each event's decoded JSON detail."""
    out = []
    for r in conn.execute("SELECT at, action, actor, detail FROM ledger_events WHERE claim_id = ?"
                          " ORDER BY id", (claim_id,)):
        event = {"at": r[0], "action": r[1], "actor": r[2]}
        if detail:
            try:
                event["detail"] = json.loads(r[3]) if r[3] else None
            except ValueError:
                event["detail"] = None
        out.append(event)
    return out


def text_matches(claim_text: str, query: str) -> bool:
    """`find` semantics: every query word occurs in the claim, or the query is a substring."""
    return _tokens(query) <= _tokens(claim_text) or query.lower() in claim_text.lower()


def find(conn, text: str, limit: int = 20) -> list[dict]:
    """Claims of any status whose text contains every query word (case-insensitive), newest first."""
    rows = [r for r in conn.execute("SELECT * FROM claims ORDER BY id DESC") if text_matches(r["text"], text)]
    return [_view(r) for r in rows[:limit]]


def mark_claims_used(conn, claim_ids: list[int], now: str | None = None) -> None:
    if not claim_ids:
        return
    now = now or _now()
    with _tx(conn):
        conn.executemany("UPDATE claims SET use_count = use_count + 1, last_used_at = ? WHERE id = ?",
                         [(now, cid) for cid in claim_ids])


def health(conn, *, max_pending: int = 40, max_pending_age_days: float = 14,
           now: str | None = None, core_dir: str | Path | None = None,
           core_budget: int | None = None) -> dict:
    """Queue size/age plus 7-day churn; red when the review queue is too large or too old.

    `dropped_copies` counts the copies of dropped originals still pending (the junk bucket of
    that name). With `core_dir`, `core` says whether the published core still matches the
    ledger (`compile.core_freshness`); red `core_stale` or `core_unpublished` when it does not.
    """
    now = now or _now()
    week = _fmt(_parse(now) - timedelta(days=7))
    pending = conn.execute("SELECT kind, recorded_at FROM claims WHERE review_status = 'pending'"
                           " AND superseded_by IS NULL").fetchall()
    oldest = min((r[1] for r in pending), default=None)
    oldest_days = round((_parse(now) - _parse(oldest)).total_seconds() / 86400, 2) if oldest else None
    events = dict(conn.execute("SELECT action, count(*) FROM ledger_events WHERE at >= ?"
                               " GROUP BY action", (week,)).fetchall())
    events["re_proposed"] = events.get("re_proposed", 0) + events.get("restated", 0)  # a restatement re-proposes too
    reasons = []
    if len(pending) > max_pending:
        reasons.append("pending_queue_large")
    if oldest_days is not None and oldest_days > max_pending_age_days:
        reasons.append("pending_queue_old")
    by_kind: dict[str, int] = {}
    for r in pending:
        by_kind[r[0]] = by_kind.get(r[0], 0) + 1
    extra = {}
    if core_dir is not None:
        from .compile import core_freshness
        extra["core"] = core_freshness(conn, core_dir, core_budget)
        if extra["core"]["status"] == "red":
            reasons.append(extra["core"]["reason"])
    return {
        "schema": SCHEMA, "checked_at": now, "status": "red" if reasons else "green",
        "reasons": reasons, "pending": len(pending), "pending_by_kind": dict(sorted(by_kind.items())),
        "oldest_pending_age_days": oldest_days, "dropped_copies": len(dropped_copies(conn)),
        "unreviewed": conn.execute(f"SELECT count(*) FROM claims WHERE {_UNREVIEWED}").fetchone()[0], **extra,
        "accepted_current": conn.execute(
            f"SELECT count(*) FROM claims WHERE review_status = 'accepted' AND {_CURRENT}").fetchone()[0],
        "last_7d": {name: events.get(action, 0) for name, action in (
            ("proposed", "proposed"), ("re_proposed", "re_proposed"), ("accepted", "accepted"),
            ("auto_accepted", "auto_accepted"), ("rejected", "rejected"), ("superseded", "superseded"),
            ("expired", "expired_age"), ("forgotten", "forgotten"),
            ("auto_accept_undone", "auto_accept_undone"))},
    }


def seed(conn, rows: Iterable[dict], *, proposer: str = "seed", now: str | None = None) -> dict:
    """Import memory texts as pending `imported` claims, latest-wins by text.

    Each row: {"text", "kind"?, "reason"?}. Later rows win over earlier duplicates; texts
    already current in the ledger are skipped. Nothing is auto-accepted.
    """
    now = now or _now()
    latest: dict[str, dict] = {}
    for row in rows:
        text = str(row.get("text") or "").strip()
        if text:
            latest.pop(normalize(text), None)
            latest[normalize(text)] = row
    added = skipped = 0
    for row in latest.values():
        kind = row.get("kind") or "unclassified"
        result = propose(conn, text=str(row["text"]).strip()[:MAX_CLAIM_CHARS], kind=kind,
                         origin="imported", proposer=proposer, reason=row.get("reason"),
                         now=now)
        if result["decision"] == "noop_duplicate":
            skipped += 1
        else:
            added += 1
    return {"input_unique": len(latest), "added": added, "skipped_current_duplicates": skipped}
