"""Random walks over the ledger: the nightly job proposes, the owner reviews, edits, forgets and undoes,
and the rules are checked after every step.

Why a walk: named cases missed this class three times (dated-memories r6 to r8). Each failure needed
several actions in a row (an edit, then an undo, then a rerun from another message, ...), more
orders than a table can list.

The checks come from a model of what the owner and the job did, kept here (the keys they gave,
the links they made, what the owner dropped or forgot). What the ledger shows (which value is current, when each
held, what replaced it) is read as its readers read it and judged against that model. Each walk starts with a
ledger as quoth 0.19 left it (claims dated by their acceptance, their ends stored) and opens it again now and
then, as it is or as a release that stored ends left it. The job also says live claims again from any origin
with an earlier, the same or a later date (a backfill), proposes its own inferences, and re-runs earlier proposals. Its quotes come from a
small set, so some proposals quote what another claim quotes (a copy of a message).

The gate runs SEEDS walks (a few seconds). Nightly, run the full count:
QUOTH_WALK_SEEDS=2000 pytest tests/test_ledger_walk.py
"""
from __future__ import annotations

import calendar
from datetime import datetime, timedelta
import os
import random
import time

import pytest

from quoth.ledger import core
from quoth.ledger.compile import compile_core
from quoth.ledger.core import LedgerRejected, normalize

SEEDS = int(os.environ.get("QUOTH_WALK_SEEDS", "40"))
STEPS = 60
WORDS = ["Lives in Brask.", "Lives in Quendorf.", "Lives in Ostrava.", "lives in brask!"]
LOCS = ["hermes:tg1:1", "hermes:tg1:2", "hermes:tg1:3", "hermes:tg1:4"]
DAYS = ["2026-12-0%d" % d for d in range(1, 6)] + [None]  # None: undated, true since proposed
KEYS = ["city", "city", "home", None]
OPS = ["prop"] * 5 + ["propsup", "propsup", "tie", "again", "again", "rerun", "accept", "reject", "edit",
                      "forget", "undo", "reopen"]
QUOTES = ["w%d" % n for n in range(12)]  # the words a verified proposal quotes: equal ones overlap
# Who says it: (origin, verified). Only the owner's verified words restate a date.
ORIGINS = [("owner_statement", True), ("owner_note", True), ("owner_note", False), ("assistant_proposal", False),
           ("imported", False)]
MIDNIGHT = "T00:00:00.000Z"


def _on(at):
    """The day `at` falls on here: a date is that day everywhere, a time of day goes by the local clock."""
    return at[:10] if at.endswith(MIDNIGHT) else time.strftime(
        "%Y-%m-%d", time.localtime(calendar.timegm(time.strptime(at[:19], "%Y-%m-%dT%H:%M:%S"))))


def _tied(a, b):
    """Two dates the owner must tell apart: one instant, or one day, here or in UTC (where a date's midnight is stored),
    of which either is only a date."""
    return a == b or ((_on(a) == _on(b) or a[:10] == b[:10]) and MIDNIGHT in (a[10:], b[10:]))


def _live(rows, r):
    """A claim that still stands: pending and current, or accepted and neither forgotten nor reworded."""
    if r["review_status"] == "pending":
        return r["valid_to"] is None and r["superseded_by"] is None
    if r["review_status"] != "accepted" or r["forget_reason"] is not None:
        return False
    if r["valid_to"] is not None and r["superseded_by"] is None:
        return False  # forgotten
    return not any(e["proposer"] == "review_edit" and e["supersedes"] == r["id"]
                   and e["review_status"] == "accepted" for e in rows)


def _cur(r):
    return r["review_status"] in ("pending", "accepted") and r["valid_to"] is None and r["superseded_by"] is None


def _rows(conn):
    """The claims as every reader of the ledger sees them."""
    return core.claims(conn)


def _stored(conn):
    return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM claims ORDER BY id")}


