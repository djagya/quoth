"""Compile accepted core claims into a budgeted, always-loaded core block artifact.

The output is a file named by its text's hash, `core-<sha12>.md`, plus `core-<sha12>.json`, published
by atomically replacing the `core.md`/`core.json` symlinks. Hermes reads `core.md`.

What goes in, in this order: the reviewed corrections, then the claims a scheduled job picked
(`pick`, newest pick wins), each line exactly as stored and dated. Before any pick, the other
reviewed claims fill the rest. Consent claims never go in: what the assistant may or may not do
belongs in its skills, loaded with the task.
"""
from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import uuid

from .core import (LedgerRejected, _day, _event, _fmt, _graph, _now, _parse, _subject, _tx, accepted_current, claims, dated,
                   parse_time)

# Section order of the core block. Episodes stay in recall, never in the core; so do consent claims.
CORE_KINDS = ("correction", "identity", "preference", "environment", "person", "taste",
              "project_state", "pointer")
TITLES = {"identity": "Identity", "correction": "Corrections",
          "preference": "Preferences", "environment": "Environment", "person": "People",
          "taste": "Taste", "project_state": "Projects", "pointer": "Where things are"}
# What [unreviewed] marks, in the words every text that introduces memories uses (recall's header, the
# plugin's GUIDE, which is stdlib-only and so repeats it, and this header).
UNREVIEWED_MEANS = "your summary of the owner's words (the quote was checked, the wording was not)"
HEADER = ("Core memory; each line says since when it holds, or the day it was said or noted. Unmarked lines were reviewed by"
          f" the owner. [unreviewed]: {UNREVIEWED_MEANS}."
          " [inferred]: your inference, reviewed by the owner.")
CORE_BUDGET = 6000  # 4,800 characters at the default 0.2 headroom
PICKED = "core_picked"  # ledger event of a scheduled job's pick: {ids, seen, refused}
PICKS_MAX_BEHIND_DAYS = 2
_IN_CORE = f"kind IN ({','.join(repr(k) for k in CORE_KINDS)})"
# Events that never change accepted memory: proposals, suggestions, pending expiry, picks.
_NOT_MEMORY = ("proposed", "re_proposed", "suggested", "expired_latest_wins", "expired_age", PICKED)


def _always(row) -> bool:
    """In every core, ahead of any pick: reviewed corrections."""
    return row["kind"] == "correction" and _reviewed(row)


def _reviewed(row) -> bool:
    return not (row["auto_accepted"] and row["reviewed_at"] is None)


def _order(rows) -> list:
    order = {kind: i for i, kind in enumerate(CORE_KINDS)}
    return sorted(rows, key=lambda r: (order[r["kind"]], r["id"]))


def picks(conn) -> dict | None:
    """The newest pick (`pick`): {at, ids, seen, refused}, or None before the first."""
    row = conn.execute("SELECT at, detail FROM ledger_events WHERE action = ? ORDER BY id DESC LIMIT 1",
                       (PICKED,)).fetchone()
    return None if row is None else {"at": row[0], **json.loads(row[1])}


def memory_stamp(conn) -> str | None:
    """When accepted memory last changed: the newest ledger event that can change it."""
    return conn.execute(f"SELECT max(at) FROM ledger_events WHERE action NOT IN {_NOT_MEMORY}").fetchone()[0]


