"""The core: reviewed corrections, then a scheduled job's picks (or, before any
pick, the other reviewed claims); the pick's input pages and its health. Invented claims only."""
from __future__ import annotations

import math

import pytest

from quoth.ledger import core
from quoth.ledger.compile import (HEADER, PICKED, compile_core, core_input, memory_stamp, pick,
                                  picks, picks_health)
from test_guided_review import T0, ledger, state_db  # noqa: F401 (fixtures)
from test_sidecar import _call, provider, served, snapshot_db  # noqa: F401 (fixtures)

DAY = T0[:10]


def _reviewed(conn, text, kind="taste", **kw):
    cid = core.propose(conn, text=text, kind=kind, origin="assistant_proposal", proposer="t", now=T0,
                       **kw)["claim"]["id"]
    core.accept(conn, cid, now=T0)
    return cid


def _auto(conn, text, kind="taste", key=None, valid_from="2026-09-01"):
    """Added from the owner's verified words, not reviewed yet."""
    out = core.propose(conn, text=text, kind=kind, origin="owner_statement", proposer="t",
                       evidence_quote=text, evidence_locator=f"hermes:tg1:{text}",
                       verifier=lambda loc, q: True, subject_key=key, valid_from=valid_from, auto=True, now=T0)
    assert out["auto_accepted"]
    return out["claim"]["id"]


def _pick(conn, ids, **kw):
    """What the nightly job does when nothing changes while it runs: it sends back the stamp it read."""
    return pick(conn, ids, memory_stamp(conn), actor="assistant:cron", **kw)


def _lines(text):
    return [line for line in text.splitlines() if line.startswith("- ")]


# ------------------------------------------------------------------ compile

def test_without_picks_the_core_is_every_reviewed_claim_but_consent(ledger):
    taste = _reviewed(ledger, "Likes green tea.")
    _reviewed(ledger, "May book trains without asking.", "consent")  # belongs in a skill
    ident = _reviewed(ledger, "Lives in Quendorf.", "identity")
    fix = _reviewed(ledger, "Is not a vegetarian.", "correction")
    _auto(ledger, "Plays the cello.")  # unreviewed: waits for the owner, or for a pick
    _reviewed(ledger, "Ran 5 km on Sunday.", "episode")  # episodes stay in recall
    out = compile_core(ledger)
    assert out["claim_ids"] == [fix, ident, taste]  # (kind order; id)
    assert out["text"].startswith(HEADER) and out["limit"] == 4800  # the owner's 4,800 characters
    assert _lines(out["text"])[0] == f"- Is not a vegetarian. (noted on {DAY}) [inferred]"
    assert "trains" not in out["text"] and "Consent" not in out["text"]
    assert "cello" not in out["text"] and "5 km" not in out["text"]


def test_the_header_says_plainly_what_each_marker_means(ledger):
    # D-2410 a: an auto-added line is the assistant's summary of the owner's words, not the owner's
    # reviewed words; the header names exactly the markers the lines carry.
    owner = core.propose(ledger, text="Name: Platypus.", kind="identity", origin="owner_note", proposer="t",
                         evidence_locator="ME/n.md", now=T0)["claim"]["id"]
    core.accept(ledger, owner, now=T0)
    inferred = _reviewed(ledger, "Likes green tea.")
    unreviewed = _auto(ledger, "Plays the cello.")
    _pick(ledger, [owner, inferred, unreviewed])
    lines = _lines(compile_core(ledger)["text"])
    assert lines == [f"- Name: Platypus. (noted on {DAY})", f"- Likes green tea. (noted on {DAY}) [inferred]",
                     "- Plays the cello. (since 2026-09-01) [unreviewed]"]
    assert "Unmarked lines were reviewed by the owner." in HEADER
    assert "[unreviewed]: your summary of the owner's words (the quote was checked, the wording was not)." in HEADER
    assert "[inferred]: your inference, reviewed by the owner." in HEADER
    assert "stated in the owner's own words" not in HEADER


