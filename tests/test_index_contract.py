"""The index contract: what a release stores for a fixed vault, pinned by content.

A manifest carries two numbers (`quoth.refresh`): INDEX_CONTRACT, for the rows a build stores,
and EMBEDDING_CONTRACT, for the vector of a passage. An index built under other numbers is
refused, so a change here must raise one, and an edit that changes neither (a comment, unused
code) must not. Every digest is of invented notes. The module also runs without pytest against
an older release's code (`PYTHONPATH=<its src> python tests/test_index_contract.py`).
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace

import numpy as np

from quoth import refresh as R
from quoth.chunker import passage_text
from quoth.db import connect_read_only, open_db
from quoth.embed import backends
from quoth.embed.store import embed_chunks
from quoth.links import Resolver

# {contract version: digest}. A new digest gets a new version, never the old one's place:
# indexes built under the old version are out there and hold the old content.
INDEX_PINS = {1: ""}
EMBEDDING_PINS = {1: ""}

VOLATILE = {"ingested_at", "applied_at", "vector"}  # clock times; vectors are checked on their own


class TextEmbedder:
    """A vector that names its text: 32 whole numbers from the text's SHA-256."""
    spec = SimpleNamespace(name="bge-m3", dim=1024)

    def __init__(self):
        self.text_of = {}

    def embed_passages(self, texts):
        out = np.zeros((len(texts), 1024), dtype="<f4")
        for row, text in zip(out, texts):
            row[:32] = list(hashlib.sha256(text.encode()).digest())
            self.text_of[row.tobytes()] = text
        return out


# ---------------------------------------------------------------- the sample vault

LINES = "\n".join(f"Line {i}: the Lantern keeper of Osmark counts {i * 7} lamps." for i in range(60))
SENTENCES = " ".join(f"Предложение {i} о маяке в Осмарке" + (".", "!", "…", "?»")[i % 4] for i in range(90))
SPARSE = "слово " * 75 + "Конец. " + "слово " * 300 + "[[Osmark]] " + "слово " * 60
WORDS = "ровное слово без точек " * 80
LETTERS = "ы" * 2700
WIDE = "灯台守は毎晩ランプを数える。" * 120
BLOB = "QUJD" * 60

