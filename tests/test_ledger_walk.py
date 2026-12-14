"""Random walks over the ledger: the nightly job proposes, the owner reviews, edits, forgets, undoes,
pending claims expire, and the rules are checked after every step.

Why a walk: named cases missed this class three times (dated-memories r6 to r8). Each failure needed
several actions in a row (an edit, then an undo, then a rerun from another message, ...), more
orders than a table can list.

The checks come from a model of what the owner and the job did, kept here (the keys they gave,
the links they made, what the owner dropped or forgot), and from the rows' plain state, never from
the ledger's own queries. Each walk starts with a ledger as quoth 0.19 left it (claims dated by
their acceptance) and opens it again now and then.

The gate runs SEEDS walks (a few seconds). Nightly, run the full count:
QUOTH_WALK_SEEDS=2000 pytest tests/test_ledger_walk.py
"""
from __future__ import annotations

from datetime import datetime, timedelta
import os
import random

import pytest

from quoth.ledger import core
from quoth.ledger.core import LedgerRejected, normalize

SEEDS = int(os.environ.get("QUOTH_WALK_SEEDS", "40"))
STEPS = 60
WORDS = ["Lives in Brask.", "Lives in Quendorf.", "Lives in Ostrava.", "lives in brask!"]
LOCS = ["hermes:tg1:1", "hermes:tg1:2", "hermes:tg1:3", "hermes:tg1:4"]
DAYS = ["2026-12-0%d" % d for d in range(1, 6)] + [None]  # None: undated, true since proposed
KEYS = ["city", "city", "home", None]
OPS = ["prop"] * 5 + ["propsup", "propsup", "accept", "reject", "edit", "forget", "undo", "undo_auto",
                      "expire", "reopen"]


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
            self.key[cid], self.said[cid] = self.key[old["id"]], self.said[old["id"]]
        else:
            key = rnd.choice(KEYS)
            out = core.propose(conn, text=rnd.choice(WORDS) + " (0.19)", kind="identity", origin="owner_statement",
                               proposer="job", evidence_quote="q", evidence_locator="hermes:tg0:%d" % len(self.said),
                               verifier=lambda l, q: True, subject_key=key, now=said)
            cid = out["claim"]["id"]
            if out["decision"] == "noop_duplicate":
                return
            core.accept(conn, cid, now=accepted)
            self.key[cid], self.said[cid] = key, said
        conn.execute("UPDATE claims SET valid_from = ? WHERE id = ?", (accepted, cid))  # what 0.19's _accept wrote
        conn.execute("PRAGMA user_version = 0")  # nor did 0.19 mark the redate as run

    def reopen(self):
        before = _rows(self.conn)
        self.conn.close()
        self.conn = core.open_ledger(self.path)
        return before

    # ------------------------------------------------------------ the job
    def propose(self, rows, sup):
        rnd = self.rnd
        text, loc, day, key = rnd.choice(WORDS), rnd.choice(LOCS), rnd.choice(DAYS), rnd.choice(KEYS)
        out = core.propose(self.conn, text=text, kind="identity", origin="owner_statement", proposer="job",
                           evidence_quote="q", evidence_locator=loc, verifier=lambda l, q: True,
                           subject_key=key, valid_from=day, supersedes=sup, auto=rnd.random() < 0.8, now=self.now())
        after = _rows(self.conn)
        words = normalize(text)
        if out["decision"] == "noop_duplicate":
            assert len(after) == len(rows), "a no-op stored a claim"
            target = next(r for r in rows if r["id"] == out["claim"]["id"])
            assert _live(rows, target), ("a no-op onto a claim that no longer stands", target)
            return
        assert len(after) == len(rows) + 1, "a proposal stored no claim, or more than one"
        assert not any(normalize(r["text"]) == words and _cur(r) and _live(rows, r) for r in rows), \
            "a live current same fact did not no-op"
        if out["auto_accepted"]:
            history = [r for r in rows if (normalize(r["text"]) == words or r["evidence_locator"] == loc)
                       and not _live(rows, r)]
            assert not history, ("auto-added words or a source with a history", history)
            assert out["claim"]["reviewed_at"] is None
        cid = out["claim"]["id"]
        self.key[cid] = key if key or sup is None else self.key.get(sup)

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
        elif op == "accept":
            ids = [r["id"] for r in rows if r["review_status"] == "pending" and _cur(r)]
            ids += [r["id"] for r in rows if r["review_status"] == "accepted" and r["auto_accepted"]
                    and r["reviewed_at"] is None]
            if ids:
                self.batches.append(batch := "hermes:tg1:b%d" % len(self.batches))
                core.accept(conn, rnd.choice(ids), now=self.now(), batch=batch)
        elif op == "reject":
            ids = [r["id"] for r in rows if r["review_status"] in ("pending", "accepted")]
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
                self.key[cid] = self.key.get(old)
        elif op == "forget":
            ids = [r["id"] for r in rows if _cur(r) and r["review_status"] == "accepted"]
            if ids:
                cid = rnd.choice(ids)
                core.forget(conn, cid, rnd.choice(["wrong", ""]), now=self.now())
                self.removed.add(cid)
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


@pytest.mark.parametrize("seed", range(SEEDS))
def test_every_step_keeps_the_ledgers_rules(tmp_path, seed):
    walk = Walk(seed, tmp_path / "ledger.db")
    try:
        for _ in range(walk.rnd.randint(0, 4)):
            walk.legacy()
        walk.reopen()
        walk.check()
        for _ in range(STEPS):
            try:
                walk.step()
            except LedgerRejected:
                pass
            walk.check()
    finally:
        walk.conn.close()