def test_picks_follow_corrections_in_pick_order_as_stored(ledger):
    fix = _reviewed(ledger, "Is not a vegetarian.", "correction")
    unpicked = _reviewed(ledger, "Likes green tea.")
    cello = _auto(ledger, "Plays the cello.")
    city = _reviewed(ledger, "Lives in Quendorf.", "identity")
    walk = _reviewed(ledger, "Walks every morning.", "preference")
    _pick(ledger, [walk, cello, city])
    out = compile_core(ledger)
    # Ids in block order (grouped by kind); within a kind, the pick's order.
    assert out["claim_ids"] == [fix, city, walk, cello] and unpicked not in out["claim_ids"]
    assert "- Plays the cello. (since 2026-09-01) [unreviewed]" in _lines(out["text"])
    assert compile_core(ledger, picked=[cello, walk])["claim_ids"] == [fix, walk, cello]


def test_the_budget_cuts_picks_from_the_end(ledger):
    fix = _reviewed(ledger, "Is not a vegetarian.", "correction")
    picked = [_reviewed(ledger, f"Fact number {i} about the owner.") for i in range(4)]
    small = compile_core(ledger, budget_chars=math.ceil(len(HEADER) / 0.8), picked=picked)  # the header only
    assert small["claim_ids"] == [] and small["chars"] <= small["limit"] + 1  # (+1: the final newline)
    assert small["dropped_ids"] == [fix] + picked  # no kind passes the limit
    two = compile_core(ledger, picked=picked[:2])["chars"]
    out = compile_core(ledger, budget_chars=math.ceil((two + 2) / 0.8), picked=picked)  # room for two
    assert out["claim_ids"] == [fix] + picked[:2] and out["dropped_ids"] == picked[2:]


@pytest.mark.parametrize("change", ["forget", "reject_auto"])
def test_a_picked_claim_leaves_the_core_once_it_is_no_longer_current(ledger, change):
    kept = _reviewed(ledger, "Likes green tea.")
    gone = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [gone, kept])
    assert gone in compile_core(ledger)["claim_ids"]
    if change == "forget":
        core.forget(ledger, gone, "no longer true")
    else:
        core.reject(ledger, gone)
    assert compile_core(ledger)["claim_ids"] == [kept]


def test_an_edited_picked_claim_stays_in_the_core_as_its_edit(ledger):
    kept = _reviewed(ledger, "Likes green tea.")
    old = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [old, kept])
    edit = core.edit(ledger, old, text="Lives in Quendorf, near the lake.")["id"]
    out = compile_core(ledger)
    assert out["claim_ids"] == [edit, kept] and old not in out["claim_ids"]
    assert "- Lives in Quendorf, near the lake. (since 2026-09-01)" in " ".join(_lines(out["text"]))
    core.forget(ledger, edit, "no longer true")  # the successor is forgotten: nothing is left to carry
    assert compile_core(ledger)["claim_ids"] == [kept]


def test_an_unreviewed_replacement_of_a_pick_waits_for_the_next_pick(ledger):
    kept = _reviewed(ledger, "Likes green tea.")
    old = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [old, kept])
    new = _auto(ledger, "Lives in Brask.", "identity", key="city", valid_from="2026-09-15")
    assert compile_core(ledger)["claim_ids"] == [kept]  # nobody picked the replacement: the old value leaves
    _pick(ledger, [old, new, kept])  # the next nightly pick takes it: the value goes in once
    out = compile_core(ledger)
    assert out["claim_ids"] == [new, kept]
    assert "- Lives in Brask. (since 2026-09-15) [unreviewed]" in _lines(out["text"])


def test_a_reviewed_replacement_of_a_pick_takes_its_place(ledger):
    old = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [old])
    new = core.propose(ledger, text="Lives in Brask.", kind="identity", origin="assistant_proposal",
                       proposer="t", subject_key="city", valid_from="2026-09-15", now=T0)["claim"]["id"]
    core.accept(ledger, new, now=T0)  # the owner reviewed this value: it takes the old pick's place
    assert compile_core(ledger)["claim_ids"] == [new]


@pytest.mark.parametrize("texts", [["Lives in Brask."], ["Lives in Velm.", "Lives in Brask."]])
def test_dropping_an_earlier_picked_value_keeps_the_reviewed_one_that_replaced_it(ledger, texts):
    old = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [old])
    new = [_auto(ledger, t, "identity", key="city", valid_from=f"2026-09-{15 + n}") for n, t in enumerate(texts)]
    for claim_id in new:
        core.accept(ledger, claim_id, now=T0)
    core.reject(ledger, old)  # "ok, drop 1" of a round that showed them all
    assert compile_core(ledger)["claim_ids"] == new[-1:]