FIRST = {
    ".quothignore": "# comment\n\nHealth/\n/Journal/*\n!/Journal/Public.md\n*.draft.md\nlog[0-9].md\n"
                    "note[!a].md\n**/tmp/**\ndeep/**/x.md\nq?.md\n\\#hash.md\none/*/skip.md\nKept.md/\n",
    "Osmark.md": "---\ntitle: \"Osmark\"\naliases: [Lantern Town, 'Осмарк', Osmark]\ntags:\n  - town\n- coast\n"
                 "# a comment\nInvented key: a value\nсвойство: значение\nempty:\nsee: \"[[Plan]]\"\n---\n"
                 "Intro before any heading, 2026-05-22.\n\n# Osmark\n\n## History ##\nFounded in 1873 by Ada Brill's "
                 "crew-mates. What and Когда are not names; Ёлкин and Tom are.\n\n#### Skipped level\nText.\n\n"
                 "## Only a heading\n\n## Lamps\n" + LINES + "\n\n# Second top\nTail text.\n\n\n",
    "Маяк.md": "# Маяк\n" + SENTENCES + "\n\n## Редко\n" + SPARSE + "\n\n## Слова\n" + WORDS + "\n\n## Буквы\n" + LETTERS + "\n\n## 灯台\n" + WIDE + "\n",
    "Links.md": "---\nrelated: [[Osmark]]\n---\n# Links\n[[Osmark]] [[osmark|the town]] ![[Osmark#History]] [[#Links]]\n"
                "[[Twin]] [[A/Twin]] [[Nowhere]] [[Secret]] [[./WORK/Plan]] [[WORK/Plan.md#^block]] [[Маяк]]\n"
                "[plan](WORK/Plan.md) [spaced](<Two Words.md> \"title\") [coded](Two%20Words.md#Part%20one)\n"
                "[web](https://example.org/a.md) [image](a.png) [self](#Links) ![pic](Osmark.md) [[/Osmark]]\n"
                "`[[Osmark]]` and \\[no](Osmark.md) [nested [x]](Osmark.md) [[Health/Sleep]] [up](../Osmark.md)\n\n"
                "```md\n# not a heading\n[[Osmark]]\n~~~\n```\n~~~\n## nor this\n```\n~~~\n## After the fences\n"
                "Text [[Osmark]].\n",
    "A/Twin.md": "# Twin\nFirst twin [up](../Osmark.md) [side](Other.md) [root](Osmark.md) [[/Osmark]].\n",
    "B/Twin.md": "# Twin\r\nSecond twin,\r\nwindows lines [beside](Osmark.md).\r\n",
    "B/Osmark.md": "# Osmark\nA second note of that name.\n",
    "A/Other.md": "\n\nNo heading at all [[../Osmark]] [[./Twin]].\n",
    "Two Words.md": "\ufeff---\naliases: Pair\n---\n# Two Words\n## Part one\nBody.\n",
    "WORK/Plan.md": "---\nalias: The Plan\n...\n# Plan\nMeet on 2026-10-11 at Brill & Co, room 2877.\n",
    "WORK/deep/Нить.md": "---\nunclosed: yes\n# Нить\nЁж идёт.\n",
    "Data.md": "# Data\n## Picture\n" + BLOB + "\n## Mixed\nA key " + BLOB + " " + "with words around it " * 20 + "Z" * 200
                 + "\n## Two fifths\n" + BLOB + " few words" * 34 + "\n",
    "Changing.md": "# One\n" + LINES + "\n\n# Two\nBefore [[Osmark]].\n",
    "Leaving.md": "# Leaving\nDeleted in step two, back in step three.\n",
    "Moving.md": "# Moving\nThe same text under a new name.\n",
    "Turning.md": "# Turning\nExcluded in step two.\n",
    "Empty.md": "",
    "Blank.md": "\n\n   \n",
    # Kept out of the index:
    "Secret.md": "---\nquoth: exclude\n---\n# Secret\n[[Osmark]]\n",
    "Listed.md": "---\nquoth: [other, Exclude]\n---\nhidden\n",
    "ASSISTANT/Dream.md": "# Dream\n", "attachments/a.md": "x\n", ".hidden.md": "x\n", ".obsidian/a.md": "x\n",
    "Health/Sleep.md": "x\n", "Journal/Private.md": "x\n", "Journal/sub/p.md": "x\n", "a.draft.md": "x\n",
    "log1.md": "x\n", "noteb.md": "x\n", "A/tmp/b/c.md": "x\n", "deep/er/x.md": "x\n", "q1.md": "x\n",
    "#hash.md": "x\n", "one/a/skip.md": "x\n", "picture.txt": "x\n",
    # Beside what the rules match, and so in it:
    "Journal/Public.md": "# Public\nKept by a negation.\n", "logx.md": "kept\n", "notea.md": "kept\n",
    "A/Health.md": "kept\n", "A/Journal/x.md": "kept\n", "one/a/b/skip.md": "kept\n", "Kept.md": "kept\n",
}
SECOND = {
    "Changing.md": "# One\n" + LINES.replace("Line 30:", "Line thirty:") + "\n\n# Two\nAfter [[Leaving]].\n",
    "Leaving.md": None, "Moving.md": None, "A/Moved.md": FIRST["Moving.md"],
    "Turning.md": "---\nquoth: exclude\n---\n# Turning\nExcluded in step two.\n",
    "New.md": "# New\nAdded in step two.\n", "logx.md": FIRST["logx.md"],  # the same text, saved again
}
THIRD = {"Leaving.md": FIRST["Leaving.md"], ".quothignore": FIRST[".quothignore"] + "New.md\n"}


def write(vault: Path, notes: dict, step: int) -> None:
    for i, (name, text) in enumerate(notes.items()):
        path = vault / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode() + (b"\xff bad byte\n" if name == "WORK/Plan.md" else b""))
        os.utime(path, (1_700_000_000 + 1000 * step + i,) * 2)


def stored(db: Path) -> dict:
    """Every table's rows and SQL (without comments), by table name; vectors are checked here."""
    out = {}
    with connect_read_only(db) as conn:
        for name, kind in conn.execute("SELECT name, type FROM pragma_table_list WHERE schema = 'main'"
                                       " AND type IN ('table', 'virtual') AND name NOT LIKE 'sqlite_%'"
                                       " ORDER BY name").fetchall():
            rows = conn.execute(f"SELECT {'rowid AS id, ' if kind == 'virtual' else ''}* FROM {name}").fetchall()
            out[name] = [{k: row[k] for k in row.keys() if k not in VOLATILE} for row in rows]
        out["sql"] = sorted(" ".join(re.sub(r"--[^\n]*", "", row[0]).split()) for row in conn.execute(
            "SELECT m.sql FROM sqlite_master m JOIN pragma_table_list t ON t.name = m.tbl_name"
            " AND t.schema = 'main' AND t.type != 'shadow' WHERE m.sql IS NOT NULL"))
        for path, heading, text, meta, vector in conn.execute(
                "SELECT s.path, c.heading_path, c.text, v.metadata, e.vector FROM embeddings e"
                " JOIN chunks c ON c.id = e.chunk_id JOIN source_versions v ON v.id = c.source_version_id"
                " JOIN sources s ON s.id = v.source_id"):
            assert vector == TextEmbedder().embed_passages([passage_text(path, heading, text, meta)])[0].tobytes()
    return out


