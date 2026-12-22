from __future__ import annotations

import os
import sys
import textwrap
import time
from pathlib import Path

import pytest

# Test this checkout's source. `pythonpath` in pyproject.toml puts its src/ and root first on
# sys.path (an editable install may point the interpreter at another checkout); subprocesses
# (the console script, `python -m quoth`) get the same through PYTHONPATH, and this
# interpreter's bin/ leads PATH so `quoth` is its console script.
ROOT = Path(__file__).resolve().parents[1]
os.environ["PYTHONPATH"] = os.pathsep.join(
    [str(ROOT / "src"), str(ROOT)] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                                      if p and p not in (str(ROOT / "src"), str(ROOT))])
os.environ["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
os.environ["TZ"] = "UTC"  # days are shown in the server's zone: one zone, whatever machine runs the suite
time.tzset()

from quoth.db import open_db  # noqa: E402


@pytest.fixture
def zone(monkeypatch):
    """Sets the server's time zone for one test."""
    def pin(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()
    yield pin
    monkeypatch.undo()
    time.tzset()


NOTES = {
    "Vault Conventions.md": """\
        ---
        title: Vault Conventions
        tags: [meta, conventions]
        created: 2026-04-21
        updated: 2026-09-12
        status: active
        ---

        # Vault Conventions

        How this vault is organized. Zettelkasten principles apply.

        ## Folders

        Top-level folders are uppercase.
        """,
    "KNOWLEDGE/Медитация.md": """\
        ---
        tags:
          - практика
          - осознанность
        ---
        # Медитация

        Ежедневная медитация помогает сосредоточиться. Я медитирую по утрам.

        ## Техники

        Дыхательные практики и сканирование тела.
        """,
    "WORK/Quarterly plan.md": """\
        # Quarterly plan

        Ship the ingestion pipeline and the retrieval benchmark.
        """,
    "HEALTH/Bloodwork.md": "# Bloodwork\n\nFerritin was low; the platypus protocol applies.\n",
    "JOURNAL/Session 1.md": "# Session\n\nTalked about the platypus dream.\n",
    "PRIVATE/notes.md": "Private platypus.\n",
    "ME/Diary.md": "Platypus entry.\n",
    "ME/dreams/2026-01-01.md": "Dreamt of a platypus.\n",
    "ME/morning pages/day1.md": "Platypus morning page.\n",
    "ME/Boundaries.md": "Platypus boundaries.\n",
    "ME/Profile.md": "# Profile\n\nPublic platypus fan.\n",
    "PROJECTS/Garden.md": "# Garden\n\nTomatoes and basil grow well in the south bed.\n",
    ".obsidian/workspace.md": "should never be indexed zanzibar\n",
    ".trash/old.md": "trashed zanzibar\n",
    ".git/x.md": "git zanzibar\n",
    "PROJECTS/attachments/a.md": "attachment zanzibar\n",
    "PROJECTS/image.png": "not markdown zanzibar\n",
}


def write_vault(root: Path, notes: dict[str, str] = NOTES) -> Path:
    for rel, body in notes.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body), encoding="utf-8")
    return root


# Hermes's compaction markers (agent/context_compressor.py), copied from there.
SUMMARY_END = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
MERGED_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
MERGED_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"


def hermes_compact(state_db: Path, message_id: int, layout: str = "summary") -> int:
    """Hermes compacts while message `message_id` is the live turn (hermes_state_messages.py): it hides that row
    (active = 0, compacted = 0) and inserts a carrier row holding the summary and the message, with the message's
    timestamp and its `message_uid`, where the fixture has one. `layout`: "summary" (the summary, its end marker, the turn) or "merged" (the turn, the delimiter,
    the summary, its end marker). Returns the carrier's id."""
    import sqlite3
    db = sqlite3.connect(state_db)
    session, ts, content = db.execute("SELECT session_id, timestamp, content FROM messages WHERE id = ?",
                                      (message_id,)).fetchone()
    summary = "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier, the owner talked about the garden."
    carrier = (f"{summary}\n{SUMMARY_END}\n\n{content}" if layout == "summary"
               else f"{MERGED_HEADER}\n{content}\n\n{MERGED_DELIMITER}\n{summary}\n{SUMMARY_END}")
    db.execute("UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", (message_id,))
    carrier_id = db.execute("SELECT max(id) FROM messages").fetchone()[0] + 1
    db.execute("INSERT INTO messages(id, session_id, role, active, compacted, timestamp, content)"
               " VALUES (?, ?, 'user', 1, 0, ?, ?)", (carrier_id, session, ts, carrier))
    if "message_uid" in {r[1] for r in db.execute("PRAGMA table_info(messages)")}:
        db.execute("UPDATE messages SET message_uid = (SELECT message_uid FROM messages WHERE id = ?) WHERE id = ?",
                   (message_id, carrier_id))
    db.commit()
    db.close()
    return carrier_id


def gate_set(path: Path, rows: list[dict]) -> Path:
    """Write golden-v1 rows (adding ``lang``) and their eval set v1 conversion.

    Returns the converted set (``<path stem>.evalset.jsonl`` next to ``path``, fixture
    ``tests``), the file a test's nightly suite names.
    """
    from quoth.evals import convert
    import json
    path.write_text("".join(json.dumps({"lang": "en", **r}) + "\n" for r in rows), encoding="utf-8")
    out = path.with_name(path.stem + ".evalset.jsonl")
    convert("golden-v1", path, out, privacy="public", fixture="tests")
    return out


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    return write_vault(tmp_path / "vault")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "memory.db"


@pytest.fixture
def conn(db_path):
    c = open_db(db_path)
    yield c
    c.close()


class AccessTeam:
    """A synthetic Cloudflare Access team: RSA keys by kid, their key set, and tokens they sign."""

    DOMAIN = "synthetic.cloudflareaccess.com"
    AUD = "synthetic-aud-tag"
    _keys: dict = {}  # kid -> private key, generated once per test session

    @classmethod
    def key(cls, kid: str):
        from cryptography.hazmat.primitives.asymmetric import rsa
        if kid not in cls._keys:
            cls._keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return cls._keys[kid]

    @classmethod
    def certs(cls, *kids: str) -> bytes:
        import json
        from jwt.algorithms import RSAAlgorithm
        keys = [{**json.loads(RSAAlgorithm.to_jwk(cls.key(kid).public_key())), "kid": kid, "alg": "RS256",
                 "use": "sig"} for kid in kids]
        return json.dumps({"keys": keys}).encode()

    @classmethod
    def token(cls, kid: str = "k1", signer: str | None = None, **claims) -> str:
        """Signed by `signer`'s key (default: kid's own) with valid claims unless overridden; None drops one."""
        import time
        import jwt
        now = int(time.time())
        payload = {"aud": [cls.AUD], "iss": "https://" + cls.DOMAIN, "iat": now, "nbf": now, "exp": now + 600,
                   "email": "owner@example.com", **claims}
        return jwt.encode({k: v for k, v in payload.items() if v is not None}, cls.key(signer or kid),
                          algorithm="RS256", headers={"kid": kid})

    @classmethod
    def verifier(cls, fetch=None, clock=lambda: 0.0, **kwargs):
        from quoth.control.access import AccessVerifier
        return AccessVerifier(cls.DOMAIN, cls.AUD, fetch=fetch or (lambda url, timeout: cls.certs("k1")),
                              clock=clock, **kwargs)
