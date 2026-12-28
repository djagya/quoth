"""The index contract: what a release stores for a fixed vault, pinned by content, and the
code that stores it, pinned by file.

A manifest carries two numbers (`quoth.refresh`): INDEX_CONTRACT, for the rows a build stores,
and EMBEDDING_CONTRACT, for the vector of a passage. An index built under other numbers is
refused, so a change in either must raise it, and an edit that changes neither (a comment,
unused code) must not. The sample cannot show every form a note can take, so the code of each
file that builds the index is pinned too: an edit there asks for a look. Every digest is of
invented notes. To compare the content digests with an earlier release, run this module
without pytest on its code and on this tree:

    PYTHONPATH=<its src> python tests/test_index_contract.py
    PYTHONPATH=src python tests/test_index_contract.py
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from quoth import ingest, scopes
from quoth import refresh as R
from quoth import vault as vault_rules
from quoth.chunker import passage_text
from quoth.cli import main
from quoth.db import connect_read_only, list_migrations, open_db
from quoth.embed import backends
from quoth.embed.store import embed_chunks
from quoth.freshness import status, successor
from quoth.links import Resolver
from quoth.nightly import gate_mode
from quoth.scopes import load_config

# {contract version: digest of the content}. A new digest gets a new version, never the old
# one's place: indexes built under the old version are out there and hold the old content (scope
# labels aside: every refresh under other scope rules writes them anew).
INDEX_PINS = {1: "0397d10b1acef07adc947790ca984ad683746c7d80bedd9e7d03079bb29c6e88"}
EMBEDDING_PINS = {1: "d43ca7b6bd0a4fb3f6b5917680f83862454423af413b0069f81baac647cc2a23"}

# The files that build an index, and the digest of each one's code (`code_digest`), besides
# the migrations it applies.
INDEX_FILES = ("chunker.py", "db.py", "entities.py", "ingest.py", "links.py", "scopes.py", "vault.py",
               "embed/store.py", "embed/backends.py")
CODE_PINS = {
    "chunker.py": "a8a22d847e7236f8e69fe96a698c9f4da66af8c1e450fed0c04b48464c277408",
    "db.py": "32691f0e1a58843dcfaa933127c2f19b970fcf0173b3f95210b525bdadaf677a",
    "entities.py": "2591cb066ed0193f51ad70cbf403409dc6dfbec62d55029a301814b17effabe2",
    "ingest.py": "56dc46e1df9f78d2a7b8c21869b69265eab1eeebeab8bccc4d699d0d4eccb146",
    "links.py": "a6bcef879ea6a4cd545a8fb4c83f5c25b028c4e4d7baea4409ca59b8c3c1c8fa",
    "scopes.py": "41b98acd1d47179c2a571dab0faf2c898f4f1644f9e9f9616f13baff48268ecf",
    "vault.py": "6323696214c674ebd6a8c22e1a5fda792dae669e98bccd6a289c6b42a6941905",
    "embed/store.py": "28576ba5e75d096e95b8469837e34726b95611af2ecb4f76ccc1d0189500006c",
    "embed/backends.py": "b25a30fa196056a5dd5bc45022f311b2440fea9a8f1ac9110462048f215f0cc9",
    "migrations/0001_evidence.sql": "116387c48c026b23607116ad6f52af4093fca13a23d4b4d75da28148431f5e06",
}
# The other quoth modules those files may import, and why each needs no pin.
NOT_PINNED = {"paths": "where the model files are: it cannot change what is stored"}

VOLATILE = {"ingested_at", "applied_at", "vector"}  # clock times; vectors are checked on their own


class TextEmbedder:
    """A vector that names its text: 32 fractions from the text's SHA-256, of length one, so
    a store that rounds or halves them holds another vector."""
    spec = SimpleNamespace(name="bge-m3", dim=1024)

    def __init__(self):
        self.text_of = {}

    def embed_passages(self, texts):
        out = np.zeros((len(texts), 1024), dtype="<f4")
        for row, text in zip(out, texts):
            raw = [byte + 1 for byte in hashlib.sha256(text.encode()).digest()]
            length = math.sqrt(sum(x * x for x in raw))  # plain Python: the same bits everywhere
            row[:32] = [x / length for x in raw]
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
                 "##### Level five\nEvery stop word: What Where When Which Whose Were Does This That Then There "
                 "These Those They Their Сколько Почему Какой Какая Какое Какие Который Была Было Также Итак "
                 "Только Если Чтобы Когда.\n\n###### Level six [[Маяк]]\nText.\n\n"
                 "## Only a heading\n\n## Lamps\n" + LINES + "\n\n# Second top\nTail text.\n\n\n",
    "Маяк.md": "# Маяк\n" + SENTENCES + "\n\n## Редко\n" + SPARSE + "\n\n## Слова\n" + WORDS + "\n\n## Буквы\n" + LETTERS + "\n\n## 灯台\n" + WIDE + "\n",
    "Links.md": "---\nrelated: [[Osmark]]\n---\n# Links\n[[Osmark]] [[osmark|the town]] ![[Osmark#History]] [[#Links]]\n"
                "[[Twin]] [[A/Twin]] [[Nowhere]] [[Secret]] [[./WORK/Plan]] [[WORK/Plan.md#^block]] [[Маяк]]\n"
                "[plan](WORK/Plan.md) [spaced](<Two Words.md> \"title\") [coded](Two%20Words.md#Part%20one)\n"
                "[web](https://example.org/a.md) [image](a.png) [self](#Links) ![pic](Osmark.md) [[/Osmark]]\n"
                "`[[Osmark]]` and \\[no](Osmark.md) [nested [x]](Osmark.md) [[Health/Sleep]] [up](../Osmark.md)\n\n"
                "```md\n# not a heading\n[[Osmark]]\n~~~\n```\n~~~\n## nor this\n```\n~~~\n## After the fences\n"
                "Text [[Osmark]].\n\n| link | note |\n| --- | --- |\n| [[Osmark\\|the town]] | [[Osmark#History\\|then]] |\n\n"
                "``one ` then [[Osmark]]`` [upper](Osmark.MD) [single](Osmark.md 'a title')\n\n"
                "``two ` and ` then [[Маяк]]``\n\n"
                "    ```\n## Not in a fence [[Osmark]]\n    ```\n",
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
            out[name] = [{k: v for k, v in dict(row).items() if k not in VOLATILE} for row in rows]
        out["sql"] = sorted(" ".join(re.sub(r"--[^\n]*", "", row[0]).split()) for row in conn.execute(
            "SELECT m.sql FROM sqlite_master m JOIN pragma_table_list t ON t.name = m.tbl_name"
            " AND t.schema = 'main' AND t.type != 'shadow' WHERE m.sql IS NOT NULL"))
        for path, heading, text, meta, vector in conn.execute(
                "SELECT s.path, c.heading_path, c.text, v.metadata, e.vector FROM embeddings e"
                " JOIN chunks c ON c.id = e.chunk_id JOIN source_versions v ON v.id = c.source_version_id"
                " JOIN sources s ON s.id = v.source_id"):
            expected = TextEmbedder().embed_passages([passage_text(path, heading, text, meta)])[0].tobytes()
            assert vector == expected, f"the stored vector of a chunk of {path} is not the embedder's"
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
    """The vector a build stores for each fixed chunk row; it names the exact text embedded."""
    conn, embedder = open_db(tmp / "passages.db"), TextEmbedder()
    for i, (path, heading, text, meta) in enumerate(PASSAGES, 1):
        conn.execute("INSERT INTO sources(id, path, scope) VALUES (?, ?, 'general')", (i, path))
        conn.execute("INSERT INTO source_versions(id, source_id, content_hash, mtime_ns, size_bytes, metadata)"
                     " VALUES (?, ?, 'h', 1, 1, ?)", (i, i, json.dumps(meta)))
        conn.execute("INSERT INTO chunks(id, source_version_id, heading_path, line_start, line_end, text)"
                     " VALUES (?, ?, ?, 1, 1, ?)", (i, i, heading, text))
    embed_chunks(conn, embedder, batch_size=3)
    out = [[row[0], row[1].hex()] for row in conn.execute(
        "SELECT chunk_id, vector FROM embeddings ORDER BY chunk_id")]
    conn.close()
    return out


def embedding_content(tmp: Path) -> list:
    spec = backends.MODELS["bge-m3"]
    return [passages_embedded(tmp), [spec.backend, spec.source_id, spec.dim, spec.query_prefix, spec.passage_prefix]]


# ---------------------------------------------------------------- the code that builds an index

def code_digest(path: Path) -> str:
    """Of a module's code without comments and docstrings, or of SQL without comments."""
    source = path.read_text(encoding="utf-8")
    if path.suffix == ".sql":
        code = " ".join(re.sub(r"--[^\n]*|/\*.*?\*/", " ", source, flags=re.DOTALL).split())
    else:
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if (isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and ast.get_docstring(node) is not None):
                node.body = node.body[1:] or [ast.Pass()]
        code = ast.unparse(tree)
    return hashlib.sha256(code.encode()).hexdigest()


