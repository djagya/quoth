"""Read-only evidence service: a note's text rebuilt from its chunks for the note-quote check."""
from quoth.chunker import chunk_markdown
from quoth.evidence_service import note_runs


def test_note_runs_rebuild_the_note_across_chunks_and_split_lines():
    # A note's quote is checked against the whole note: a passage two chunks split, or a line cut in pieces,
    # reads whole again.
    lines = [f"Line {i} says the owner keeps kayak number {i} at the lake house near the pier." for i in range(40)]
    long = " ".join(f"Sentence {i} of the long line tells about the garden." for i in range(60))
    body = "\n".join(lines[:20] + [long] + lines[20:])
    _, chunks = chunk_markdown(body + "\n")
    rows = [(c.line_start, c.line_end, c.text) for c in chunks]
    assert sum(c.line_start == c.line_end == 21 for c in chunks) > 1  # the long line is in pieces
    assert note_runs(rows) == [body]
    across = "near the pier.\nSentence 0 of the long line"  # the end of line 20 and the start of line 21
    assert not any(across in c.text for c in chunks) and across in note_runs(rows)[0]
    assert note_runs(rows[2:])[0].startswith("Sentence")  # lines no chunk holds are left out


def test_a_line_no_chunk_holds_ends_a_run():
    # Words either side of an encoded-data line, or of a heading with nothing under it, are not adjacent.
    long = " ".join(f"Sentence {i} of the long line tells about the garden." for i in range(60))
    for body, before, after in [("I do not\n" + "QUJD" * 400 + "\neat meat anymore\n", "I do not", "eat meat anymore"),
                                ("# A\nI like green\n\n# B\ntea every day " + long + "\n", "I like green", "tea every day")]:
        _, chunks = chunk_markdown(body)
        runs = note_runs([(c.line_start, c.line_end, c.text) for c in chunks])
        assert not any(before in run and after in run for run in runs), runs
        assert any(before in run for run in runs) and any(after in run for run in runs)