def test_a_correction_dated_before_the_dropped_pick_it_names_stays_in_the_core(ledger):
    old = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [old])
    new = core.propose(ledger, text="Lives in Brask.", kind="identity", origin="assistant_proposal", proposer="t",
                       supersedes=old, valid_from="2026-03-01", now=T0)["claim"]["id"]
    core.accept(ledger, new, now=T0)
    core.reject(ledger, old)
    assert compile_core(ledger)["claim_ids"] == [new]


def test_a_reviewed_value_current_again_takes_the_place_of_the_dropped_pick(ledger):
    first = _auto(ledger, "Lives in Velm.", "identity", key="city", valid_from="2026-08-01")
    wrong = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [wrong])
    core.accept(ledger, first, now=T0)  # "ok, drop 2" of a round that showed both
    core.reject(ledger, wrong)
    assert compile_core(ledger)["claim_ids"] == [first]


@pytest.mark.parametrize("reviewed", [False, True])
def test_a_dropped_pick_that_linked_two_subjects_leads_to_the_newest_reviewed_value(ledger, reviewed):
    job = _auto(ledger, "Works at Ember.", "identity", key="job", valid_from="2026-08-01")
    out = core.propose(ledger, text="Lives in Quendorf.", kind="identity", origin="owner_statement", proposer="t",
                       evidence_quote="Lives in Quendorf.", evidence_locator="hermes:tg1:9", verifier=lambda loc, q: True,
                       subject_key="city", supersedes=job, valid_from="2026-09-01", auto=True, now=T0)
    linked = out["claim"]["id"]
    _pick(ledger, [linked])
    new = _auto(ledger, "Lives in Brask.", "identity", key="city", valid_from="2026-09-15")
    core.accept(ledger, new, now=T0)
    core.reject(ledger, linked)
    if reviewed:
        core.accept(ledger, job, now=T0)
    assert compile_core(ledger)["claim_ids"] == [new]


def test_history_added_after_the_drop_does_not_push_the_reviewed_value_out(ledger):
    old = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [old])
    new = _auto(ledger, "Lives in Brask.", "identity", key="city", valid_from="2026-09-15")
    core.accept(ledger, new, now=T0)
    core.reject(ledger, old)
    _auto(ledger, "Lives in Velm.", "identity", key="city", valid_from="2026-09-10")
    assert compile_core(ledger)["claim_ids"] == [new]


def test_a_picked_edit_undone_and_edited_again_leads_to_the_new_edit(ledger):
    first = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    edit = core.edit(ledger, first, text="Lives in Quendorf, near the lake.", batch="hermes:tg1:5")["id"]
    _pick(ledger, [edit])
    core.undo_batch(ledger, "hermes:tg1:5")
    assert core.get(ledger, edit)["review_status"] == "rejected" and compile_core(ledger)["claim_ids"] == []
    again = core.edit(ledger, first, text="Lives in Quendorf, by the park.")["id"]
    assert compile_core(ledger)["claim_ids"] == [again]


def test_a_picked_value_dropped_before_the_upgrade_still_leads_to_the_one_that_replaced_it(tmp_path):
    old = core.open_ledger(tmp_path / "ledger.db")
    dropped = _auto(old, "Lives in Quendorf.", "identity", key="city")
    _pick(old, [dropped])
    new = _auto(old, "Lives in Brask.", "identity", key="city", valid_from="2026-09-15")
    core.accept(old, new, now=T0)
    core.reject(old, dropped)
    old.execute("DELETE FROM ledger_migrations WHERE version = 7")  # as 0.21 left it: the successor stored
    old.execute("ALTER TABLE claims ADD COLUMN superseded_at TEXT")
    old.execute("UPDATE claims SET superseded_by = ? WHERE id = ?", (new, dropped))
    old.close()
    conn = core.open_ledger(tmp_path / "ledger.db")
    assert compile_core(conn)["claim_ids"] == [new]
    conn.close()