def index_content(tmp: Path) -> list:
    """What the sample vault's first build and two refreshes store: new, changed, renamed,
    deleted, returning and newly excluded notes."""
    vault, dbs = tmp / "vault", [tmp / f"s{i}.db" for i in range(3)]
    write(vault, FIRST, 0)
    R.snapshot(dbs[0], vault, embedder=TextEmbedder(), batch_size=3)
    write(vault, SECOND, 1)
    R.refresh(dbs[0], dbs[1], vault, embedder=TextEmbedder(), batch_size=3)
    write(vault, THIRD, 2)
    R.refresh(dbs[1], dbs[2], vault, embedder=TextEmbedder(), batch_size=3)
    # Two names that differ only in case cannot both exist on every file system.
    twins = Resolver(["a/Case.md", "A/case.md"]).resolve("wikilink", "a/CASE", "x.md")
    return [*(stored(db) for db in dbs), twins]


# ---------------------------------------------------------------- the vector of a passage

PASSAGES = [  # (path, heading path, text, frontmatter)
    ("Osmark.md", "Osmark > History", "Founded.", {"aliases": ["Lantern Town", " Осмарк  город ", "Osmark", "Lantern Town"]}),
    ("a/Osmark.md", "Osmark", "Heading equals title.", {}),
    ("b/Osmark.md", "", "No heading.", {"alias": "One name"}),
    ("Many.md", "H", "Many names.", {"aliases": [f"Name {i}" for i in range(12)]}),
    ("Long.md", "H", "A long name.", {"aliases": ["long " * 40, 7, None, ""]}),
    ("Both.md", "H", "Both keys.", {"aliases": "First", "alias": "Second"}),
    ("Blob.md", "H", f"Key {BLOB} and {'a' * 199} and {'b' * 200} end.", {}),
    ("Маяк.v2.md", "Маяк > Огни", "Ёж  и   пробелы\n\nстрока", {"tags": ["x"]}),
]


def passages_embedded(tmp: Path) -> list:
    """The exact text whose vector a build stores for each fixed chunk row."""
    conn, embedder = open_db(tmp / "passages.db"), TextEmbedder()
    for i, (path, heading, text, meta) in enumerate(PASSAGES, 1):
        conn.execute("INSERT INTO sources(id, path, scope) VALUES (?, ?, 'general')", (i, path))
        conn.execute("INSERT INTO source_versions(id, source_id, content_hash, mtime_ns, size_bytes, metadata)"
                     " VALUES (?, ?, 'h', 1, 1, ?)", (i, i, json.dumps(meta)))
        conn.execute("INSERT INTO chunks(id, source_version_id, heading_path, line_start, line_end, text)"
                     " VALUES (?, ?, ?, 1, 1, ?)", (i, i, heading, text))
    embed_chunks(conn, embedder, batch_size=3)
    out = [[row[0], embedder.text_of[row[1]]] for row in conn.execute(
        "SELECT chunk_id, vector FROM embeddings ORDER BY chunk_id")]
    conn.close()
    return out


def vector_code(source: str, *, start: str = "OnnxEmbedder") -> str:
    """`start` and every module-level name it reaches, without comments and docstrings.

    No test here can run the real model, so the code that turns a text into its vector is
    pinned as code. It may use no other quoth module than `paths` (where the files are)."""
    tree = ast.parse(source)
    defs = {}
    for node in tree.body:
        names = ([node.name] if isinstance(node, (ast.ClassDef, ast.FunctionDef))
                 else [a.asname or a.name.split(".")[0] for a in node.names] if isinstance(node, (ast.Import, ast.ImportFrom))
                 else [t.id for t in getattr(node, "targets", [getattr(node, "target", None)]) if isinstance(t, ast.Name)])
        defs.update(dict.fromkeys(names, node))
    reached, todo = {}, [start]
    while todo:
        name = todo.pop()
        if name in reached or name not in defs:
            continue
        node = reached[name] = defs[name]
        if isinstance(node, ast.ImportFrom) and node.level:
            assert name == "paths", f"{start} uses {name} from another module, which this test does not see"
        todo += [n.id for n in ast.walk(node) if isinstance(n, ast.Name)]
    for node in reached.values():
        for part in ast.walk(node):
            if (isinstance(part, (ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(part) is not None):
                part.body = part.body[1:] or [ast.Pass()]
    return "\n".join(ast.unparse(reached[name]) for name in sorted(reached))


def embedding_content(tmp: Path) -> list:
    spec = backends.MODELS["bge-m3"]
    return [passages_embedded(tmp), vector_code(Path(backends.__file__).read_text(encoding="utf-8")),
            [spec.backend, spec.source_id, spec.dim, spec.query_prefix, spec.passage_prefix]]


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps({"index": digest(index_content(Path(folder).resolve())),
                          "embedding": digest(embedding_content(Path(folder)))}))
    sys.exit()