def compile_core(conn, budget_chars: int = CORE_BUDGET, headroom: float = 0.2, *,
                 picked: list[int] | None = None) -> dict:
    """Return {text, claim_ids, dropped_ids, chars, limit, budget}; fills to budget*(1-headroom).

    `picked` defaults to the stored picks (`picks`). Reviewed corrections go in first, then the
    picked claims in pick order (one no longer current goes in as the reviewed value its subject
    has now, if any), or without picks the other reviewed claims by (kind, id). A claim that does
    not fit is dropped (`dropped_ids`). Lines are grouped by kind.
    """
    if budget_chars <= 0 or not 0 <= headroom < 1:
        raise ValueError("invalid core budget")
    limit = int(budget_chars * (1 - headroom))
    rows = {c["id"]: c for c in accepted_current(conn, _IN_CORE)}
    reviewed = _order(r for r in rows.values() if _reviewed(r))
    if picked is None:
        picked = (picks(conn) or {}).get("ids")
    first = [r for r in reviewed if _always(r)]
    if picked is None:  # before the first pick: every reviewed claim
        rest = [r for r in reviewed if not _always(r)]
    else:
        # A pick that is no longer current, whatever ended it, gives its place to the reviewed value its subject has
        # now; an unreviewed one waits for the next pick.
        graph, places = _graph(conn), []
        for claim_id in picked:
            places += [claim_id] if claim_id in rows else [r["id"] for r in reversed(_subject(graph, claim_id))
                                                           if r["id"] in rows and _reviewed(rows[r["id"]])][:1]
        rest = [rows[i] for i in dict.fromkeys(places) if not _always(rows[i])]
    chosen: dict[str, list] = {}
    dropped = []
    length = len(HEADER)
    for row in first + rest:
        line = f"- {row['text'].replace(chr(10), ' ').strip()} ({dated(row['since'], row['origin'])})"
        if row["authority"] == "assistant":
            line += " [inferred]"
        if not _reviewed(row):
            line += " [unreviewed]"
        cost = len(line) + 1 + (0 if row["kind"] in chosen else len(TITLES[row["kind"]]) + 5)
        if length + cost > limit:
            dropped.append(row["id"])
            continue
        chosen.setdefault(row["kind"], []).append((row["id"], line))
        length += cost
    parts = [HEADER]
    ids = []
    for kind in CORE_KINDS:
        if kind in chosen:
            parts.append(f"\n## {TITLES[kind]}")
            for claim_id, line in chosen[kind]:
                parts.append(line)
                ids.append(claim_id)
    text = "\n".join(parts) + "\n"
    return {"text": text, "claim_ids": ids, "dropped_ids": dropped, "chars": len(text),
            "limit": limit, "budget": budget_chars}


def core_input(conn, *, offset: int = 0, limit: int = 100, budget_chars: int = CORE_BUDGET,
               headroom: float = 0.2) -> dict:
    """What a scheduled job picks the core from, one page at a time.

    `items`: the accepted current claims of the core kinds that do not go in by themselves
    (reviewed corrections do), by (kind, id), each {id, kind, since, reviewed, text};
    `total` counts them all. `room`: characters left for picks after the header and corrections.
    `stamp` (first page only, None on later pages): when accepted memory last changed
    (`memory_stamp`), to send back with the pick, so a change made while the job reads stays newer
    than it; a job whose `stamp` is not after `picked.seen` has nothing new to pick. `picked`:
    the stored pick ({at, ids, seen, refused}), or None.
    """
    rows = _order(c for c in accepted_current(conn, _IN_CORE) if not _always(c))
    fixed = compile_core(conn, budget_chars, headroom, picked=[])
    return {"total": len(rows), "offset": offset, "stamp": memory_stamp(conn) if offset == 0 else None,
            "room": max(0, fixed["limit"] - fixed["chars"]), "picked": picks(conn),
            "items": [{"id": r["id"], "kind": r["kind"], "since": _day(r["since"]),
                       "reviewed": _reviewed(r), "text": r["text"]} for r in rows[offset:offset + limit]]}