def test_dropping_a_picked_value_brings_no_unreviewed_one_in(ledger):
    first = _auto(ledger, "Lives in Velm.", "identity", key="city", valid_from="2026-08-01")
    old = _auto(ledger, "Lives in Quendorf.", "identity", key="city")
    _pick(ledger, [old])
    core.reject(ledger, old)
    assert core.get(ledger, first)["current"] and compile_core(ledger)["claim_ids"] == []
    _auto(ledger, "Lives in Brask.", "identity", key="city", valid_from="2026-09-15")
    assert compile_core(ledger)["claim_ids"] == []


# ------------------------------------------------------------------ the pick and its input

def test_pick_refuses_bad_ids_one_by_one_and_stores_the_rest(ledger):
    consent = _reviewed(ledger, "May book trains without asking.", "consent")
    fix = _reviewed(ledger, "Is not a vegetarian.", "correction")
    episode = _reviewed(ledger, "Ran 5 km on Sunday.", "episode")
    pending = core.propose(ledger, text="Owns a kayak.", kind="environment", origin="assistant_proposal",
                           proposer="t")["claim"]["id"]
    good = _reviewed(ledger, "Likes green tea.")
    unreviewed_fix = _auto(ledger, "Does not drink coffee.", "correction")  # not in by itself: pickable
    out = _pick(ledger, [good, 999, consent, fix, episode, pending, good, unreviewed_fix])
    assert out["picked"] == [good, unreviewed_fix]
    assert out["refused"] == [{"id": 999, "error": "not_found"}, {"id": consent, "error": "not_core_kind"},
                              {"id": fix, "error": "always_in"}, {"id": episode, "error": "not_core_kind"},
                              {"id": pending, "error": "not_current"}]
    assert picks(ledger) | {"at": None} == {"at": None, "ids": [good, unreviewed_fix], "seen": memory_stamp(ledger),
                                            "refused": 5}
    assert _pick(ledger, [999, consent])["picked"] == []
    assert picks(ledger)["ids"] == [good, unreviewed_fix]  # every id refused: nothing stored
    for stamp, code in ((None, "stamp_required"), ("", "stamp_required"), ("last night", "invalid_stamp")):
        with pytest.raises(core.LedgerRejected) as err:
            pick(ledger, [good], stamp, actor="assistant:cron")
        assert err.value.code == code


def test_a_permission_never_enters_the_core(ledger):
    # D-2410 a: permissions are never auto-picked, reviewed or not (propose keeps an unreviewed one pending, so
    # the state is made by hand here).
    unreviewed = _reviewed(ledger, "May order groceries without asking.", "consent")
    ledger.execute("UPDATE claims SET auto_accepted = 1, reviewed_at = NULL WHERE id = ?", (unreviewed,))
    reviewed = _reviewed(ledger, "May book trains without asking.", "consent")
    out = _pick(ledger, [unreviewed, reviewed])
    assert out["picked"] == [] and out["refused"] == [{"id": unreviewed, "error": "not_core_kind"},
                                                      {"id": reviewed, "error": "not_core_kind"}]
    assert picks(ledger) is None
    assert core_input(ledger)["total"] == 0  # not offered to the job
    # Not as the reviewed successor of a pick either: the picked value leaves and nothing takes its place.
    old = _auto(ledger, "Likes trains booked early.", key="trains")
    _pick(ledger, [old])
    new = core.propose(ledger, text="May book trains early.", kind="consent", origin="assistant_proposal",
                       proposer="t", subject_key="trains", valid_from="2026-09-15", now=T0)["claim"]["id"]
    core.accept(ledger, new, now=T0)
    assert compile_core(ledger)["claim_ids"] == compile_core(ledger, picked=[new])["claim_ids"] == []


