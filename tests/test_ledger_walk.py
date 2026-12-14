"""Random walks over the ledger: the nightly job proposes, the owner reviews, edits, forgets, undoes,
pending claims expire, and the rules are checked after every step.

Why a walk: named cases missed this class three times (dated-memories r6 to r8). Each failure needed
several actions in a row (an edit, then an undo, then a rerun from another message, ...), more
orders than a table can list.

The checks come from a model of what the owner and the job did, kept here (the keys they gave,
the links they made, what the owner dropped or forgot), and from the rows' plain state, never from
the ledger's own queries. Each walk starts with a ledger as quoth 0.19 left it (claims dated by
their acceptance) and opens it again now and then. The job also says live claims again from any origin
with an earlier, the same or a later date (a backfill), re-runs earlier proposals, and words a live claim's quote
of its source anew (in Russian, of its kind or another): one quote of one source is never a second memory.

The gate runs SEEDS walks (a few seconds). Nightly, run the full count:
QUOTH_WALK_SEEDS=2000 pytest tests/test_ledger_walk.py
"""
from __future__ import annotations

from datetime import datetime, timedelta
import os
import random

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
# The same quote in other words: what the nightly job proposes again from a message Sera already cited.
REWORDS = ["Живёт в Браске.", "Живёт в Квендорфе.", "Ari's home is Ostrava."]
OPS = ["prop"] * 5 + ["propsup", "propsup", "tie", "restate", "restate", "rerun", "reword", "reword", "correct", "agree", "accept",
                      "reject", "edit", "forget", "undo", "undo_auto", "expire", "reopen"]
# Who says it: (origin, verified). Only the owner's verified words restate a date.
ORIGINS = [("owner_statement", True), ("owner_note", True), ("owner_note", False), ("assistant_proposal", False),
           ("imported", False)]
END = "9999"  # an open end