def quoth_imports(source: str, package: list[str]) -> set[str]:
    """The quoth modules a module of ``package`` imports, as dotted names inside quoth."""
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            if node.module:
                names.append(".".join([*base, node.module]))
            else:  # `from .. import paths`
                names += [".".join([*base, a.name]) for a in node.names]
    return {name.removeprefix("quoth.") for name in names if name.split(".")[0] == "quoth"}


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def test_a_change_in_what_is_stored_needs_a_new_index_contract(tmp_path):
    built = digest(index_content(tmp_path))
    assert built == INDEX_PINS.get(R.INDEX_CONTRACT), (
        "A build of the sample vault stores other rows than INDEX_CONTRACT"
        f" {R.INDEX_CONTRACT} does: every index out there is now different from what this code builds."
        " Only the scope rules in scopes.toml changed? Then replace the digest in place: the next refresh labels"
        " every note again. Otherwise raise INDEX_CONTRACT in src/quoth/refresh.py, add the new digest below the old one, and write"
        f" 'Index rebuild needed: yes' in CHANGELOG.md. New digest: {built}")


def test_a_change_in_a_passages_vector_needs_a_new_embedding_contract(tmp_path):
    built = digest(embedding_content(tmp_path))
    assert built == EMBEDDING_PINS.get(R.EMBEDDING_CONTRACT), (
        "The text given to the embedder, or how its vector is stored, changed. Raise"
        " EMBEDDING_CONTRACT in src/quoth/refresh.py and add the new digest below the old one: a stored"
        f" vector is no longer what this code computes, so none is reused. New digest: {built}")