def test_core_input_pages_the_pickable_claims_with_a_total_and_the_stamp(ledger):
    _reviewed(ledger, "May book trains without asking.", "consent")
    _reviewed(ledger, "Is not a vegetarian.", "correction")
    ids = [_reviewed(ledger, f"Fact number {i} about the owner.") for i in range(5)]
    cello = _auto(ledger, "Plays the cello.", "identity")
    first = core_input(ledger, limit=4)
    assert first["total"] == 6 and first["offset"] == 0 and first["picked"] is None
    assert [i["id"] for i in first["items"]] == [cello] + ids[:3]  # (kind order, id)
    assert first["items"][0] == {"id": cello, "kind": "identity", "since": "2026-09-01", "reviewed": False,
                                 "text": "Plays the cello."}
    second = core_input(ledger, offset=4, limit=4)
    assert [i["id"] for i in second["items"]] == ids[3:]
    assert second["stamp"] is None  # only the first page's stamp can go back: a later one hides a change
    fixed = compile_core(ledger, picked=[])
    assert first["room"] == fixed["limit"] - fixed["chars"] > 0
    # The stamp is the newest change to accepted memory: a proposal or a pick is none.
    stamp = first["stamp"]
    assert stamp == ledger.execute("SELECT max(at) FROM ledger_events").fetchone()[0]
    core.propose(ledger, text="Owns a kayak.", kind="environment", origin="assistant_proposal", proposer="t")
    _pick(ledger, [cello])
    later = core_input(ledger, limit=1)
    assert later["stamp"] == stamp and later["picked"]["ids"] == [cello]
    assert later["picked"]["seen"] == later["stamp"]  # the job's skip test: nothing changed since its read


def test_health_goes_red_when_memory_changes_after_the_pick_and_waits_two_days(ledger):
    a = _reviewed(ledger, "Likes green tea.")
    assert picks_health(ledger)["status"] == "green"  # before the first pick: the reviewed core, no job
    _pick(ledger, [a], now="2026-10-02T03:00:00.000Z")
    later = "2026-10-05T09:00:00.000Z"
    fresh = picks_health(ledger, later)
    assert fresh == {"status": "green", "picked_at": "2026-10-02T03:00:00.000Z", "age_days": 3.25,
                     "behind_days": 0.0, "picked": 1, "refused": 0}
    b = core.propose(ledger, text="Reads at night.", kind="taste", origin="assistant_proposal", proposer="t",
                     now="2026-10-03T09:00:00.000Z")["claim"]["id"]
    assert picks_health(ledger, later)["status"] == "green"  # a proposal changes no accepted memory
    core.accept(ledger, b, now="2026-10-03T09:00:00.000Z")
    assert picks_health(ledger, "2026-10-05T08:00:00.000Z")["behind_days"] == pytest.approx(1.96, abs=0.01)
    behind = picks_health(ledger, "2026-10-05T10:00:00.000Z")
    assert behind["status"] == "red" and behind["behind_days"] == pytest.approx(2.04, abs=0.01)
    health = core.health(ledger, now="2026-10-05T10:00:00.000Z")
    assert health["status"] == "red" and health["reasons"] == ["core_picks_behind"]
    _pick(ledger, [a, b], now="2026-10-05T11:00:00.000Z")
    assert core.health(ledger, now="2026-10-05T12:00:00.000Z")["core_picks"]["status"] == "green"
    assert ledger.execute("SELECT count(*) FROM ledger_events WHERE action = ? AND claim_id IS NULL",
                          (PICKED,)).fetchone()[0] == 2


def test_an_old_expiry_event_is_no_change_to_memory(ledger):
    # A ledger an older release expired pending claims in keeps `expired_age` events: they changed no accepted
    # memory, so one after the pick must not turn the pick's health red.
    a = _reviewed(ledger, "Likes green tea.")
    pending = core.propose(ledger, text="Reads at night.", kind="taste", origin="assistant_proposal",
                           proposer="t")["claim"]["id"]
    _pick(ledger, [a], now="2026-10-02T03:00:00.000Z")
    ledger.execute("INSERT INTO ledger_events(claim_id, action, actor, at) VALUES (?, 'expired_age', 'expiry', ?)",
                   (pending, "2026-10-03T03:00:00.000Z"))
    assert memory_stamp(ledger) < "2026-10-03T03:00:00.000Z"
    assert picks_health(ledger, "2026-10-09T03:00:00.000Z")["status"] == "green"