def pick(conn, claim_ids: list[int], stamp: str | None, *, actor: str, now: str | None = None) -> dict:
    """Store which claims fill the core after the corrections, best first.

    `stamp` is the `core_input` stamp the picker read before it chose: the pick covers the memory
    as of then, and a change made while the job ran counts as new. It is stored as `seen`, never
    later than the newest change (a made-up future stamp cannot hide changes); without one
    `stamp_required`, unparsable `invalid_stamp`. Each id that is not an accepted current claim of a core kind, or that goes in by itself, is
    refused on its own ({id, error}); the rest are stored as the newest pick (a `core_picked`
    ledger event). Nothing is stored when every id is refused. Returns {picked, refused}.
    """
    if not stamp:
        raise LedgerRejected("stamp_required")
    try:
        seen = _fmt(parse_time(stamp))
    except (TypeError, ValueError):
        raise LedgerRejected("invalid_stamp") from None
    picked, refused, known = [], [], {c["id"]: c for c in claims(conn)}
    for claim_id in dict.fromkeys(claim_ids):
        row = known.get(claim_id)
        error = ("not_found" if row is None
                 else "not_current" if row["review_status"] != "accepted" or not row["current"] else "not_core_kind" if row["kind"] not in CORE_KINDS
                 else "always_in" if _always(row) else None)
        if error:
            refused.append({"id": claim_id, "error": error})
        else:
            picked.append(claim_id)
    if picked:
        with _tx(conn):
            _event(conn, None, PICKED, actor, now or _now(), ids=picked,
                   seen=min(seen, memory_stamp(conn)), refused=len(refused))
    return {"picked": picked, "refused": refused}


def picks_health(conn, now: str | None = None) -> dict:
    """Whether the stored pick keeps up with accepted memory.

    Red (`behind_days` above PICKS_MAX_BEHIND_DAYS) when a change to accepted memory after what
    the pick had seen (`seen`, the stamp its job read) has waited more than two days for a new pick. Green before the first pick (an
    install without the job keeps the reviewed-only core). Counts and times only.
    """
    now = now or _now()
    stored = picks(conn)
    out = {"status": "green", "picked_at": None, "age_days": None, "behind_days": 0.0,
           "picked": 0, "refused": 0}
    if stored is None:
        return out
    unseen = conn.execute(f"SELECT min(at) FROM ledger_events WHERE action NOT IN {_NOT_MEMORY} AND at > ?",
                          (stored["seen"],)).fetchone()[0]
    days = lambda since: round((_parse(now) - _parse(since)) / timedelta(days=1), 2)  # noqa: E731
    out.update(picked_at=stored["at"], age_days=days(stored["at"]),
               behind_days=max(0.0, days(unseen)) if unseen else 0.0,
               picked=len(stored["ids"]), refused=stored["refused"])
    if out["behind_days"] > PICKS_MAX_BEHIND_DAYS:
        out["status"] = "red"
    return out


def published_core(core_dir: str | Path | None) -> dict | None:
    """The published core block (`core.md` in `core_dir`), or None when nothing is published.

    The sidecar serves this to Hermes and the memory page shows the same file, so both agree.
    """
    if core_dir is None or not (Path(core_dir) / "core.md").exists():
        return None
    target = (Path(core_dir) / "core.md").resolve()
    # Bytes: read_text turns "\r\n" into "\n", and the text would no longer hash to the manifest's sha256.
    return {"source": "published", "file": target.name, "text": target.read_bytes().decode("utf-8")}