class Walk:
    def __init__(self, seed, path):
        self.rnd, self.path = random.Random(seed), path
        self.conn = core.open_ledger(path)
        self.clock = datetime(2026, 12, 14)
        self.batches, self.key, self.removed, self.said = [], {}, set(), {}
        # What the job and the owner gave: links (`supersedes`), the edits among them, each claim's date
        # (the day given, else when proposed; an edit keeps its original's), the claims proposed with no
        # date, what the owner forgot, and the owner's filing of a day's values: `over` holds (a, b) when
        # value a was filed over value b of its day (`file`, once, when its first wording was accepted).
        self.sup, self.edit_of, self.date, self.undated, self.forgotten = {}, {}, {}, set(), set()
        self.over, self.filed = set(), {}  # filed: value -> the order the owner filed them in
        # The dates the owner's verified words restated each claim to (on the claim the no-op matched); every
        # proposal the job made, to re-run: (text, (origin, verified), locator, day, key, supersedes, quote);
        # the values dated when their words were said (no day stated or restated): shown "said on".
        self.restated, self.proposals, self.said_on = {}, [], set()

    def now(self):
        """The clock, a millisecond past the hour: a time of day, never a day's midnight."""
        self.clock += timedelta(hours=1)
        return self.clock.strftime("%Y-%m-%dT%H:00:00.001Z")

    # ------------------------------------------------------------ quoth 0.19
    def legacy(self):
        """A claim or an edit as 0.19 left it: valid_from is the instant it was accepted, and the value it replaced
        (the one of its key accepted last, or the one the edit reworded) stores that end."""
        rnd, conn = self.rnd, self.conn
        said = "%sT08:00:00.000Z" % rnd.choice(DAYS[:-1])
        accepted = (datetime.fromisoformat(said[:19]) + timedelta(days=rnd.randint(1, 8))).strftime(
            "%Y-%m-%dT%H:00:00.000Z")
        stood = [i for i, r in _stored(conn).items() if _cur(r)]
        standing = [r for r in _rows(conn) if r["id"] in stood and _cur(r)]
        if standing and rnd.random() < 0.3:
            old = rnd.choice(standing)
            cid = core.edit(conn, old["id"], text=rnd.choice(WORDS) + " (edited)", now=accepted)["id"]
            replaced = [old["id"]]
            self.key[cid], self.said[cid] = self.key[old["id"]], self.said[old["id"]]
            self.sup[cid] = self.edit_of[cid] = old["id"]
            self.date[cid] = self.date[old["id"]]
            self.said_on.add(cid)  # it words a 0.19 value: dated when that was said
        else:
            key = rnd.choice(KEYS)
            out = core.propose(conn, text=rnd.choice(WORDS) + " (0.19 #%d)" % len(self.said), kind="identity",
                               origin="owner_statement", proposer="job", evidence_quote="0.19 #%d" % len(self.said),
                               evidence_locator="hermes:tg0:%d" % len(self.said), verifier=lambda l, q: True,
                               subject_key=key, now=said)
            cid = out["claim"]["id"]
            core.accept(conn, cid, now=accepted)
            self.key[cid], self.said[cid], self.date[cid], self.sup[cid] = key, said, said, None
            self.said_on.add(cid)  # 0.19 took no date: it is dated when it was said, a time of day
            replaced = [i for i in stood if key and self.key[i] == key]
        conn.execute("UPDATE claims SET valid_from = ? WHERE id = ?", (accepted, cid))  # what 0.19's _accept wrote
        for old in replaced:
            conn.execute("UPDATE claims SET valid_to = ?, superseded_by = ? WHERE id = ?", (accepted, cid, old))
        conn.execute("UPDATE claims SET day_place = NULL")  # 0.19 filed no value of a day,
        conn.execute("PRAGMA user_version = 0")  # and marked no redate as run

    def before_0007(self):
        """Make the ledger one of a release before migration 0007, which stored the ends."""
        self.conn.execute("DELETE FROM ledger_migrations WHERE version = 7")
        self.conn.execute("ALTER TABLE claims ADD COLUMN superseded_at TEXT")

    def reopen(self):
        before = _stored(self.conn)
        self.conn.close()
        self.conn = core.open_ledger(self.path)
        return before

    def upgrade(self):
        """Open the ledger 0.19 left: the values of each instant are filed in the order they stood, the current one last."""
        self.before_0007()
        by_id = self.reopen()
        reworded = {old for e, old in self.edit_of.items() if by_id[e]["review_status"] == "accepted"}
        for members in self.subjects(by_id):
            values = [c for c in members if by_id[c]["review_status"] == "accepted" and c not in reworded]
            stood = sorted(values, key=lambda c: (_cur(by_id[c]), self.date[c], self.root(c)))
            for i, lo in enumerate(stood):
                for hi in stood[i + 1:]:
                    if self.date[lo] == self.date[hi]:
                        self.over.add((self.root(hi), self.root(lo)))
                self.filed.setdefault(self.root(lo), len(self.filed))

    # ------------------------------------------------------------ the job
    def propose(self, rows, sup, day=False, key=False, text=None, origin=("owner_statement", True), loc=None,
                quote=None):
        """The job proposes; `day`, `key`, `text`, `loc` and `quote` default to random ones. Returns the stored claim's id."""
        rnd = self.rnd
        text, loc, quote = text or rnd.choice(WORDS), loc or rnd.choice(LOCS), quote or rnd.choice(QUOTES)
        day, key = rnd.choice(DAYS) if day is False else day, rnd.choice(KEYS) if key is False else key
        (origin, verified), now = origin, self.now()
        self.proposals.append((text, (origin, verified), loc, day, key, sup, quote))
        stored = _stored(self.conn)
        at = day if day and "T" in day else day + MIDNIGHT if day else now  # a date is its midnight
        repeat = self.repeats(rows, text, loc, day, at, sup)
        out = core.propose(self.conn, text=text, kind="identity", origin=origin, proposer="job",
                           evidence_quote=quote if verified else None, evidence_locator=loc,
                           verifier=(lambda l, q: True) if verified else None, subject_key=key, valid_from=day,
                           supersedes=sup, auto=verified and rnd.random() < 0.8, now=now)
        after = _rows(self.conn)
        words, by_id = normalize(text), {r["id"]: r for r in rows}
        assert repeat == (out["decision"] == "noop_duplicate"), \
            ("a repeat was stored, or news was not", repeat, text, loc, at, out)
        if out["decision"] == "noop_duplicate":
            assert _stored(self.conn) == stored, "a no-op changed or stored a claim"  # a restatement too: no date moves
            target = out["claim"]["id"]
            assert _live(rows, by_id[target]) or by_id[target]["evidence_locator"] == loc and self.outlived(by_id, target), \
                ("already known, but neither in memory nor in review", target)
            history = [r for r in rows if (normalize(r["text"]) == words or r["evidence_locator"] == loc
                                           or verified and r["evidence_quote"] == quote)
                       and not _live(rows, r)]  # what an auto-add may not have: neither may a restatement
            earlier = verified and not history and at < self.date[target]  # the owner's words: it held before its date
            assert out.get("restated") == (at if earlier else None), \
                ("a restatement not recorded as the origin and dates say", target, origin, verified, at, out)
            if earlier:
                self.restated.setdefault(target, []).append(at)
            return None
        assert len(after) == len(rows) + 1, "a proposal stored no claim, or more than one"
        detail = core.claim_events(self.conn, out["claim"]["id"], detail=True)[0]["detail"]
        assert (detail.get("auto"), detail.get("auto_refused")) == (out["auto_accepted"] or None, out.get("auto_refused")), \
            ("the proposed event does not say whether it was added at once, or why it waits", detail, out)
        if out["auto_accepted"]:
            history = [r for r in rows if (normalize(r["text"]) == words or r["evidence_locator"] == loc)
                       and not _live(rows, r)]
            assert not history, ("auto-added words or a source with a history", history)
            copied = [r["id"] for r in rows if r["evidence_quote"] == quote]
            assert not copied, ("auto-added a quote another claim quotes", copied)
            assert out["claim"]["reviewed_at"] is None
            if key and sup is None:  # a tie is never settled by arrival: a value of the instant (or of a date-only day) waits for review
                tied = [r["id"] for r in rows if r["review_status"] == "accepted" and _cur(r)
                        and self.key.get(r["id"]) == key and _tied(self.date[r["id"]], at)]
                assert not tied, ("auto-added at the instant of the subject's current value", tied)
        cid = out["claim"]["id"]
        self.key[cid] = key if key or sup is None else self.key.get(sup)
        self.sup[cid], self.date[cid] = sup, at
        self.check_expired(rows, {r["id"]: r for r in after}, cid, loc, quote if verified else None)
        if day in (None, now):  # a time equal to the instant it was recorded cannot be told from no date
            self.undated.add(cid)
        if day is None or "T" in day and not day.endswith(MIDNIGHT):  # no day stated: a time of day
            self.said_on.add(cid)
        if out["auto_accepted"]:
            self.file(cid)
        return cid

    def check_expired(self, rows, by_id, cid, loc, quote):
        """Which cards of its key the new claim ended: all dated no later. Not judged when a live claim has its quote, or its
        source and day: a copy."""
        at, sup = self.date[cid], self.sup[cid]
        cards = {r["id"] for r in rows if r["review_status"] == "pending" and _cur(r) and (
            self.key[cid] and self.key[r["id"]] == self.key[cid] and self.date[r["id"]] <= at and self.sup[r["id"]] in (None, sup)
            or r["id"] == sup and by_id[cid]["review_status"] == "accepted")}  # or the one it names, once it is accepted
        ended = {r["id"] for r in rows if _cur(r) and by_id[r["id"]]["review_status"] == "expired"}
        assert all(by_id[c]["superseded_by"] == cid for c in ended), ("a card does not name what ended it", ended)
        if not any(_live(rows, r) and (quote and r["evidence_quote"] == quote
                                       or r["evidence_locator"] == loc and _on(self.date[r["id"]]) == _on(at)) for r in rows):
            assert ended == cards, ("the cards a newer value replaces are not the ones that expired", cid, ended, cards)

    def backfill(self):
        """The job reads its pages again, in date order, until a run finds everything known: no page is stored twice.
        (One is stored by a later run when the first took it for a repeat of a card that a later page then ended.) Pages
        without a date are left out: nothing tells one read twice from one that changed and changed back."""
        runs = sorted((p for p in self.proposals[-15:] if p[3] and p[5] is None), key=lambda p: p[3])
        stored, seen = None, set()
        while stored != (stored := _stored(self.conn)):
            for text, origin, loc, day, key, sup, quote in runs:
                if self.propose(_rows(self.conn), sup, day, key, text, origin, loc, quote) is not None:
                    page = normalize(text), loc, day
                    assert page not in seen, ("a backfill stored a page twice", page)
                    seen.add(page)
                self.check()

    # ------------------------------------------------------------ the owner
    def step(self):
        rnd, conn = self.rnd, self.conn
        rows = _rows(conn)
        op = rnd.choice(OPS)
        if op in ("prop", "propsup"):
            current = [r["id"] for r in rows if _cur(r)]
            if op == "propsup" and not current:
                return
            sup = rnd.choice(current) if op == "propsup" else None
            self.propose(rows, sup, origin=("assistant_proposal", False) if rnd.random() < 0.2 else ("owner_statement", True))
        elif op == "tie":  # another value of a current one's instant, or of its day (midnight, 10:00); the owner accepts it
            ids = [r["id"] for r in rows if r["review_status"] == "accepted" and _cur(r) and self.key.get(r["id"])]
            if ids:
                target = rnd.choice(ids)
                at = self.date[target]
                cid = self.propose(rows, None, rnd.choice([at, at[:10], at[:10] + "T10:00:00.000Z"]), self.key[target])
                if cid is not None and core.get(conn, cid)["review_status"] == "pending":
                    self.batches.append(batch := "hermes:tg1:b%d" % len(self.batches))
                    core.accept(conn, cid, now=self.now(), batch=batch)
                    self.file(cid)
        elif op == "again":  # a backfill says a live claim again: any origin, dated earlier, the same or later
            ids = [r["id"] for r in rows if _live(rows, r)]
            if ids:
                target = rnd.choice(ids)
                at = self.date[target]
                day = rnd.choice(DAYS + [at[:10], at[:10] + "T05:00:00.000Z", at])
                self.propose(rows, None, day, self.key.get(target), next(r for r in rows if r["id"] == target)["text"],
                             rnd.choice(ORIGINS))
        elif op == "rerun":  # the job re-runs any proposal it made: stored only when it is news by now (`repeats`); run
            # once more, it changes nothing, a shown date neither
            if self.proposals:
                text, origin, loc, day, key, sup, quote = rnd.choice(self.proposals)
                self.propose(rows, sup, day, key, text, origin, loc, quote)
                rows, shown = _rows(conn), core.timeline(conn)
                assert self.propose(rows, sup, day, key, text, origin, loc, quote) is None, "a re-run stored a claim"
                assert core.timeline(conn) == shown, "a second re-run changed a shown date"
        elif op == "accept":
            ids = [r["id"] for r in rows if r["review_status"] == "pending" and _cur(r)]
            ids += [r["id"] for r in rows if r["review_status"] == "accepted" and r["auto_accepted"]
                    and r["reviewed_at"] is None]
            if ids:
                self.batches.append(batch := "hermes:tg1:b%d" % len(self.batches))
                cid = rnd.choice(ids)
                core.accept(conn, cid, now=self.now(), batch=batch)
                if next(r for r in rows if r["id"] == cid)["review_status"] == "pending":
                    self.file(cid)  # not the review of an auto-added value: that keeps its place
        elif op == "reject":
            ids = [r["id"] for r in rows if r["review_status"] == "pending" and _cur(r)
                   or r["review_status"] == "accepted" and r["auto_accepted"] and r["reviewed_at"] is None]
            if ids:
                self.batches.append(batch := "hermes:tg1:b%d" % len(self.batches))
                cid = rnd.choice(ids)
                core.reject(conn, cid, now=self.now(), batch=batch)
                self.removed.add(cid)
        elif op == "edit":
            ids = [r["id"] for r in rows if _cur(r)]
            if ids:
                self.batches.append(batch := "hermes:tg1:b%d" % len(self.batches))
                old = rnd.choice(ids)
                cid = core.edit(conn, old, text=rnd.choice(WORDS + ["Lives in Brask (since December)."]),
                                now=self.now(), batch=batch)["id"]
                self.key[cid], self.sup[cid], self.edit_of[cid], self.date[cid] = \
                    self.key.get(old), old, old, self.date[old]
                if old in self.said_on:  # an edit keeps its value's date, and how it reads
                    self.said_on.add(cid)
                self.file(cid)
        elif op == "forget":
            ids = [r["id"] for r in rows if _cur(r) and r["review_status"] == "accepted"]
            if ids:
                cid = rnd.choice(ids)
                core.forget(conn, cid, rnd.choice(["wrong", ""]), now=self.now())
                self.removed.add(cid)
                self.forgotten.add(cid)
        elif op == "undo" and self.batches:
            out = core.undo_batch(conn, rnd.choice(self.batches), now=self.now())
            self.removed -= {r["id"] for r in out["results"] if r.get("undone") == "rejected"}
        elif op == "reopen":
            rows, stored = _rows(conn), _stored(conn)
            if rnd.random() < 0.5:  # left by a release that stored the ends, right or wrong
                for r in rows:
                    if r["review_status"] == "accepted" and r["superseded_by"] is not None:
                        conn.execute("UPDATE claims SET valid_to = ?, superseded_by = ? WHERE id = ?",
                                     (rnd.choice([r["valid_to"], self.now()]), r["superseded_by"], r["id"]))
                self.before_0007()
            self.reopen()
            assert (_rows(self.conn), _stored(self.conn)) == (rows, stored), "opening the ledger again changed a claim"

    def check(self):
        rows, stored = _rows(self.conn), _stored(self.conn)
        assert all(r["superseded_by"] is None and (r["valid_to"] is not None) == (i in self.forgotten)
                   for i, r in stored.items() if r["review_status"] == "accepted"), "an end or a successor is stored"
        current = {}
        for r in rows:
            if r["review_status"] == "accepted" and _cur(r) and self.key.get(r["id"]):
                current.setdefault(self.key[r["id"]], []).append(r["id"])
        assert all(len(ids) == 1 for ids in current.values()), ("two current values of one subject", current)
        recalled = {h["id"] for h in core.recall(self.conn, "lives brask quendorf ostrava", k=1000)}
        assert not recalled & self.removed, ("recalled what the owner dropped or forgot", recalled & self.removed)
        by_id = {r["id"]: r for r in rows}
        whole = core.timeline(self.conn)
        for cid in by_id:  # what a decision on one claim reads is what every reader of the ledger sees
            linked = core.timeline(self.conn, cid)
            assert (cid in linked) == (cid in whole) and linked.items() <= whole.items(), \
                ("one claim's subject reads otherwise than in the whole ledger", cid, linked)
        assert all(by_id[cid]["valid_from"] == said for cid, said in self.said.items()), \
            ("a 0.19 claim is not dated by when it was said", {c: by_id[c]["valid_from"] for c in self.said})
        assert {c: by_id[c]["subject_key"] for c in self.key} == self.key, "a stored subject key is not the one given"
        reworded = {old for e, old in self.edit_of.items() if by_id[e]["review_status"] == "accepted"}
        for members in self.subjects(by_id):
            rep = min(c for c in members if self.stands(by_id, c))
            assert {r["id"] for r in core.subject(self.conn, rep)} == members, \
                ("a subject joins through a claim that does not stand, or misses one that does", rep, members)
            values = [c for c in members if by_id[c]["review_status"] == "accepted" and c not in reworded]
            current = [c for c in values if _cur(by_id[c])]
            assert len(current) <= 1, ("two current values in one subject", current)
            if values:
                self.check_order(by_id, values, current)
                self.check_spans(by_id, values, current)
        unreviewed = {r["id"] for r in rows if r["auto_accepted"] and r["reviewed_at"] is None}
        in_core = set(compile_core(self.conn, budget_chars=100000)["claim_ids"])
        assert not in_core & (unreviewed | self.removed), ("unreviewed or removed in the core", in_core)

    def check_order(self, by_id, values, current):
        """The newest instant's value that no other value of its instant was filed over is current (unless the
        owner forgot it), and the past ones are listed newest first: by instant (a date is its midnight), and
        no value before one it was filed over. Two values never filed against each other (subjects joined
        later): the undated newest stands. A value the job named in `supersedes` (any wording) is replaced by
        the value naming it while that stands (not forgotten): it is never current then, and is listed after
        it; it is listed right after it when that one is placed at or before its date (`anchor`).
        Judged from the owner's filing (`over`) and the links the job gave, never from arrival or from how
        the ledger numbers it."""
        replacers = {v: self.replacers(values, v) for v in values}
        free = [c for c in values if not replacers[c]]
        newest = max(self.date[c] for c in free)
        top = [c for c in free if self.date[c] == newest]
        tops = [c for c in top if not any(self.beats(o, self.root(c)) for o in map(self.root, top))]
        if len(tops) > 1:  # never filed against each other (values of subjects the owner's links joined later):
            tops.sort(key=lambda c: self.filed[self.root(c)])  # the owner's actions imply the undated newest;
            undated = [c for c in tops if any(w in self.undated for w in self.wordings(c))]  # else any may stand
            tops = undated[-1:] or tops
        want = [c for c in tops if c not in self.forgotten]
        assert set(current) <= set(want) and (len(tops) > 1 or len(current) == len(want)), \
            ("the newest value of a subject is not the current one", values, tops, current)
        if current:
            expected = {c for c in values if c not in self.forgotten and c != current[0]}
            listed = [h["id"] for h in core.history(self.conn, current).get(current[0], [])]
            assert len(set(listed)) == len(listed) and set(listed) <= expected and (
                set(listed) == expected if len(expected) <= core.MAX_HISTORY_STEPS
                else len(listed) == core.MAX_HISTORY_STEPS), ("past values listed are not the subject's", expected, listed)
            full = [current[0], *listed]  # newest first
            for i, newer in enumerate(full):
                assert not replacers[newer] or any(r in full[:i] for r in replacers[newer]), \
                    ("a value is not listed after a value that replaces it", full)
                for older in full[i + 1:]:
                    top_n, top_o = self.anchor(replacers, newer), self.anchor(replacers, older)
                    if top_n is None or top_o is None:
                        continue  # two replacers: where it stands between them is not judged
                    if top_n == top_o:
                        assert older not in self.chain(replacers, newer), ("a value is listed before its replacement", full)
                    else:
                        assert self.date[top_n] >= self.date[top_o] and \
                            not self.beats(self.root(top_o), self.root(top_n)), \
                            ("past values are not listed newest first", full)

    def check_spans(self, by_id, values, current):
        """When each value held, as shown, from the model. Since: the earliest date the owner's verified words
        restated it to (any wording) that no other value reaches, else its own date. A value reaches it when it
        starts at or after that date and sorts before the value: dated before it, or of its instant and filed under
        it. Until: where the first of the values that sort after it is shown to start, never before its own since;
        only the current value has no end. Exact where the model fixes the order (no value placed beside a replacer
        dated before it, and every value of its instant filed against it); elsewhere one of those dates. A value
        whose one replacer is dated before it never held: it keeps its own date and ends there. The spans of the
        values that held never overlap. It reads "since" a stated day; when none was stated or restated, "said on" for the
        owner's chat words and "noted on" for the rest (a note, the assistant's words, an import). A forgotten value
        is shown nowhere and may sit in two subjects: its own span is not checked."""
        replacers = {v: self.replacers(values, v) for v in values}
        mates = {v: [w for w in values if w != v and self.date[w] == self.date[v]] for v in values}
        exact = all(self.anchor(replacers, v) == v and all(
            self.beats(self.root(v), self.root(m)) or self.beats(self.root(m), self.root(v)) for m in mates[v])
            for v in values)
        restated, since = {}, {}
        for v in values:
            start = self.date[v]
            floor = start if any(self.beats(self.root(v), self.root(m)) for m in mates[v]) else max(
                (self.date[w] for w in values if self.date[w] < start), default="")
            restated[v] = {d for c in self.family(v) for d in self.restated.get(c, ()) if floor < d < start}
            since[v] = min(restated[v] | {start})
        spans = []
        for v in (v for v in values if v not in self.forgotten):  # shown nowhere
            start, shown, until = self.date[v], by_id[v]["since"], by_id[v]["valid_to"]
            after = [since[w] for w in values if self.date[w] > start
                     or w in mates[v] and self.beats(self.root(w), self.root(v))]
            assert (until is None) == (v in current), ("a value ends, or does not, unlike the current one", v, until)
            if exact:
                assert (shown, until) == (since[v], max(min(after), since[v]) if after else None), \
                    ("a shown span is not the model's", v, since, after, shown, until)
            else:
                assert shown in restated[v] | {start}, ("shown since is no date the value was given", v, restated[v], shown)
                assert until is None or until >= shown, ("a past value ends before it began", v, shown, until)
            if len(replacers[v]) == 1 and self.date[replacers[v][0]] < start:  # two replacers: not judged (`anchor`)
                assert (shown, until) == (start, start), ("a value corrected to an earlier one still held", v, shown, until)
            if until != shown:
                spans.append((shown, until))
            said = any(w in self.said_on for w in self.family(v)) if shown == start \
                else not shown.endswith(MIDNIGHT)  # a restated time of day is no day either
            word = ("said on" if by_id[v]["origin"] == "owner_statement" else "noted on") if said else "since"
            assert core.dated(shown, by_id[v]["origin"]) == f"{word} {_on(shown)}", ("a start reads wrong", v, shown)
        spans.sort(key=lambda s: s[0])
        for (_, until), (after, _) in zip(spans, spans[1:]):
            assert until is not None and until <= after, ("two shown spans of one subject overlap", spans)

    def replacers(self, values, v):
        """The standing values (accepted, not forgotten) that named a wording of value `v` in `supersedes`."""
        return [s for s in values if s != v and s not in self.forgotten and self.sup[self.root(s)] in self.wordings(v)]

    def chain(self, replacers, v):
        """Every value that replaces `v`, directly or through others."""
        out, todo = set(), list(replacers[v])
        while todo:
            s = todo.pop()
            if s not in out:
                out.add(s)
                todo += replacers[s]
        return out

    def anchor(self, replacers, v):
        """Where `v` is placed: beside the value that replaces it when that one is placed at or before v's date
        (followed on), else itself; None when it has two replacers."""
        if len(replacers[v]) > 1:
            return None
        if not replacers[v]:
            return v
        top = self.anchor(replacers, replacers[v][0])
        return top if top is None or self.date[top] <= self.date[v] else v

    def beats(self, high, low):
        """`high` was filed over `low`, directly or through other values (some may have left since)."""
        seen, todo = set(), [high]
        while todo:
            v = todo.pop()
            if (v, low) in self.over:
                return True
            if v not in seen:
                seen.add(v)
                todo += [lo for hi, lo in self.over if hi == v]
        return False

    def root(self, cid):
        """The value `cid` words, by its first wording's id (an edit's original, back through the edits)."""
        return list(self.wordings(cid))[-1]

    def file(self, cid):
        """The owner's (or auto's) accept of `cid` files its value once among its instant's values, the ones
        accepted and the ones an undo returned to review (they were filed): over all of them when it was
        proposed with no date (any wording), names one of them (`replaces`, through any wording), or the
        instant's top value was forgotten; else under all of them. Never filed again."""
        by_id = {r["id"]: r for r in _rows(self.conn)}
        reworded = {old for e, old in self.edit_of.items() if by_id[e]["review_status"] == "accepted"}
        members = next(m for m in self.subjects(by_id) if cid in m)
        value = self.root(cid)
        if by_id[cid]["review_status"] != "accepted" or value in self.filed:
            return
        self.filed[value] = len(self.filed)
        mates = [c for c in members if self.date[c] == self.date[cid] and self.root(c) != value
                 and (by_id[c]["review_status"] == "accepted" and c not in reworded
                      or by_id[c]["review_status"] == "pending" and self.root(c) in self.filed)]
        named = set(self.replaces(cid))
        mate_roots = {self.root(m) for m in mates}
        tops = [m for m in mates if not any(self.beats(o, self.root(m)) for o in mate_roots)]
        if (any(w in self.undated for w in self.wordings(cid)) or not mates
                or any(w in named for m in mates for w in self.wordings(m))):
            above = True
        elif any(m in self.forgotten for m in tops):  # the instant's top value was forgotten
            if len(tops) > 1:
                return  # mates never filed against each other (subjects joined later): which is the top is not the owner's
            above = True
        else:
            above = False
        self.over |= {(value, m) if above else (m, value) for m in mate_roots}

    def repeats(self, rows, text, loc, day, at, sup):
        """Whether these words, said by `loc` as true on `day` (None: undated), repeat what the ledger holds: a current claim
        or, dated, a live value of that day, this source's card of that day which a newer one ended, or (unless they
        name a claim to correct, `sup`) the latest words of a past value memory shows for that day, not the day it ended."""
        by_id = {r["id"]: r for r in rows}
        for r in (r for r in rows if normalize(r["text"]) == normalize(text)):
            last = by_id[self.last(by_id, r["id"])]
            if _live(rows, last):
                if _cur(r) or day and _on(self.date[last["id"]]) == _on(at):
                    return True
                if day and sup is None and last is r and _on(r["since"]) <= _on(at) < _on(r["valid_to"]):
                    return True  # `check_spans` judges the dates shown
            elif day and r["evidence_locator"] == loc and self.sup[r["id"]] == sup and self.outlived(by_id, r["id"]) \
                    and _on(self.date[r["id"]]) == _on(at):
                return True
        return False

    def outlived(self, by_id, cid):
        """Whether `cid` was a card a newer one ended (`check_expired`), and that one, or the one it lost to itself, still
        waits: only then has the owner, reading what waits, not decided without it."""
        ended = by_id[cid]["review_status"] == "expired"
        while by_id[cid]["review_status"] == "expired":
            cid = by_id[cid]["superseded_by"]
        return ended and by_id[cid]["review_status"] == "pending"

    def family(self, cid):
        """Every wording of `cid`'s value: through the owner's edits back and forward (an undone edit too)."""
        out = {cid}
        while more := ({self.edit_of[c] for c in out if c in self.edit_of}
                       | {e for e, old in self.edit_of.items() if old in out}) - out:
            out |= more
        return out

    def wordings(self, cid):
        """`cid` and the wordings it reworded: naming any of them names the value."""
        yield cid
        while cid in self.edit_of:
            cid = self.edit_of[cid]
            yield cid

    def replaces(self, cid):
        """What the job named as replaced by `cid`, or by the pending claim an edit of `cid` reworded."""
        while self.sup[cid] is not None:
            yield self.sup[cid]
            cid = self.sup[cid] if cid in self.edit_of else None
            if cid is None:
                return

    def last(self, by_id, cid):
        """The newest wording of `cid`'s value, forward through the owner's edits that hold."""
        edit = next((e for e, old in self.edit_of.items() if old == cid and by_id[e]["review_status"] == "accepted"), None)
        return cid if edit is None else self.last(by_id, edit)

    def stands(self, by_id, cid):
        """The owner's memory holds the value `cid` words: its newest wording is accepted and not forgotten."""
        last = self.last(by_id, cid)
        return by_id[last]["review_status"] == "accepted" and last not in self.forgotten

    def subjects(self, by_id):
        """The model's subjects: claims that stand, joined by the keys and links the job and the owner
        gave, each with the claims they link to that do not stand (members, never joints): a value the owner
        forgot is a member with all its wordings, whichever of them links it."""
        stands = {c for c in by_id if self.stands(by_id, c)}
        parent = {c: c for c in stands}

        def find(c):
            while parent[c] != c:
                c = parent[c]
            return c

        by_key = {}
        for c in sorted(stands):
            for other in (by_key.setdefault(self.key[c], c) if self.key[c] else c, self.sup[c]):
                if other in stands:
                    parent[find(c)] = find(other)
        groups = {}
        for c in stands:
            groups.setdefault(find(c), set()).add(c)
        for c in set(by_id) - stands:
            last = self.last(by_id, c)
            for w in self.wordings(last) if last in self.forgotten else [c]:
                near = {by_key.get(self.key[w]), self.sup[w]} | {s for s in stands if self.sup[s] == w}
                for s in near & stands:
                    groups[find(s)].add(c)
        return list(groups.values())


@pytest.mark.parametrize("seed", range(SEEDS))
def test_every_step_keeps_the_ledgers_rules(tmp_path, seed, zone):
    zone(["Europe/Berlin", "America/Los_Angeles", "UTC"][seed % 3])  # a day is the server's day
    walk = Walk(seed, tmp_path / "ledger.db")
    try:
        for _ in range(walk.rnd.randint(0, 4)):
            walk.legacy()
        walk.upgrade()
        walk.check()
        for _ in range(STEPS):
            try:
                walk.step()
            except LedgerRejected:
                pass
            walk.check()
        walk.backfill()
    finally:
        walk.conn.close()
