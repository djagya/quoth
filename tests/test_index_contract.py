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
from quoth.db import connect_read_only, open_db
from quoth.embed import backends
from quoth.embed.store import embed_chunks
from quoth.freshness import status, successor
from quoth.links import Resolver
from quoth.nightly import gate_mode
from quoth.scopes import load_config

# {contract version: digest}. A new digest gets a new version, never the old one's place:
# indexes built under the old version are out there and hold the old content.
INDEX_PINS = {1: "70acf3be4389bc43e4c4e85d151f98a1bb9840f4d8ca0b1e6f15ad958fb637c3"}
EMBEDDING_PINS = {1: "5f46f7f29bad248d3c4a351f87cb0995b339b4882809d7a9322afdfe87deb704"}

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
            out[name] = [{k: v for k, v in dict(row).items() if k not in VOLATILE} for row in rows]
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


def test_a_change_in_what_is_stored_needs_a_new_index_contract(tmp_path):
    built = digest(index_content(tmp_path))
    assert built == INDEX_PINS.get(R.INDEX_CONTRACT), (
        "A build of the sample vault stores other rows than INDEX_CONTRACT"
        f" {R.INDEX_CONTRACT} does: every index out there is now different from what this code builds."
        " Raise INDEX_CONTRACT in src/quoth/refresh.py, add the new digest below the old one, and write"
        f" 'Index rebuild needed: yes' in CHANGELOG.md. New digest: {built}")


def test_a_change_in_a_passages_vector_needs_a_new_embedding_contract(tmp_path):
    built = digest(embedding_content(tmp_path))
    assert built == EMBEDDING_PINS.get(R.EMBEDDING_CONTRACT), (
        "The text given to the embedder, or the code that turns it into a vector, changed. Raise"
        " EMBEDDING_CONTRACT in src/quoth/refresh.py and add the new digest below the old one: a stored"
        " vector may no longer be what this code computes, so none is reused. Replace the old digest"
        " only for an edit of the model code that you showed, on the real model, to give the same"
        f" vectors. New digest: {built}")


def test_the_pinned_vector_code_is_the_code_that_runs():
    code = """
import numpy as np
LIMIT = 8
def _norm(m):
    return m / 2
def _l2(m):
    'Docstring.'
    return _norm(m)  # comment
class Other: pass
class OnnxEmbedder:
    'Docstring.'
    def embed(self, x): return _l2(np.asarray(x)[:LIMIT])
"""
    pinned = vector_code(code)
    assert vector_code(code.replace("Docstring.", "Other words.").replace("# comment", "")
                       .replace("class Other: pass", "")) == pinned
    for old, new in (("m / 2", "m / 3"), ("LIMIT = 8", "LIMIT = 9"), ("_l2(np", "(np")):
        assert vector_code(code.replace(old, new)) != pinned, old
    with pytest.raises(AssertionError, match="another module"):
        vector_code("from .maths import _l2\n" + code.replace("def _l2", "def _l3"))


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


@pytest.mark.parametrize("change", [{"embedding_contract": 0}, {"model_manifest_sha256": "other"},
                                    {"db_sha256": "other"}], ids=lambda c: next(iter(c)))
def test_vectors_of_another_embedder_are_not_reused(tmp_path, change):
    old, vault = built(tmp_path)
    rewrite(old, **change)
    with pytest.raises(ValueError, match="cannot reuse these vectors"):
        R.snapshot(tmp_path / "new.db", vault, embedder=TextEmbedder(), vectors_from=old)
    assert not list(tmp_path.glob("new.*"))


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