def core_freshness(conn, core_dir: str | Path, budget_chars: int | None = None,
                   headroom: float = 0.2) -> dict:
    """Whether the published core (`core.md` and its manifest `core.json` in `core_dir`) still matches the ledger.

    Compiles in memory (writes nothing) at `budget_chars` (default: the published manifest's
    budget, else CORE_BUDGET). The compiled text holds nothing that varies with the clock (the
    dates are the claims' own), so the published core is current exactly when `core.md` is that
    text and `core.json` names its sha256 (a publish cut short can leave one of them behind).
    `missing` counts the claims the core would carry now that the published core does not, `extra`
    those it carries that it would no longer carry; both are for display (a change of date, header
    or budget alone shows 0 and 0 and is still stale). Counts only, never claim text.

    `status` is red with `reason` `core_stale` when either differs, `core_unpublished`
    when nothing is published while the core would carry claims, `core_unreadable` when
    one of the two files is missing or cannot be read.
    """
    manifest_path = Path(core_dir) / "core.json"
    out = {"status": "green", "reason": None, "published_sha": None, "missing": 0, "extra": 0,
           "compiled_at": None}
    manifest = None
    if manifest_path.exists() or (Path(core_dir) / "core.md").exists():
        try:
            served = published_core(core_dir)["text"]
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            published_ids = {int(i) for i in manifest["claim_ids"]}
        except (OSError, ValueError, KeyError, TypeError):
            return {**out, "status": "red", "reason": "core_unreadable"}
    budget = budget_chars or (manifest or {}).get("budget") or CORE_BUDGET
    compiled = compile_core(conn, int(budget), headroom)
    now_ids = set(compiled["claim_ids"])
    if manifest is None:
        if now_ids or compiled["dropped_ids"]:
            return {**out, "status": "red", "reason": "core_unpublished", "missing": len(now_ids)}
        return out
    out.update(published_sha=manifest.get("sha256"), compiled_at=manifest.get("compiled_at"),
               missing=len(now_ids - published_ids), extra=len(published_ids - now_ids))
    digest = hashlib.sha256(compiled["text"].encode("utf-8")).hexdigest()
    if served != compiled["text"] or manifest.get("sha256") != digest:
        out.update(status="red", reason="core_stale")
    return out


def _replace(path: Path, write) -> None:
    """Make `path` whole or leave it as it was: `write` makes a temporary file, renamed over `path`."""
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    try:
        write(temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_stale(conn, out_dir: str | Path, budget_chars: int | None = None) -> dict | None:
    """After anything that may change accepted memory: publish the core when the published one no longer
    matches the ledger (`core_freshness`), and return its manifest; else None. No caller guesses which decision does."""
    if core_freshness(conn, out_dir, budget_chars)["status"] == "green":
        return None
    return publish_core(conn, out_dir, budget_chars)


def publish_core(conn, out_dir: str | Path, budget_chars: int | None = CORE_BUDGET, headroom: float = 0.2) -> dict:
    """Write the compiled core as `core-<sha>` files and repoint core.md/core.json, each replaced whole: a write cut
    short leaves a whole core, and blocks no later one. The version is recorded first: when the ledger cannot be
    written the published core stays stale, so the next decision tries again. `budget_chars` None keeps the budget
    of the core published there."""
    out = Path(out_dir)
    if budget_chars is None:
        try:
            budget_chars = int(json.loads((out / "core.json").read_text(encoding="utf-8"))["budget"])
        except (OSError, ValueError, KeyError, TypeError):
            budget_chars = CORE_BUDGET
    out.mkdir(parents=True, exist_ok=True)
    compiled = compile_core(conn, budget_chars, headroom)
    data = compiled["text"].encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    stem = "core-" + digest[:12]
    manifest = {"schema": "quoth-core/1", "sha256": digest, "file": stem + ".md",
                "claim_ids": compiled["claim_ids"], "dropped_ids": compiled["dropped_ids"],
                "chars": compiled["chars"], "limit": compiled["limit"], "budget": budget_chars,
                "compiled_at": _now()}
    with _tx(conn):
        conn.execute("INSERT OR IGNORE INTO core_versions(sha256, content, claim_ids, budget)"
                     " VALUES (?,?,?,?)", (digest, compiled["text"],
                                           json.dumps(compiled["claim_ids"]), budget_chars))
    md, js = out / (stem + ".md"), out / (stem + ".json")
    for path, payload in ((md, data), (js, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())):
        def write(temporary, payload=payload):
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444), "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        _replace(path, write)
    for path in (md, js):
        _replace(out / ("core" + path.suffix), lambda temporary, path=path: temporary.symlink_to(path.name))
    return {**manifest, "path": str(out / "core.md")}