def test_a_change_while_the_job_runs_is_offered_next_night_and_health_counts_it(ledger):
    a = _reviewed(ledger, "Likes green tea.")
    read = core_input(ledger)["stamp"]  # the job reads its input here, at S
    b = core.propose(ledger, text="Reads at night.", kind="taste", origin="assistant_proposal", proposer="t",
                     now="2026-10-03T09:00:00.000Z")["claim"]["id"]
    core.accept(ledger, b, now="2026-10-03T09:00:00.000Z")  # a change at T, while the job thinks
    pick(ledger, [a], read, actor="assistant:cron", now="2026-10-03T10:00:00.000Z")  # picks at P, after T
    night = core_input(ledger)
    assert night["picked"]["seen"] == read and night["stamp"] > night["picked"]["seen"]  # the job does not skip
    assert picks_health(ledger, "2026-10-05T08:00:00.000Z")["status"] == "green"  # waited 1.96 days
    behind = picks_health(ledger, "2026-10-05T10:00:00.000Z")  # no pick followed: red after 2 days
    assert behind["status"] == "red" and behind["behind_days"] == pytest.approx(2.04, abs=0.01)
    pick(ledger, [a, b], night["stamp"], actor="assistant:cron", now="2026-10-05T11:00:00.000Z")
    assert picks_health(ledger, "2026-10-05T12:00:00.000Z")["status"] == "green"


def test_a_future_stamp_is_clamped_to_the_newest_change(ledger):
    a = _reviewed(ledger, "Likes green tea.")
    pick(ledger, [a], "2099-01-01T00:00:00.000Z", actor="assistant:cron", now="2026-10-02T03:00:00.000Z")
    assert picks(ledger)["seen"] == memory_stamp(ledger)  # not the made-up day
    core.propose(ledger, text="Reads at night.", kind="taste", origin="assistant_proposal", proposer="t",
                 now="2026-10-03T09:00:00.000Z")
    b = ledger.execute("SELECT max(id) FROM claims").fetchone()[0]
    core.accept(ledger, b, now="2026-10-03T09:00:00.000Z")
    assert picks_health(ledger, "2026-10-05T10:00:00.000Z")["status"] == "red"  # the change is not hidden


def test_health_stays_green_when_the_pick_came_after_the_change(ledger):
    a = _reviewed(ledger, "Likes green tea.")  # accepted at T0, long before the pick
    _pick(ledger, [a], now="2026-10-02T03:00:00.000Z")
    month = picks_health(ledger, "2026-11-02T03:00:00.000Z")  # a month on: old, but nothing is waiting
    assert month["status"] == "green" and month["behind_days"] == 0.0 and month["age_days"] == 31.0


# ------------------------------------------------------------------ the sidecar's actions

def test_only_a_scheduled_job_picks_the_core_and_the_pick_publishes_it(provider, served, tmp_path):
    app, _ = served
    app.core_dir = tmp_path / "core"
    with app.lock:
        tea = _reviewed(app.conn, "Likes green tea.")
        cello = _auto(app.conn, "Plays the cello.")
    page = _call(provider, "review_claims", action="core_input")  # reading: any context
    assert page["total"] == 2 and [i["id"] for i in page["items"]] == [tea, cello]
    stamp = page["stamp"]
    args = {"action": "core_pick", "ids": [cello, 999], "stamp": stamp}
    assert _call(provider, "review_claims", **args) == {"ok": False, "error": "core_pick_requires_scheduled_job"}
    provider._context = "kanban"
    assert _call(provider, "review_claims", **args)["error"] == "core_pick_requires_scheduled_job"
    provider._context = "cron"  # Hermes' scheduler: agent_context "cron"
    assert _call(provider, "review_claims", action="core_pick", ids=[], stamp=stamp)["error"] == "ids_required"
    assert _call(provider, "review_claims", action="core_pick", ids=list(range(1, 202)),
                 stamp=stamp)["error"] == "too_many_ids"
    assert _call(provider, "review_claims", action="core_pick", ids=[cello])["error"] == "stamp_required"
    assert _call(provider, "review_claims", action="core_pick", ids=[cello], stamp="soon")["error"] == "invalid_stamp"
    out = _call(provider, "review_claims", **args)
    assert out["picked"] == [cello] and out["refused"] == [{"id": 999, "error": "not_found"}]
    assert out["core"]["claims"] == 1 and "Plays the cello." in (app.core_dir / "core.md").read_text()
    assert "Likes green tea." not in (app.core_dir / "core.md").read_text()
    health = app.health()
    assert health["core_picks"]["picked"] == 1 and health["core_picks"]["refused"] == 1
    assert health["status"] == "green"