def test_the_code_that_builds_an_index_is_pinned():
    src = Path(backends.__file__).parents[1]
    files = [*INDEX_FILES, *(f"migrations/{name}" for _, name, _ in list_migrations())]
    built = {name: code_digest(src / name) for name in files}
    moved = {name: value for name, value in built.items() if CODE_PINS.get(name) != value}
    assert built == CODE_PINS, (
        "The code that builds an index changed. 1. Run this module on the release before the change and"
        " on this tree (the command is in its docstring). 2. If the content digests are the same and the"
        " edited behaviour is in the sample notes, replace the file's pin in CODE_PINS; for"
        " embed/backends.py first show the same token ids or vectors on the real model. 3. Otherwise raise"
        " INDEX_CONTRACT (other rows) or EMBEDDING_CONTRACT (other vectors) in src/quoth/refresh.py, add the"
        " content digest under the new number and write 'Index rebuild needed: yes' in CHANGELOG.md."
        f" New pins: {json.dumps(moved)}")


def test_a_build_asks_for_the_model_the_manifest_names(tmp_path, monkeypatch):
    """refresh.py has no code pin: this is its one call that decides whose vectors are stored."""
    asked = []
    monkeypatch.setattr(R, "_model_digest", lambda: "the model files are not on a test machine")
    monkeypatch.setattr(R, "get_embedder", lambda *a, **kw: asked.append((a, kw)) or TextEmbedder())
    write(tmp_path / "vault", {"A.md": "# A\nFirst note.\n"}, 0)
    R.snapshot(tmp_path / "a.db", tmp_path / "vault", threads=3)
    assert asked == [(("bge-m3",), {"threads": 3})]


def test_a_comment_or_a_docstring_moves_no_code_pin(tmp_path):
    for suffix, code, same, other in (
            (".py", "'Module.'\nLIMIT = 8\ndef f(x):\n    'Docstring.'\n    return x[:LIMIT]  # why\n",
             "LIMIT = 8\n\n\ndef f(x):\n    return x[:LIMIT]\n", ("LIMIT = 8", "LIMIT = 9")),
            (".sql", "-- A table.\nCREATE TABLE t (\n    a TEXT  -- why\n);\n",
             "CREATE TABLE t (\n    /* other */ a TEXT\n);\n", ("a TEXT", "a BLOB"))):
        digests = []
        for i, text in enumerate((code, same, code.replace(*other))):
            (tmp_path / f"{i}{suffix}").write_text(text, encoding="utf-8")
            digests.append(code_digest(tmp_path / f"{i}{suffix}"))
        assert digests[0] == digests[1] != digests[2], suffix


