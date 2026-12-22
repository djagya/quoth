"""Health says when the published core no longer matches the ledger. Synthetic claims only."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3

import pytest

from quoth.ledger import cli, compile, core
from quoth.ledger.compile import HEADER, core_freshness, memory_stamp, pick, publish_core, publish_stale
from test_guided_review import T0, assistant_replies, ledger, say, state_db  # noqa: F401 (fixtures)
from test_sidecar import _call, provider, served, snapshot_db  # noqa: F401 (fixtures)


def _accepted(conn, text, kind="taste"):
    cid = core.propose(conn, text=text, kind=kind, origin="assistant_proposal", proposer="assistant",
                       now=T0)["claim"]["id"]
    core.accept(conn, cid)
    return cid


def _core(conn, core_dir):
    return core.health(conn, core_dir=core_dir)


def test_core_goes_red_until_published_and_after_each_change(ledger, tmp_path):
    core_dir = tmp_path / "core"
    assert "core" not in core.health(ledger)  # no core dir: no core check
    empty = _core(ledger, core_dir)
    assert empty["status"] == "green" and empty["core"] == {
        "status": "green", "reason": None, "published_sha": None, "missing": 0, "extra": 0,
        "compiled_at": None}

    a = _accepted(ledger, "Likes green tea.")
    unpublished = _core(ledger, core_dir)
    assert unpublished["status"] == "red" and unpublished["reasons"] == ["core_unpublished"]
    assert unpublished["core"]["status"] == "red" and unpublished["core"]["missing"] == 1

    manifest = publish_core(ledger, core_dir)
    fresh = _core(ledger, core_dir)
    assert fresh["status"] == "green" and fresh["reasons"] == []
    assert fresh["core"] == {"status": "green", "reason": None, "published_sha": manifest["sha256"],
                             "missing": 0, "extra": 0, "compiled_at": manifest["compiled_at"]}

    b = _accepted(ledger, "Reads at night.")  # accepted without publishing
    stale = _core(ledger, core_dir)
    assert stale["status"] == "red" and stale["reasons"] == ["core_stale"]
    assert (stale["core"]["missing"], stale["core"]["extra"]) == (1, 0)
    assert stale["core"]["published_sha"] == manifest["sha256"]
    assert "Reads at night" not in json.dumps(stale)  # counts only, never claim text
    publish_core(ledger, core_dir)
    assert _core(ledger, core_dir)["core"]["status"] == "green"

    core.forget(ledger, a, "no longer true")  # the published core still carries it
    gone = _core(ledger, core_dir)["core"]
    assert (gone["status"], gone["missing"], gone["extra"]) == ("red", 0, 1)
    publish_core(ledger, core_dir)

    edited = core.edit(ledger, b, text="Reads every night.")  # one claim out, its rewrite in
    swapped = _core(ledger, core_dir)["core"]
    assert (swapped["status"], swapped["missing"], swapped["extra"]) == ("red", 1, 1)
    publish_core(ledger, core_dir)
    assert _core(ledger, core_dir)["core"]["status"] == "green" and edited["id"] != b


def test_a_budget_drop_is_current_at_the_same_budget(ledger, tmp_path):
    core_dir = tmp_path / "core"
    first = _accepted(ledger, "Likes green tea.")
    second = _accepted(ledger, "Reads at night.")
    budget = math.ceil((len(HEADER) + 70) / 0.8)  # room for one claim only
    manifest = publish_core(ledger, core_dir, budget)
    assert manifest["claim_ids"] == [first] and manifest["dropped_ids"] == [second]
    assert core_freshness(ledger, core_dir)["status"] == "green"  # at the manifest's budget
    assert core_freshness(ledger, core_dir, budget)["status"] == "green"


def test_freshness_is_green_right_after_publish(ledger, tmp_path):
    core_dir = tmp_path / "core"
    _accepted(ledger, "Likes green tea.")
    auto = core.propose(ledger, text="Plays the cello.", kind="identity", origin="owner_statement",
                        proposer="t", evidence_quote="the owner's words", evidence_locator="hermes:tg1:x",
                        verifier=lambda loc, q: True, valid_from="2026-09-01", auto=True, now=T0)
    assert auto["auto_accepted"]
    manifest = publish_core(ledger, core_dir)  # dated, [unreviewed] and plain lines compile the same again
    assert core_freshness(ledger, core_dir) == {
        "status": "green", "reason": None, "published_sha": manifest["sha256"], "missing": 0, "extra": 0,
        "compiled_at": manifest["compiled_at"]}


def test_freshness_is_red_when_a_new_pick_was_not_republished(ledger, tmp_path):
    core_dir = tmp_path / "core"
    ids = [_accepted(ledger, f"Fact {i}.") for i in range(80)]
    pick(ledger, ids, memory_stamp(ledger), actor="assistant:cron")
    publish_core(ledger, core_dir)
    assert core_freshness(ledger, core_dir)["status"] == "green"
    pick(ledger, ids[::-1], memory_stamp(ledger), actor="assistant:cron")  # the sidecar died before it republished
    stale = core_freshness(ledger, core_dir)
    assert (stale["status"], stale["reason"], stale["missing"], stale["extra"]) == ("red", "core_stale", 0, 0)
    publish_core(ledger, core_dir)
    assert core_freshness(ledger, core_dir)["status"] == "green"


def test_freshness_is_red_after_a_budget_change(ledger, tmp_path):
    core_dir = tmp_path / "core"
    _accepted(ledger, "Likes green tea.")
    _accepted(ledger, "Reads at night.")
    small = math.ceil((len(HEADER) + 70) / 0.8)  # room for one claim only
    publish_core(ledger, core_dir, small)
    grown = core_freshness(ledger, core_dir, 6000)  # an upgrade raises the budget: the dropped claim fits now
    assert (grown["status"], grown["reason"], grown["missing"]) == ("red", "core_stale", 1)
    publish_core(ledger, core_dir, 6000)
    shrunk = core_freshness(ledger, core_dir, small)  # and back: the published core is over the new budget
    assert (shrunk["status"], shrunk["reason"], shrunk["extra"]) == ("red", "core_stale", 1)


def test_freshness_is_red_when_only_a_line_s_date_changed(ledger, tmp_path):
    core_dir = tmp_path / "core"
    cid = core.propose(ledger, text="Plays the cello.", kind="identity", origin="assistant_proposal",
                       proposer="t", valid_from="2026-09-15", now=T0)["claim"]["id"]
    core.accept(ledger, cid)
    publish_core(ledger, core_dir)
    assert "(since 2026-09-15)" in (core_dir / "core.md").read_text()
    ledger.execute("UPDATE claims SET valid_from = '2026-08-01' WHERE id = ?", (cid,))
    stale = core_freshness(ledger, core_dir)
    assert (stale["status"], stale["reason"], stale["missing"], stale["extra"]) == ("red", "core_stale", 0, 0)
    publish_core(ledger, core_dir)
    assert "(since 2026-08-01)" in (core_dir / "core.md").read_text()
    assert core_freshness(ledger, core_dir)["status"] == "green"


def test_an_unreadable_manifest_is_red(ledger, tmp_path):
    core_dir = tmp_path / "core"
    core_dir.mkdir()
    (core_dir / "core.md").write_text("# Core\n")
    (core_dir / "core.json").write_text("{not json")
    out = _core(ledger, core_dir)
    assert out["status"] == "red" and out["reasons"] == ["core_unreadable"]


def test_ledger_health_cli_exits_red_on_a_stale_core(tmp_path, capsys):
    path, core_dir = tmp_path / "ledger.db", tmp_path / "core"
    conn = core.open_ledger(path)
    try:
        _accepted(conn, "Likes green tea.")
    finally:
        conn.close()
    args = ["--ledger", str(path), "health", "--core-dir", str(core_dir)]
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["reasons"] == ["core_unpublished"]
    assert cli.main(["--ledger", str(path), "compile-core", "--publish", str(core_dir)]) == 0
    capsys.readouterr()
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["core"]["status"] == "green"
    assert cli.main(["--ledger", str(path), "health"]) == 0  # without --core-dir, no core check
    assert "core" not in json.loads(capsys.readouterr().out)


def test_a_cli_decision_publishes_the_core_beside_the_ledger_again(tmp_path, capsys):
    path, core_dir = tmp_path / "ledger.db", tmp_path / "core"

    def run(*args):
        assert cli.main(["--ledger", str(path), *args]) == 0
        return json.loads(capsys.readouterr().out)

    tea = run("propose", "--text", "Likes green tea.", "--kind", "taste", "--origin", "assistant_proposal")["claim"]["id"]
    run("accept", str(tea))
    assert not core_dir.exists()  # no core published here: nothing to keep fresh
    run("compile-core", "--publish", str(core_dir), "--budget", "1500")
    page = lambda: (core_dir / "core.md").read_text()  # noqa: E731
    assert "green tea" in page()
    oat = run("edit", str(tea), "--text", "Likes oat milk.")["id"]
    assert "oat milk" in page() and "green tea" not in page()
    run("forget", str(oat), "--reason", "gone")
    assert "oat milk" not in page()
    assert json.loads((core_dir / "core.json").read_text())["budget"] == 1500  # as it was published


@pytest.mark.parametrize("left", ["core.md", "core.json"])
def test_a_cli_decision_publishes_a_core_a_crash_left_half_there(tmp_path, capsys, left):
    path, core_dir = tmp_path / "ledger.db", tmp_path / "core"
    conn = core.open_ledger(path)
    _accepted(conn, "Likes green tea.")
    new = core.propose(conn, text="Reads at night.", kind="taste", origin="assistant_proposal", proposer="t")["claim"]["id"]
    publish_core(conn, core_dir)
    for name in {"core.md", "core.json"} - {left}:
        (core_dir / name).unlink()
    assert core_freshness(conn, core_dir)["reason"] == "core_unreadable"
    assert cli.main(["--ledger", str(path), "accept", str(new)]) == 0
    assert "Reads at night." in (core_dir / "core.md").read_text()
    assert core_freshness(conn, core_dir)["status"] == "green"
    conn.close()


@pytest.mark.parametrize("error", [PermissionError("read-only"), sqlite3.OperationalError("database is locked")])
def test_a_cli_decision_stands_when_its_publish_fails_and_the_next_one_publishes(tmp_path, capsys, monkeypatch, error):
    path, core_dir = tmp_path / "ledger.db", tmp_path / "core"
    conn = core.open_ledger(path)
    tea, night, walk = (_accepted(conn, t) for t in ("Likes green tea.", "Reads at night.", "Walks every morning."))
    publish_core(conn, core_dir)

    def broken(*args):
        raise error
    with monkeypatch.context() as patch:
        # The ledger refuses the core's version, or the directory its files.
        patch.setattr(compile, "_tx" if isinstance(error, sqlite3.Error) else "_replace", broken)
        assert cli.main(["--ledger", str(path), "forget", str(tea), "--reason", "gone"]) == 1
    assert json.loads(capsys.readouterr().err) == {"error": "core_publish_failed", "reason": type(error).__name__}
    assert core.get(conn, tea)["current"] is False and "green tea" in (core_dir / "core.md").read_text()
    assert core_freshness(conn, core_dir)["reason"] == "core_stale"
    assert cli.main(["--ledger", str(path), "forget", str(night), "--reason", "gone"]) == 0
    assert core_freshness(conn, core_dir)["status"] == "green"
    assert compile.published_core(core_dir)["text"] == compile.compile_core(conn)["text"]
    assert walk in compile.compile_core(conn)["claim_ids"]
    conn.close()


def test_a_publish_cut_short_between_its_two_files_is_stale_even_when_the_ledger_goes_back(ledger, tmp_path, monkeypatch):
    core_dir = tmp_path / "core"
    _accepted(ledger, "Likes green tea.")
    before = publish_core(ledger, core_dir)["sha256"]
    night = _accepted(ledger, "Reads at night.")
    replace = compile._replace

    def cut(path, write):
        if path.name == "core.json":
            raise OSError("full")
        replace(path, write)
    with monkeypatch.context() as patch:
        patch.setattr(compile, "_replace", cut)
        with pytest.raises(OSError):
            publish_core(ledger, core_dir)
    core.forget(ledger, night, "gone")  # the ledger matches the old `core.json` again, `core.md` does not
    assert core_freshness(ledger, core_dir)["reason"] == "core_stale"
    assert publish_stale(ledger, core_dir)["sha256"] == before
    assert "Reads at night." not in (core_dir / "core.md").read_text()
    assert publish_stale(ledger, core_dir) is None


def test_sidecar_health_reports_core_freshness(provider, served, state_db, tmp_path):
    app, _ = served
    assert "core" not in app.health()  # no --core-dir
    app.core_dir = tmp_path / "core"
    with app.lock:
        a = _accepted(app.conn, "Likes green tea.")  # accepted outside the review: nothing published
        b = core.propose(app.conn, text="Reads at night.", kind="taste", origin="assistant_proposal",
                         proposer="assistant")["claim"]["id"]  # young: the queue stays green
    red = app.health()
    assert red["status"] == "red" and red["ledger"]["reasons"] == ["core_unpublished"]
    assert red["core"] == {"status": "red", "published_sha": None, "missing": 1, "extra": 0,
                           "compiled_at": None}
    with app.lock:
        publish_core(app.conn, app.core_dir, app.core_budget)
    assert app.health()["status"] == "green" and app.health()["core"]["status"] == "green"

    with app.lock:
        core.forget(app.conn, a, "no longer true")
    stale = app.health()
    assert stale["status"] == "red" and stale["ledger"]["reasons"] == ["core_stale"]
    assert (stale["core"]["missing"], stale["core"]["extra"]) == (0, 1)

    # A review accept republishes the core, which clears it.
    assistant_replies(state_db)
    say(state_db, "ok")
    out = _call(provider, "review_claims", action="accept", ids=[b], approval_quote="ok")
    green = app.health()
    assert green["status"] == "green" and green["ledger"]["reasons"] == []
    assert green["core"]["published_sha"] == out["core"]["published"]
    assert (green["core"]["missing"], green["core"]["extra"]) == (0, 0)


def test_the_published_core_text_hashes_to_its_manifest_even_with_a_carriage_return(ledger, tmp_path):
    from quoth.ledger.compile import published_core

    _accepted(ledger, "Likes tea\r\nwith lemon.")
    manifest = publish_core(ledger, tmp_path / "core")
    text = published_core(tmp_path / "core")["text"]
    assert "\r" in text and hashlib.sha256(text.encode("utf-8")).hexdigest() == manifest["sha256"]
