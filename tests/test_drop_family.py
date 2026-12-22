"""Dropping a reviewed memory leaves its confirmed duplicates dropped, and names them.

The family of a dropped claim is every claim the owner confirmed as its copy (rejected as a
duplicate of a member), transitively. Synthetic claims only."""
from __future__ import annotations

from quoth.ledger import core
from test_guided_review import T0, _seed, assistant_replies, ledger, say, state_db  # noqa: F401 (fixtures)
from test_sidecar import _call, provider, served, snapshot_db  # noqa: F401 (fixtures)


def _snapshot(conn) -> tuple[list[tuple], int]:
    """Every claim row and the event count: what 'zero writes' compares."""
    claims = [tuple(r) for r in conn.execute("SELECT * FROM claims ORDER BY id")]
    return claims, conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]


def _status(conn, *ids) -> list[str]:
    return [core.get(conn, cid)["review_status"] for cid in ids]


def _turn(state_db, reply):
    """The owner's next reply, opening a new turn."""
    assistant_replies(state_db)
    return say(state_db, reply)


def _confirm(provider, state_db, copies, target, reply="ok"):
    """Presort `copies` as duplicates of `target` (suggested accept) and apply them on the owner's ok."""
    _call(provider, "review_claims", action="suggest", id=target, suggestion="accept", kind="taste")
    for cid in copies:
        _call(provider, "review_claims", action="suggest", id=cid, suggestion="duplicate", duplicate_of=target)
    _turn(state_db, reply)
    out = _call(provider, "review_claims", action="apply", ids=list(copies), approval_quote=reply)
    assert [r["review_status"] for r in out["results"]] == ["rejected"] * len(copies), out


def _taste(conn, text):
    """A pending claim with a kind already set: accepting it is a plain accept, not an edit."""
    return core.propose(conn, text=text, kind="taste", origin="assistant_proposal", proposer="assistant",
                        now=T0)["claim"]["id"]


def test_drop_takes_its_confirmed_copies_and_their_copies(provider, served, state_db):
    app, _ = served
    with app.lock:
        x, c1, c2, d, s = _seed(app.conn, "Original X.", "Copy one of X.", "Copy two of X.",
                                "Copy of copy one.", "Similar to X.")
        u = _taste(app.conn, "Unrelated fact.")
    _confirm(provider, state_db, [d], c1)  # D folds into C1 while C1 is still meant to stay
    _confirm(provider, state_db, [c1, c2], x)  # then C1 and C2 fold into X
    _call(provider, "review_claims", action="suggest", id=u, suggestion="accept")
    _call(provider, "review_claims", action="apply", ids=[u], approval_quote="ok")
    # S is only suggested as X's duplicate: not a confirmation, so it stays pending.
    _call(provider, "review_claims", action="suggest", id=s, suggestion="duplicate", duplicate_of=x)
    with app.lock:
        accepted_before = core.get(app.conn, u)
        assert accepted_before["review_status"] == "accepted" and accepted_before["current"]
        _, events_before = _snapshot(app.conn)
    reply = "ok, drop 1"
    locator = _turn(state_db, reply)
    out = _call(provider, "review_claims", action="reject", ids=[x], approval_quote=reply)
    assert out["errors"] == [] and out["results"][0]["review_status"] == "rejected"
    assert out["results"][0]["family"] == {"ids": [c1, c2, d]}
    with app.lock:
        assert _status(app.conn, x, c1, c2, d) == ["rejected"] * 4
        assert _status(app.conn, s) == ["pending"]
        assert core.get(app.conn, u) == accepted_before  # an unrelated accepted claim is untouched
        assert _snapshot(app.conn)[1] == events_before + 1  # only X's own rejection was written
        assert core.batch_used(app.conn, locator)["decisions"] == 1


def test_copies_that_name_each_other_end(ledger):
    x, a, b = _seed(ledger, "Original X.", "Copy A.", "Copy B.")
    for cid, target in ((a, x), (b, a), (x, b)):
        out = core.reject(ledger, cid, duplicate_of=target)
    assert out["family"] == {"ids": [a, b]}


def test_a_copy_an_older_release_restored_stays_in_review_until_dropped_by_itself(ledger):
    # Before 0.18.1 the owner's drop of X returned its copy to review. X dropped again leaves the copy there.
    x, copy = _seed(ledger, "Original X.", "Copy of X.")
    core.reject(ledger, copy, duplicate_of=x)
    core._restore_duplicates_of(ledger, x, "owner", T0)
    assert core.reject(ledger, x)["family"] == {"ids": []} and _status(ledger, copy) == ["pending"]
    core.reject(ledger, copy)
    assert _status(ledger, x, copy) == ["rejected", "rejected"]