def test_the_files_that_build_an_index_import_no_unpinned_module():
    src = Path(backends.__file__).parents[1]
    pinned = {name.removesuffix(".py").replace("/", ".") for name in INDEX_FILES}
    for name in INDEX_FILES:
        used = quoth_imports((src / name).read_text(encoding="utf-8"), ["quoth", *Path(name).parts[:-1]])
        assert used <= pinned | NOT_PINNED.keys(), (
            f"{name} imports {used - pinned - NOT_PINNED.keys()}, which no code pin covers: add it to"
            " INDEX_FILES, or to NOT_PINNED with why it cannot change what is stored")


# ---------------------------------------------------------------- indexes of earlier releases

# `index_code_digests` as v0.22.0 published it, and the three files v0.17.0 to v0.20.5 had otherwise.
V0_22_0 = {
    "chunker.py": "78861e311a55d68275cc91f02599f073f64508bff91b64f4aa112864f5aaf429",
    "db.py": "cf428e7c7af0f232253b025bfe0c4d1c7fac9131bec30dd433c4f557d5dfe2e3",
    "dense.py": "ee3f6f90f67af11da5b48ddfd20c0451cb8dd476d510295a0554fcd828c17452",
    "embed/backends.py": "9dd79f2ed093203a9058a7ff6911881bdc349a970c091322036425b6577b6e8d",
    "embed/store.py": "cd8243cad7175f9c2f98176f74ebea321bdffc5259dd6b84b243f66be5e151a1",
    "entities.py": "85a7b2330d70fc84c24d740d41735cfc2cf821ed78d7595b87597e41bf0db11e",
    "freshness.py": "51a877303a8b54b43c1fa48864617c08c0fc62220d4b4b5965500582a4fc00b2",
    "ingest.py": "cefbc3dca625cb08fb94db2316578812b72acf77685fb5d0a94f8170ff1b8e61",
    "links.py": "4e124fc0027323c46d5f19cb190288b9048c5b7ed54b3f31c2949b5ac69e50d8",
    "migrations/0001_evidence.sql": "0c10c013dc2889a5dfaf7d239bc12c53e43d78111c0dfba4424816da7a334225",
    "refresh.py": "ef27bb96cbf887f13da17093efbe8d96e80a7737a1620a919bf3350c01b35ba9",
    "scopes.py": "3cabbcf21b85cb240d1b441956e3b097120a4d15a11deb0146861340ea1533b6",
    "scopes.toml": "17ad10d0d6d994d7610e0b0b9df86c7fcd3d1e5128c5ab4bb9e16b2dfd077b57",
    "vault.py": "b4c56b82779fcdc985e66904d3a38e506c28c3ef0f937b74ea45a92608a43f3a",
}
V0_20_5 = {**V0_22_0,
           "ingest.py": "9c93815734e3d70529ff2623b726d03b9b5a0bd4ba954a783fd67631d79fc7dc",
           "links.py": "d52b93ff3732115b0009c5e372a25c56f3510f2af18450d2a5cd156988200798",
           "scopes.py": "ad003d8b7ce492f8b50be0b9b2c52969631d37fbc2e844bcdff5e3274f287c71"}


# v0.15.0 stored other rows (no links, another schema), with the vector code of v0.22.0.
V0_15_0 = {name: value for name, value in V0_22_0.items() if name not in ("links.py", "vault.py")} | {
    "ingest.py": "0a31c4ab19e21d6babe923adc352d1a17341553f9bbf28f19107e597916083d2",
    "scopes.py": "19c04906ae77b5ad941509e5477168332ecde111e5e37c1ac5579d01848922e6",
    "scopes.toml": "213cfad6f48c203c90ab0f493ef268b42e811cbe567bf08e16ea1d68b97ea096",
    "migrations/0001_evidence.sql": "543323533e93e4f0e078b7b420927181a0e18249c215410c689a6702d50e9b15",
    "refresh.py": "bc1775bdffb0efb4d967dd2433f62c767d15e69ba197d24141fb137eaa36058d",
    "freshness.py": "14cbc23d0177e8093a87f7cd842ce3dcf70fbde98e4351768ba457e004f69a17"}


