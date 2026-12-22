"""Decision 2A: content-only refresh gate vs strict code gate (synthetic fixtures)."""
import json
from pathlib import Path

from quoth import nightly
from quoth.evals.compare import DEFAULT_TOLERANCES, compare
from quoth.freshness import successor
from quoth.refresh import index_code_digests
from test_nightly import comparison, setup, suite_file
from test_refresh import FakeEmbedder


def content_setup(tmp_path):
    """Serving snapshot whose manifest carries the current index-code digests."""
    src, vault, pointer = setup(tmp_path)
    path = src.with_suffix('.manifest.json')
    data = json.loads(path.read_text())
    data['index_code_digests'] = index_code_digests()
    path.write_text(json.dumps(data))
    return src, vault, pointer


def run(tmp_path, seen):
    """One nightly run with a fake suite evaluator that records what the gate hands it."""
    src, vault, pointer = content_setup(tmp_path)

    def evaluate(*args, mode, note_changes, **kwargs):
        seen.update(mode=mode, note_changes=note_changes)
        return comparison(guard=('regression', 0)), {}
    receipt = nightly.run(pointer=pointer, vault=vault, staging=tmp_path / 'staging',
                          receipts=tmp_path / 'receipts', suite=suite_file(tmp_path),
                          embedder=FakeEmbedder(), suite_evaluate=evaluate,
                          self_check=lambda *a: {'synthetic_fixture': True})
    return receipt


# ---- the gate's two modes ----------------------------------------------------

def _set_receipt(hit, items=None):
    return {'set': {'sha256': 's', 'split': None}, 'status': 'ok',
            'metrics': {'overall': {'stores': {'vault': {'hit@10': hit}}}},
            'items': {'vault_hit@10': items or {}}}


def _tolerances(**kw):
    return nightly.suite_tolerances(
        {**DEFAULT_TOLERANCES, 'metrics': {'metrics.overall.stores.vault.hit@10': {'max_drop': 0.0}}}, **kw)


def test_content_tolerance_boundary_and_code_strictness():
    base = _set_receipt(1.0)
    assert compare(base, _set_receipt(0.97), _tolerances(mode='content'))['exit'] == 0
    assert compare(base, _set_receipt(0.969), _tolerances(mode='content'))['exit'] == 1
    assert compare(base, _set_receipt(0.99), _tolerances(mode='code'))['exit'] == 1


def test_lost_gold_excused_only_for_changed_or_removed_notes():
    a = _set_receipt(1.0, {'q1': True, 'q2': True})
    b = _set_receipt(1.0, {'q1': False, 'q2': False})
    both = compare(a, b, _tolerances(mode='content', excused={'q1', 'q2'}))
    assert both['exit'] == 0 and both['excused_lost_gold'] == ['q1', 'q2']
    # One gold note untouched: that item still blocks.
    one = compare(a, b, _tolerances(mode='content', excused={'q1'}))
    assert one['exit'] == 1 and one['excused_lost_gold'] == ['q1']
    # Code mode never excuses.
    code = compare(a, b, _tolerances(mode='code', excused={'q1', 'q2'}))
    assert code['exit'] == 1 and code['excused_lost_gold'] == []


def test_gate_mode_requires_identical_index_digests(tmp_path):
    old, new = tmp_path / 'old.db', tmp_path / 'new.db'
    digests = {'chunker.py': 'x'}

    def write(db, value):
        db.with_suffix('.manifest.json').write_text(json.dumps(
            {} if value is None else {'index_code_digests': value}))
    write(old, digests)
    write(new, dict(digests))
    assert nightly.gate_mode(old, new) == 'content'
    write(new, {'chunker.py': 'y'})
    assert nightly.gate_mode(old, new) == 'code'
    # The rebase flag excuses only the declared semantics-preserving files.
    assert nightly.gate_mode(old, new, allow_index_contract_rebase=True) == 'code'
    write(old, {'chunker.py': 'x', 'refresh.py': 'a'})
    write(new, {'chunker.py': 'x', 'refresh.py': 'b', 'embed/store.py': 'c'})
    assert nightly.gate_mode(old, new) == 'code'
    assert nightly.gate_mode(old, new, allow_index_contract_rebase=True) == 'content'
    # Legacy manifests: code_digests only; serving-only search.py never decides the mode.
    old.with_suffix('.manifest.json').write_text(json.dumps(
        {'code_digests': {'chunker.py': 'x', 'search.py': 's1'}}))
    new.with_suffix('.manifest.json').write_text(json.dumps(
        {'code_digests': {'chunker.py': 'x', 'search.py': 's2'}, 'index_code_digests': {'x': 'y'}}))
    assert nightly.gate_mode(old, new) == 'content'
    write(old, None)
    write(new, None)
    assert nightly.gate_mode(old, new) == 'code'


# ---- end to end through nightly.run ----------------------------------------

def test_a_content_only_refresh_runs_the_gate_in_content_mode(tmp_path):
    seen = {}
    r = run(tmp_path, seen)
    assert r['outcome'] == 'SWITCH', r['reasons']
    assert seen == {'mode': 'content', 'note_changes': {'a.md': 'gold_note_changed'}}
    assert r['gate_mode'] == r['gate']['mode'] == 'content'
    assert r['gate']['content_max_drop'] == nightly.CONTENT_TOLERANCE
    assert r['gate']['lost_gold_excused'] == 'gold_note_changed_or_removed'
    assert 'a.md' not in Path(r['receipt']).read_text()


def test_a_code_change_runs_the_gate_in_code_mode(tmp_path, monkeypatch):
    # Preflight already refuses undeclared index-code changes, so a run reaches the
    # gate in code mode only when gate_mode() cannot prove content-only; force that.
    monkeypatch.setattr(nightly, 'gate_mode', lambda *a, **k: 'code')
    seen = {}
    r = run(tmp_path, seen)
    assert seen == {'mode': 'code', 'note_changes': None}
    assert r['gate_mode'] == r['gate']['mode'] == 'code'
    assert 'content_max_drop' not in r['gate'] and 'lost_gold_excused' not in r['gate']


def test_note_changes_reports_changed_removed_not_renamed(tmp_path):
    src, vault, pointer = content_setup(tmp_path)
    (vault / 'deleted.md').unlink()
    candidate = tmp_path / 'candidate.db'
    successor(src, candidate, vault, embedder=FakeEmbedder())
    assert nightly.note_changes(src, candidate) == {
        'a.md': 'gold_note_changed', 'deleted.md': 'gold_note_removed'}
    assert nightly.gate_mode(src, candidate) == 'content'
    renamed = tmp_path / 'renamed.db'
    (vault / 'moved.md').write_text((vault / 'a.md').read_text())
    (vault / 'a.md').unlink()
    successor(candidate, renamed, vault, embedder=FakeEmbedder())
    assert nightly.note_changes(candidate, renamed) == {}