def _tied(a, b):
    """Two dates the owner must tell apart: one instant, or one day of which either is only a date (midnight)."""
    return a == b or (a[:10] == b[:10] and "T00:00:00.000Z" in (a[10:], b[10:]))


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
    return [dict(r) for r in conn.execute("SELECT * FROM claims ORDER BY id")]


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
        # The dates the owner's verified words restated each claim to (on the claim the no-op matched), and
        # every proposal the job made, to re-run: (text, (origin, verified), locator, day, key, supersedes, quote, kind).
        self.restated, self.proposals = {}, []
        self.cite = {}  # claim -> (quote, locator, kind) the job gave it (an edit keeps its original's), when quoted

    def now(self):
        self.clock += timedelta(hours=1)
        return self.clock.strftime("%Y-%m-%dT%H:00:00.000Z")

    # ------------------------------------------------------------ quoth 0.19
    def legacy(self):
        """A claim or an edit as 0.19 left it: valid_from is the instant it was accepted."""
        rnd, conn = self.rnd, self.conn
        said = "%sT08:00:00.000Z" % rnd.choice(DAYS[:-1])
        accepted = (datetime.fromisoformat(said[:19]) + timedelta(days=rnd.randint(1, 8))).strftime(
            "%Y-%m-%dT%H:00:00.000Z")
        standing = [r for r in _rows(conn) if r["id"] in self.said and _cur(r) and r["review_status"] == "accepted"]
        if standing and rnd.random() < 0.3:
            old = rnd.choice(standing)
            cid = core.edit(conn, old["id"], text=rnd.choice(WORDS) + " (edited)", now=accepted)["id"]
            self.key[cid], self.said[cid], self.cite[cid] = self.key[old["id"]], self.said[old["id"]], self.cite[old["id"]]
            self.sup[cid] = self.edit_of[cid] = old["id"]
            self.date[cid] = self.date[old["id"]]
        else:
            key = rnd.choice(KEYS)
            # Words of their own: 0.19 had no restatement, and today's would record one on a 0.19 claim said again.
            out = core.propose(conn, text=rnd.choice(WORDS) + " (0.19 #%d)" % len(self.said), kind="identity",
                               origin="owner_statement", proposer="job", evidence_quote="q",
                               evidence_locator="hermes:tg0:%d" % len(self.said), verifier=lambda l, q: True,
                               subject_key=key, now=said)
            cid = out["claim"]["id"]
            core.accept(conn, cid, now=accepted)
            self.key[cid], self.said[cid], self.date[cid], self.sup[cid] = key, said, said, None
            self.cite[cid] = ("q", "hermes:tg0:%d" % (len(self.said) - 1), "identity")
        conn.execute("UPDATE claims SET valid_from = ? WHERE id = ?", (accepted, cid))  # what 0.19's _accept wrote
        conn.execute("PRAGMA user_version = 0")  # nor did 0.19 mark the redate as run

    def reopen(self):
        before = _rows(self.conn)
        self.conn.close()
        self.conn = core.open_ledger(self.path)
        return before

    def upgrade(self):
        """Open the ledger 0.19 left: the values of each instant are filed in the order they stood, the current one last."""
        by_id = {r["id"]: r for r in self.reopen()}
        reworded = {old for e, old in self.edit_of.items() if by_id[e]["review_status"] == "accepted"}
        for members in self.subjects(by_id, reworded):
            values = [c for c in members if by_id[c]["review_status"] == "accepted" and c not in reworded]
            stood = sorted(values, key=lambda c: (_cur(by_id[c]), self.date[c], self.root(c)))
            for i, lo in enumerate(stood):
                for hi in stood[i + 1:]:
                    if self.date[lo] == self.date[hi]:
                        self.over.add((self.root(hi), self.root(lo)))
                self.filed.setdefault(self.root(lo), len(self.filed))

    # ------------------------------------------------------------ the job
    def propose(self, rows, sup, day=False, key=False, text=None, origin=("owner_statement", True), loc=None,
                quote=None, kind="identity"):
        """The job proposes; `day`, `key`, `text` and `loc` default to random ones, `quote` (the owner's verified
        words only) to the text. Returns the stored claim's id."""
        rnd = self.rnd
        text, loc = text or rnd.choice(WORDS), loc or rnd.choice(LOCS)
        day, key = rnd.choice(DAYS) if day is False else day, rnd.choice(KEYS) if key is False else key
        (origin, verified), now = origin, self.now()
        quote = (quote or text) if verified else quote  # an agreement's quote is recorded, not verified
        self.proposals.append((text, (origin, verified), loc, day, key, sup, quote, kind))
        out = core.propose(self.conn, text=text, kind=kind, origin=origin, proposer="job",
                           evidence_quote=quote, evidence_locator=loc,
                           verifier=(lambda l, q: True) if verified else None, subject_key=key, valid_from=day,
                           supersedes=sup, auto=verified and rnd.random() < 0.8, now=now)
        after = _rows(self.conn)
        words = normalize(text)
        at = day if day and "T" in day else "%sT00:00:00.000Z" % day if day else now  # a date is its midnight
        # Live claims the job gave this quote of this source: one of the proposal's kind is the same memory.
        # Only the owner's verified words match, and a correction naming the claim (or its wordings) repeats nothing.
        cited = [r for r in rows if quote and verified and _live(rows, r) and r["id"] in self.cite
                 and r["id"] not in (self.family(sup) if sup is not None else ())
                 and (normalize(self.cite[r["id"]][0]), self.cite[r["id"]][1]) == (normalize(quote), loc)]
        same_kind = [r["id"] for r in cited if self.cite[r["id"]][2] == kind]
        if out["decision"] == "noop_duplicate":
            assert after == rows, "a no-op changed or stored a claim"  # a restatement too: no date moves
            target = out["claim"]["id"]
            assert _live(rows, next(r for r in rows if r["id"] == target)), ("a no-op onto a claim that no longer stands", target)
            assert [c["id"] for c in out["closest"]] == [target], ("a no-op's closest does not name what it repeats", out)
            if not self.repeats(rows, text, day):  # not the same words: the same quote of the same source, reworded
                assert target in same_kind, \
                    ("a no-op without the same words or a live claim's quote of this source and kind", target, cited, out)
            history = [r for r in rows if (normalize(r["text"]) == words or r["evidence_locator"] == loc)
                       and not _live(rows, r)]  # what an auto-add may not have: neither may a restatement
            earlier = verified and not history and at < self.date[target]  # the owner's words: it held before its date
            assert out.get("restated") == (at if earlier else None), \
                ("a restatement not recorded as the origin and dates say", target, origin, verified, at, out)
            if earlier:
                self.restated.setdefault(target, []).append(at)
            return None
        assert len(after) == len(rows) + 1, "a proposal stored no claim, or more than one"
        assert not any(normalize(r["text"]) == words and _live(rows, r) and (
            _cur(r) or day and (r["valid_from"] or "")[:10] == at[:10]) for r in rows), \
            "the same words as a live current claim, or a live value of their day (a past one too), did not no-op"
        assert not same_kind, ("a live claim's quote of this source stored again as a second memory", same_kind)
        if out["auto_accepted"]:
            assert not cited, ("auto-added the quote of a source a live claim of another kind holds", cited)
            history = [r for r in rows if (normalize(r["text"]) == words or r["evidence_locator"] == loc)
                       and not _live(rows, r)]
            assert not history, ("auto-added words or a source with a history", history)
            assert out["claim"]["reviewed_at"] is None
            if key and sup is None:  # a tie is never settled by arrival: a value of the instant (or of a date-only day) waits for review
                tied = [r["id"] for r in rows if r["review_status"] == "accepted" and _cur(r)
                        and self.key.get(r["id"]) == key and _tied(self.date[r["id"]], at)]
                assert not tied, ("auto-added at the instant of the subject's current value", tied)
        cid = out["claim"]["id"]
        self.key[cid] = key if key or sup is None else self.key.get(sup)
        self.sup[cid], self.date[cid] = sup, at
        if quote and verified:
            self.cite[cid] = (quote, loc, kind)
        if day in (None, now):  # a time equal to the instant it was recorded cannot be told from no date
            self.undated.add(cid)
        if out["auto_accepted"]:
            self.file(cid)
        return cid

    # ------------------------------------------------------------ the owner
    def step(self):
        rnd, conn = self.rnd, self.conn
        rows = _rows(conn)
        op = rnd.choice(OPS)
        if op in ("prop", "propsup"):
            current = [r["id"] for r in rows if _cur(r)]
            if op == "propsup" and not current:
                return
            self.propose(rows, rnd.choice(current) if op == "propsup" else None)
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
        elif op == "restate":  # a backfill says a live claim again: any origin, dated earlier, the same or later
            ids = [r["id"] for r in rows if _live(rows, r)]
            if ids:
                target = rnd.choice(ids)
                at = self.date[target]
                day = rnd.choice(DAYS + [at[:10], at[:10] + "T05:00:00.000Z", at])
                self.propose(rows, None, day, self.key.get(target), next(r for r in rows if r["id"] == target)["text"],
                             rnd.choice(ORIGINS))
        elif op == "rerun":  # the job re-runs a source day: a proposal whose claim, or the claim it repeated, stands
            # and is current or of that day stores nothing; run once more, it changes nothing, a shown date neither
            redo = [p for p in self.proposals if self.repeats(rows, p[0], p[3])]
            if redo:
                text, origin, loc, day, key, sup, quote, kind = rnd.choice(redo)
                assert self.propose(rows, sup, day, key, text, origin, loc, quote, kind) is None, "a re-run stored a claim"
                rows, shown = _rows(conn), core.spans(conn, [r["id"] for r in rows])
                assert self.propose(rows, sup, day, key, text, origin, loc, quote, kind) is None, "a re-run stored a claim"
                assert core.spans(conn, [r["id"] for r in rows]) == shown, "a second re-run changed a shown date"
        elif op == "reword":  # the nightly job words a live claim's quote of its source anew: of its kind, or another
            ids = [r["id"] for r in rows if _live(rows, r) and r["id"] in self.cite]
            if ids:
                target = rnd.choice(ids)
                quote, loc, kind = self.cite[target]
                at = self.date[target]
                self.propose(rows, None, rnd.choice(DAYS + [at[:10], at]), rnd.choice([self.key.get(target), *KEYS]),
                             rnd.choice(REWORDS), rnd.choice(ORIGINS[:2]), loc,
                             rnd.choice([quote, quote.upper() + "!", " %s. " % quote]),
                             kind if rnd.random() < 0.7 else "preference")
        elif op == "correct":  # a correction of a live claim cites the very quote and source the claim cites
            ids = [r["id"] for r in rows if _cur(r) and r["id"] in self.cite]
            if ids:
                target = rnd.choice(ids)
                quote, loc, kind = self.cite[target]
                self.propose(rows, target, rnd.choice(DAYS), self.key.get(target), rnd.choice(WORDS + REWORDS),
                             rnd.choice(ORIGINS[:2]), loc, quote, kind)
        elif op == "agree":  # "yes, do both": the assistant's proposals cite one agreement; one kind, any words;
            loc = rnd.choice(LOCS)  # the owner's own proposal of those words is no repeat of them either
            for origin in [("assistant_proposal", False)] * 2 + [("owner_statement", True)]:
                self.propose(rows, None, rnd.choice(DAYS), rnd.choice(KEYS), rnd.choice(WORDS + REWORDS), origin, loc,
                             "yes, do both of those")
                rows = _rows(conn)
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
                if old in self.cite:
                    self.cite[cid] = self.cite[old]  # an edit keeps its original's quote and source
                self.key[cid], self.sup[cid], self.edit_of[cid], self.date[cid] = \
                    self.key.get(old), old, old, self.date[old]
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
        elif op == "undo_auto":
            ids = [r["id"] for r in rows if r["auto_accepted"]]
            if ids:
                core.undo_auto_accept(conn, rnd.choice(ids), now=self.now())
        elif op == "expire":
            self.clock += timedelta(days=31)
            core.expire_pending(conn, now=self.now())
        elif op == "reopen":
            assert self.reopen() == _rows(self.conn), "opening the ledger again changed a claim"

    def check(self):
        rows = _rows(self.conn)
        current = {}
        for r in rows:
            if r["review_status"] == "accepted" and _cur(r) and self.key.get(r["id"]):
                current.setdefault(self.key[r["id"]], []).append(r["id"])
        assert all(len(ids) == 1 for ids in current.values()), ("two current values of one subject", current)
        recalled = {h["id"] for h in core.recall(self.conn, "lives brask quendorf ostrava", k=1000)}
        assert not recalled & self.removed, ("recalled what the owner dropped or forgot", recalled & self.removed)
        by_id = {r["id"]: r for r in rows}
        assert all(by_id[cid]["valid_from"] == said for cid, said in self.said.items()), \
            ("a 0.19 claim is not dated by when it was said", {c: by_id[c]["valid_from"] for c in self.said})
        assert {c: by_id[c]["subject_key"] for c in self.key} == self.key, "a stored subject key is not the one given"
        reworded = {old for e, old in self.edit_of.items() if by_id[e]["review_status"] == "accepted"}
        for members in self.subjects(by_id, reworded):
            rep = min(c for c in members if self.stands(by_id, reworded, c))
            assert {r["id"] for r in core.subject(self.conn, rep)} == members, \
                ("a subject joins through a claim that does not stand, or misses one that does", rep, members)
            values = [c for c in members if by_id[c]["review_status"] == "accepted" and c not in reworded]
            current = [c for c in values if _cur(by_id[c])]
            assert len(current) <= 1, ("two current values in one subject", current)
            if values:
                self.check_order(by_id, values, current)
                self.check_spans(values)
            for c in values:  # a past value never ends before it began
                r = by_id[c]
                assert r["superseded_by"] is None or r["valid_to"] >= r["valid_from"], \
                    ("a past value ends before it began", c, r["valid_from"], r["valid_to"])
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

    def check_spans(self, values):
        """When each value held, as shown (`core.spans`), from the model: since the earliest date the owner's verified
        words restated it to (any wording) that no other value reaches, else since its own date. A value reaches it
        when it starts at or after that date and sorts before the value: dated before it, or of its instant and filed
        under it. Exact where the model fixes the order (no value placed beside a replacer dated before it, and every
        value of its instant filed against it); elsewhere one of those dates (one placed by a correction keeps its
        own). A past value ends at its stored end or
        where the next value is shown to start; the spans of values the owner did not forget never overlap. A
        forgotten value is shown nowhere and may sit in two subjects: its own span is not checked."""
        shown = core.spans(self.conn, values)
        assert set(shown) == set(values), ("a value has no shown span", values, shown)
        replacers = {v: self.replacers(values, v) for v in values}
        exact = all(self.anchor(replacers, v) == v for v in values)
        for v in (v for v in values if v not in self.forgotten):  # shown nowhere
            start, me = self.date[v], self.root(v)
            mates = [self.root(w) for w in values if w != v and self.date[w] == start]
            floor = start if any(self.beats(me, m) for m in mates) else max(
                (self.date[w] for w in values if self.date[w] < start), default="")
            dates = sorted({d for c in self.family(v) for d in self.restated.get(c, ()) if floor < d < start})
            since = shown[v][0]
            if exact and all(self.beats(me, m) or self.beats(m, me) for m in mates):
                assert since == (dates or [start])[0], ("shown since is not the model's", v, start, dates, shown[v])
            else:
                assert since in dates + [start], ("shown since is no date the value was given", v, dates, shown[v])
            assert since <= start and (shown[v][1] is None or shown[v][1] <= self.end(v)), ("a shown span outgrows its own", v, shown[v])
        if exact:
            spans = sorted((since, until or END) for since, until in (shown[v] for v in values if v not in self.forgotten))
            for (_, until), (since, _) in zip(spans, spans[1:]):
                assert until <= since, ("two shown spans of one subject overlap", spans)

    def end(self, v):
        """The stored end of value `v` (any of its wordings that holds it)."""
        return next(r["valid_to"] for r in _rows(self.conn) if r["id"] == v) or END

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
        members = next(m for m in self.subjects(by_id, reworded) if cid in m)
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

    def repeats(self, rows, text, day):
        """Words `text` of `day` said again now repeat a live claim: they are a current claim's, or a live value's
        (followed through the owner's accepted edits) of that day."""
        by_id = {r["id"]: r for r in rows}
        for r in rows:
            if normalize(r["text"]) != normalize(text):
                continue
            last = r
            while (e := next((e for e in rows if e["proposer"] == "review_edit" and e["supersedes"] == last["id"]
                              and e["review_status"] == "accepted"), None)) is not None:
                last = e
            if _live(rows, by_id[last["id"]]) and (_cur(r) or day and last["valid_from"][:10] == day[:10]):
                return True
        return False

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

    def stands(self, by_id, reworded, cid):
        """Accepted and not forgotten, or a wording the owner's accepted edit replaced."""
        return by_id[cid]["review_status"] == "accepted" and cid not in self.forgotten or cid in reworded

    def subjects(self, by_id, reworded):
        """The model's subjects: claims that stand, joined by the keys and links the job and the owner
        gave, each with the claims they link to that do not stand (members, never joints)."""
        stands = {c for c in by_id if self.stands(by_id, reworded, c)}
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
            near = {by_key.get(self.key[c]), self.sup[c]} | {s for s in stands if self.sup[s] == c}
            for s in near & stands:
                groups[find(s)].add(c)
        return list(groups.values())


@pytest.mark.parametrize("seed", range(SEEDS))
def test_every_step_keeps_the_ledgers_rules(tmp_path, seed):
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
    finally:
        walk.conn.close()