def built(tmp_path) -> tuple[Path, Path]:
    vault, db = tmp_path / "vault", tmp_path / "live.db"
    write(vault, {"A.md": "# A\nFirst note.\n", "WORK/B.md": "# B\nSecond note.\n"}, 0)
    R.snapshot(db, vault, embedder=TextEmbedder())
    return db, vault


def rewrite(db: Path, drop=(), **changes) -> None:
    path = db.with_suffix(".manifest.json")
    path.chmod(0o644)
    manifest = {k: v for k, v in json.loads(path.read_text()).items() if k not in drop} | changes
    path.write_text(json.dumps(manifest))


def as_published(db: Path, code: dict) -> None:
    rewrite(db, drop=R.contract(), index_code_digests=code, serving_code_digests={"search.py": "s"},
            code_digests={k: v for k, v in code.items() if k not in ("refresh.py", "freshness.py")} | {"search.py": "s"})


@pytest.mark.parametrize("code", [V0_22_0, V0_20_5], ids=["v0.22.0", "v0.17.0-v0.20.5"])
def test_an_index_of_an_earlier_release_goes_on_and_keeps_its_vectors(tmp_path, code):
    db, vault = built(tmp_path)
    as_published(db, code)
    assert status(db, vault)["state"] == "fresh"
    write(vault, {"C.md": "# C\nThird note.\n"}, 1)
    for name, new in (("next", 1), ("after", 0)):  # the first refresh, and the one after it
        target = tmp_path / f"{name}.db"
        if not new:
            write(vault, {"C.md": None}, 2)
        assert successor(db, target, vault, embedder=TextEmbedder())["action"] == "activation_required"
        manifest = json.loads(target.with_suffix(".manifest.json").read_text())
        assert manifest["embed"]["embedded"] == new and manifest["embed"]["skipped_existing"] == 2
        assert manifest["index_contract"] == 1 and "index_code_digests" not in manifest
        db = target


@pytest.mark.parametrize("drop,change,reason", [
    ((), {"index_contract": 0}, "index_contract"),
    ((), {"index_contract": 2}, "index_contract"),
    ((), {"embedding_contract": 2}, "embedding_contract"),
    (("embedding_contract",), {}, "embedding_contract"),
    (("index_contract",), {}, "index_contract"),
    (("index_contract",), {"index_code_digests": {**V0_22_0, "chunker.py": "edited"}}, "index_contract"),
    (("index_contract",), {"index_code_digests": {**V0_22_0, "extra.py": "x"}}, "index_contract"),
])
def test_an_index_of_another_contract_is_refused(tmp_path, drop, change, reason):
    db, vault = built(tmp_path)
    rewrite(db, drop=drop, **change)
    write(vault, {"C.md": "# C\nThird note.\n"}, 1)
    refused = {"state": "incompatible", "reasons": [reason]}
    assert status(db, vault) == refused
    assert successor(db, tmp_path / "no.db", vault) == {"status": refused, "action": "none"}
    with pytest.raises(ValueError, match=reason):
        R.refresh(db, tmp_path / "no.db", vault, embedder=TextEmbedder())
    assert not (tmp_path / "no.db").exists()


# ---------------------------------------------------------------- a full build that keeps vectors

def test_a_rebuild_reuses_every_vector_whose_passage_is_unchanged(tmp_path, monkeypatch):
    old, vault = built(tmp_path)
    write(vault, {"A.md": "# A\nFirst note, edited.\n"}, 1)
    monkeypatch.setattr(R, "INDEX_CONTRACT", R.INDEX_CONTRACT + 1)
    assert status(old, vault)["reasons"] == ["index_contract"]
    embedder, before = TextEmbedder(), R.sha(old)
    manifest = R.snapshot(tmp_path / "new.db", vault, embedder=embedder, vectors_from=old)
    assert list(embedder.text_of.values()) == ["A\n# A\nFirst note, edited."]
    assert (manifest["embed"]["embedded"], manifest["embed"]["reused"]) == (1, 1)
    assert status(tmp_path / "new.db", vault)["state"] == "fresh" and R.sha(old) == before
    R.snapshot(tmp_path / "whole.db", vault, embedder=TextEmbedder())
    assert stored(tmp_path / "new.db") == stored(tmp_path / "whole.db")


def test_a_rebuild_keeps_its_vectors_when_the_old_index_is_deleted_under_it(tmp_path):
    old, vault = built(tmp_path)
    write(vault, {"A.md": "# A\nFirst note, edited.\n", "WORK/B.md": None}, 1)

    class Meanwhile(TextEmbedder):  # during the first pass the old release prunes, and a note returns
        def embed_passages(self, texts):
            old.unlink(missing_ok=True)
            write(vault, {"WORK/B.md": "# B\nSecond note.\n"}, 0)
            return super().embed_passages(texts)

    embedder = Meanwhile()
    manifest = R.snapshot(tmp_path / "new.db", vault, embedder=embedder, vectors_from=old)
    assert not old.exists() and list(embedder.text_of.values()) == ["A\n# A\nFirst note, edited."]
    assert manifest["embed"]["reused"] == 1 and status(tmp_path / "new.db", vault)["state"] == "fresh"


@pytest.mark.parametrize("change", [{"embedding_contract": 0}, {"model_manifest_sha256": "other"},
                                    {"db_sha256": "other"}], ids=lambda c: next(iter(c)))
def test_vectors_of_another_embedder_are_not_reused(tmp_path, change):
    old, vault = built(tmp_path)
    rewrite(old, **change)
    with pytest.raises(ValueError, match="cannot reuse these vectors"):
        R.snapshot(tmp_path / "new.db", vault, embedder=TextEmbedder(), vectors_from=old)
    assert not list(tmp_path.glob("new.*"))


def test_an_older_index_with_the_same_vector_code_is_rebuilt_with_its_vectors(tmp_path):
    old, vault = built(tmp_path)
    as_published(old, V0_15_0)
    assert status(old, vault) == {"state": "incompatible", "reasons": ["index_contract"]}
    with pytest.raises(ValueError, match="index_contract"):
        R.refresh(old, tmp_path / "no.db", vault, embedder=TextEmbedder())
    manifest = R.snapshot(tmp_path / "new.db", vault, embedder=TextEmbedder(), vectors_from=old)
    assert (manifest["embed"]["embedded"], manifest["embed"]["reused"]) == (0, 2)


@pytest.mark.parametrize("name", ["chunker.py", "embed/backends.py", "embed/store.py"])
def test_an_older_index_with_other_vector_code_gives_no_vectors(tmp_path, name):
    old, vault = built(tmp_path)
    as_published(old, {**V0_22_0, name: "edited"})
    with pytest.raises(ValueError, match="cannot reuse these vectors"):
        R.snapshot(tmp_path / "new.db", vault, embedder=TextEmbedder(), vectors_from=old)


def test_the_snapshot_command_passes_the_index_whose_vectors_it_reuses(tmp_path, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(R, "snapshot", lambda *args, vectors_from, **kwargs: seen.append(vectors_from) or {})
    command = ["snapshot", "--vault", str(tmp_path), "--target", str(tmp_path / "new.db")]
    assert main([*command, "--vectors-from", "old.db"]) == main(command) == 0
    assert seen == [Path("old.db"), None]


@pytest.mark.parametrize("command", [
    ["refresh", "--allow-scope-contract-change"], ["refresh", "--allow-index-contract-rebase"],
    ["successor", "--allow-index-contract-rebase"]])
def test_no_flag_waves_an_index_through(command, capsys):
    with pytest.raises(SystemExit) as stopped:
        main([*command, "--source", "a.db", "--target", "b.db", "--vault", "."])
    assert stopped.value.code == 2 and command[1] in capsys.readouterr().err


# ---------------------------------------------------------------- scope rules

def test_changed_scope_rules_make_an_index_stale_and_a_refresh_labels_it_again(tmp_path, monkeypatch):
    db, vault = built(tmp_path)
    cfg = replace(load_config(), rules=(("private", ("WORK/",)),))
    for module in (scopes, ingest, vault_rules):
        monkeypatch.setattr(module, "load_config", lambda: cfg)
    assert status(db, vault)["reasons"] == ["scope_rules_changed"]
    successor(db, tmp_path / "next.db", vault, embedder=TextEmbedder())
    with connect_read_only(tmp_path / "next.db") as conn:
        assert dict(conn.execute("SELECT path, scope FROM sources").fetchall()) == {
            "A.md": "general", "WORK/B.md": "private"}
    assert status(tmp_path / "next.db", vault)["state"] == "fresh"
    assert gate_mode(db, tmp_path / "next.db") == "code"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps({"index": digest(index_content(Path(folder).resolve())),
                          "embedding": digest(embedding_content(Path(folder)))}))
    sys.exit()
