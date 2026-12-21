"""Nightly safety/gate tests: synthetic DBs, no live vault/model/serving writes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import fcntl
import gc
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import weakref

import pytest

from quoth import nightly
from quoth.freshness import successor
from quoth.refresh import sha
from quoth.serving import ServingSnapshot, replace_pointer
from test_freshness import accepted
from test_refresh import FakeEmbedder


def scores(hit=True, recall=1.0, mrr=1.0):
    return {d: {'n': 1, 'hit@10': float(hit), 'mrr@10': mrr,
                'recall@10': recall, 'items': {'q1': hit}}
            for d in ('private', 'synthetic')}


def setup(tmp_path):
    src, vault = accepted(tmp_path)
    pointer = tmp_path / 'serving.db'
    pointer.symlink_to(src)
    (vault / 'a.md').write_text('# Changed\nPrivate sentinel fixture.')
    return src, vault, pointer


def run(tmp_path, evaluate=None, self_check=None, **kwargs):
    src, vault, pointer = setup(tmp_path)
    args = dict(pointer=pointer, vault=vault, staging=tmp_path / 'staging',
                receipts=tmp_path / 'receipts', gate_set=tmp_path / 'golden.jsonl',
                private_runner=tmp_path / 'runner.py', embedder=FakeEmbedder(),
                evaluate=evaluate or (lambda *a: (scores(), scores(), {'synthetic_fixture': True})),
                self_check=self_check or (lambda *a: {'synthetic_fixture': True}))
    args.update(kwargs)
    return nightly.run(**args), src, pointer


def test_gate_exact_threshold_and_zero_gold_guard():
    a, b = scores(), scores(recall=0.99)
    assert nightly.gate(a, b) == ([], {'private': [], 'synthetic': []},
                                  {'private': [], 'synthetic': []})
    b['synthetic']['recall@10'] = 0.989
    assert 'synthetic_recall@10_regressed' in nightly.gate(a, b)[0]
    b = scores(mrr=0.99999)
    assert nightly.gate(a, b)[0] == ['private_mrr@10_regressed']
    a, b = scores(False, 0.0, 0.0), scores(False, 0.0, 0.0)
    a['synthetic']['items'] = {'lost': True, 'gain': False}
    b['synthetic']['items'] = {'lost': False, 'gain': True}
    assert nightly.gate(a, b)[1]['synthetic'] == ['lost']


def test_gate_refuses_nan_and_different_sets():
    a, b = scores(), scores(mrr=float('nan'))
    with pytest.raises(ValueError, match='metric'):
        nightly.gate(a, b)
    b = scores()
    b['private']['items'] = {'other': True}
    with pytest.raises(ValueError, match='item_set'):
        nightly.gate(a, b)


def test_switch_receipt_modes_and_source_unchanged(tmp_path):
    receipt, src, pointer = run(tmp_path)
    assert receipt['outcome'] == 'SWITCH'
    assert pointer.resolve() == Path(receipt['candidate'])
    assert sha(src) == receipt['old']['snapshot_id']
    saved = Path(receipt['receipt'])
    assert saved.stat().st_mode & 0o777 == 0o600
    assert saved.parent.stat().st_mode & 0o777 == 0o700
    payload = json.loads(saved.read_text())
    assert payload['outcome'] == 'SWITCH'
    assert 'items' not in saved.read_text()
    assert 'Private sentinel' not in saved.read_text()


def test_hold_retains_candidate_and_pointer(tmp_path):
    r, src, pointer = run(tmp_path, evaluate=lambda *a: (scores(), scores(False, 0, 0), {}))
    assert r['outcome'] == 'HOLD'
    assert pointer.resolve() == src
    assert Path(r['candidate']).exists()
    assert r['lost_gold_ids'] == {'private': ['q1'], 'synthetic': ['q1']}


def test_failed_probe_rolls_back_no_retention(tmp_path):
    def fail(*a):
        raise RuntimeError('private sentinel')
    r, src, pointer = run(tmp_path, self_check=fail)
    assert r['outcome'] == 'FAIL'
    assert r['rollback'] == 'restored_previous'
    assert pointer.resolve() == src
    assert Path(r['candidate']).exists()
    assert r['reasons'] == ['self_check_failed'] and r['error_class'] == 'RuntimeError'
    assert 'private sentinel' not in Path(r['receipt']).read_text()


class _QueryFake(FakeEmbedder):
    """bge-m3 shaped: the passages' vectors and a query vector of the same kind."""

    def embed_query(self, text):
        import numpy as np
        vector = np.zeros(1024, dtype='<f4')
        vector[0] = 1
        return vector


def test_the_real_gate_and_self_check_load_the_model_once_in_one_process(tmp_path, monkeypatch):
    from conftest import gate_set
    from quoth.embed.backends import HashEmbedder
    from test_freshness import accepted

    class WordVectors(HashEmbedder):
        """Word-matching vectors under the serving model's name: a question finds its note."""

        def __init__(self):
            super().__init__(SimpleNamespace(name='bge-m3', dim=1024, query_prefix='', passage_prefix=''))

    src, vault = accepted(tmp_path)
    (vault / 'later.md').write_text('# Later\nA note added after the snapshot was built.\n')
    pointer = tmp_path / 'serving.db'
    pointer.symlink_to(src)
    row = {'id': 'synthetic-1', 'question': 'original evidence', 'kind': 'ordinary',
           'expected_paths': ['a.md']}
    golden = gate_set(tmp_path / 'golden.jsonl', [row])
    private = tmp_path / 'real-questions-v2.jsonl'
    private.write_text(json.dumps({**row, 'id': 'private-fixture-1'}) + '\n')
    runner = tmp_path / 'fixture-runner.py'
    runner.write_text('''def validate(rows):
    assert rows and len({r['id'] for r in rows}) == len(rows)
def metrics(h5, h10, expected):
    ranks = [i for i, h in enumerate(h10, 1) if h['path'] in expected]
    return {'hit@10': int(bool(ranks)), 'mrr@10': 1 / ranks[0] if ranks else 0}
''')
    made = []

    def load(*a, **kw):  # every copy of bge-m3 this process loads, as a weak reference
        model = WordVectors()
        made.append(weakref.ref(model))
        return model

    monkeypatch.setattr(nightly, 'get_embedder', load)
    held = []

    def quality(*args, **kwargs):  # the stage after the self-check, which loads its own copy
        gc.collect()
        held.append([ref() is not None for ref in made])
        raise RuntimeError('synthetic: no quality set')

    receipt = nightly.run(pointer, vault, tmp_path / 'staging', tmp_path / 'receipts', golden, runner,
                          embedder=WordVectors(), quality_evaluate=quality)
    assert receipt['outcome'] == 'SWITCH', receipt['reasons']
    assert receipt['current_metrics']['private']['mrr@10'] == receipt['candidate_metrics']['private']['mrr@10'] == 1
    assert receipt['self_check'] == {'in_process': True, 'snapshot_id': receipt['new']['snapshot_id'],
                                     'hits': 1, 'tools': ['evidence_bundle']}
    assert len(made) == 1  # the gate's copy answered the self-check: no child, no second load
    assert held == [[False]]  # and the run lets go of it before the quality stage


def test_a_failed_in_process_self_check_names_only_the_tools_error(tmp_path, monkeypatch):
    from quoth import mcp_server

    monkeypatch.setattr(nightly, 'get_embedder', lambda *a, **kw: _QueryFake())

    def broken(**kwargs):
        raise mcp_server.CheckFailed('evidence_bundle', 'RuntimeError')
    monkeypatch.setattr(mcp_server, 'self_check', broken)
    r, src, pointer = run(tmp_path, self_check=nightly.probe)
    assert r['outcome'] == 'FAIL' and r['rollback'] == 'restored_previous'
    assert r['reasons'] == ['self_check_failed']
    assert r['self_check_error'] == {'code': 'probe_tool_error', 'class': 'RuntimeError'}
    assert 'self_check' not in r


def test_the_nightly_fails_a_snapshot_that_serves_nothing_as_the_self_check_does(tmp_path, monkeypatch):
    """One rule, kept by the self-check: a snapshot that answers with no excerpt serves
    nothing. The nightly rolls the pointer back and records the same code."""
    from quoth import scopes

    monkeypatch.setattr(scopes, 'explicit_scopes', lambda: frozenset(scopes.SCOPES))
    r, src, pointer = run(tmp_path, self_check=lambda p, i, e: nightly.probe(p, i, lambda: _QueryFake()))
    assert r['outcome'] == 'FAIL' and r['rollback'] == 'restored_previous'
    assert r['reasons'] == ['self_check_failed']
    assert r['self_check_error'] == {'code': 'probe_tool_error', 'class': 'no_evidence'}


def test_a_self_check_that_does_not_answer_in_time_fails_the_run(tmp_path, monkeypatch):
    """The stdio probe's wait was bounded at 180 s; the in-process check is bounded the same
    way. Zero seconds here: the bound is the subject, so no clock is waited for."""
    from quoth import mcp_server

    entered, release = threading.Event(), threading.Event()

    def stuck(**kwargs):  # a self-check that does not come back
        entered.set()
        release.wait(5)

    monkeypatch.setattr(mcp_server, 'self_check', stuck)
    try:
        with pytest.raises(TimeoutError, match='^self_check_timeout$'):
            nightly.probe(tmp_path / 'serving.db', '0' * 64, lambda: None, seconds=0)
        assert entered.wait(5)
        r, src, pointer = run(tmp_path, self_check=lambda p, i, e: nightly.probe(p, i, e, seconds=0))
        assert r['outcome'] == 'FAIL' and r['rollback'] == 'restored_previous'
        assert r['reasons'] == ['self_check_failed'] and 'self_check_error' not in r
    finally:
        release.set()


def test_the_probe_refuses_a_snapshot_that_is_not_the_one_served(tmp_path):
    src, vault, pointer = setup(tmp_path)
    with pytest.raises(ValueError, match='^probe_snapshot$'):
        nightly.probe(pointer, '0' * 64, _QueryFake)


def test_the_gates_model_reaches_the_self_check_as_an_argument(tmp_path, monkeypatch):
    monkeypatch.setattr(nightly, 'get_embedder', lambda *a, **kw: object())  # a new copy per load
    seen = {}

    def evaluate(old, candidate, gate_set, runner, run_embedder):  # the gate gets the run's loader
        seen['gate'] = run_embedder()
        return scores(), scores(), {}

    def self_check(pointer, identity, run_embedder):  # the self-check gets the same one
        seen['probe'] = run_embedder()
        return {'synthetic_fixture': True}

    r, src, pointer = run(tmp_path, evaluate=evaluate, self_check=self_check)
    assert r['outcome'] == 'SWITCH'
    assert seen['probe'] is seen['gate']  # no module global, no second load: one copy, handed over


def test_disk_shortage_and_failure_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(nightly.shutil, 'disk_usage', lambda *a: SimpleNamespace(free=0))
    r, src, pointer = run(tmp_path)
    assert r['outcome'] == 'FAIL'
    assert r['reasons'] == ['preflight_failed']
    assert pointer.resolve() == src
    assert 'candidate' not in r


def test_fresh_skip_and_lock(tmp_path):
    src, vault = accepted(tmp_path)
    pointer = tmp_path / 'serving.db'
    pointer.symlink_to(src)
    args = (pointer, vault, tmp_path / 'staging', tmp_path / 'receipts', tmp_path / 'golden', tmp_path / 'runner')
    assert nightly.run(*args)['outcome'] == 'SKIP'
    assert not (tmp_path / 'staging').exists()
    with pointer.with_name('serving.db.refresh.lock').open('w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert nightly.run(*args)['outcome'] == 'BUSY'


@pytest.mark.parametrize('bad', ['digest', 'missing', 'manifest', 'regular'])
def test_pointer_invalid_change_retains_old(tmp_path, bad):
    src, vault, pointer = setup(tmp_path)
    serving = ServingSnapshot(pointer)
    candidate = tmp_path / 'candidate.db'
    successor(src, candidate, vault, embedder=FakeEmbedder())
    if bad == 'digest':
        candidate.chmod(0o600)
        with candidate.open('ab') as stream:
            stream.write(b'bad')
    elif bad == 'manifest':
        candidate.with_suffix('.manifest.json').chmod(0o600)
        candidate.with_suffix('.manifest.json').write_text('{}')
    replace_pointer(pointer, candidate)
    if bad == 'missing':
        candidate.unlink()
    if bad == 'regular':
        pointer.unlink()
        pointer.write_text('bad')
    assert serving.poll() == 'rejected'
    with serving.lease() as (conn, identity):
        assert identity == sha(src)
        assert conn.execute('PRAGMA query_only').fetchone()[0] == 1
    health = serving.health()
    assert health['status'] == 'pointer_rejected' and health['snapshot_id'] == sha(src)
    assert health['rejected']['reason'] == {'digest': 'manifest_invalid', 'manifest': 'manifest_invalid',
                                            'missing': 'target_missing',
                                            'regular': 'pointer_not_symlink'}[bad]
    assert str(tmp_path) not in json.dumps(health)  # no paths from the pointer or manifest
    serving.close()


def test_concurrent_call_during_swap_leases_old_until_finished(tmp_path):
    src, vault, pointer = setup(tmp_path)
    candidate = tmp_path / 'candidate.db'
    successor(src, candidate, vault, embedder=FakeEmbedder())
    serving = ServingSnapshot(pointer)
    ready, finish = threading.Event(), threading.Event()
    def in_flight():
        with serving.lease() as (conn, identity):
            ready.set()
            assert finish.wait(5)
            assert conn.execute('PRAGMA query_only').fetchone()[0] == 1
            return identity
    def next_call():
        with serving.lease() as (_, identity):
            return identity
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(in_flight)
        assert ready.wait(5)
        replace_pointer(pointer, candidate)
        # The watcher validates off the lock, then waits for the in-flight call to swap.
        swap = pool.submit(serving.poll)
        threading.Event().wait(0.5)
        assert not swap.done()
        finish.set()
        assert first.result(5) == sha(src)
        assert swap.result(10) == 'admitted'
        assert next_call() == sha(candidate)
    serving.close()


def test_retention_preserves_f4_current_previous_last_hold_and_foreign(tmp_path):
    src, vault, pointer = setup(tmp_path)
    files = []
    for name in ['nightly-current', 'nightly-previous', 'nightly-held', 'nightly-old', 'f4-rollback', 'foreign']:
        candidate = tmp_path / (name + '.db')
        successor(src, candidate, vault, embedder=FakeEmbedder())
        files.append(candidate)
    replace_pointer(pointer, files[0])
    assert nightly.retention(tmp_path, pointer, files[1], str(files[2])) == ['nightly-old.db']
    assert all(p.exists() for p in files if p != files[3])
    assert not files[3].with_suffix('.manifest.json').exists()


def test_retention_leaves_a_held_targets_lock_in_place(tmp_path):
    """A retained lock inode serializes every builder of that target (freshness.successor, docs/FRESHNESS.md);
    unlinking it lets a later process lock a new file while a holder still builds the same target."""
    import fcntl
    src, vault, pointer = setup(tmp_path)
    current, old = tmp_path / 'nightly-current.db', tmp_path / 'nightly-old.db'
    for db in (current, old):
        successor(src, db, vault, embedder=FakeEmbedder())
    replace_pointer(pointer, current)
    lock = old.with_suffix('.lock')
    with lock.open('w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        inode = lock.stat().st_ino
        assert nightly.retention(tmp_path, pointer, current, None) == ['nightly-old.db']
        assert lock.stat().st_ino == inode


def test_cli_help_exposes_command(capsys):
    from quoth.cli import main
    with pytest.raises(SystemExit) as exc:
        main(['refresh-nightly', '--help'])
    assert exc.value.code == 0
    assert '--pointer' in capsys.readouterr().out


def test_real_build_pair_excessive_deletion_fails_closed_with_synthetic_model(tmp_path, monkeypatch):
    import numpy as np
    src, vault, pointer = setup(tmp_path)
    (vault / 'deleted.md').unlink()
    from conftest import gate_set
    row = {'id': 'synthetic-1', 'question': 'old evidence', 'kind': 'ordinary',
           'expected_paths': ['deleted.md']}
    golden = gate_set(tmp_path / 'golden.jsonl', [row])
    private = tmp_path / 'real-questions-v2.jsonl'
    private.write_text(json.dumps({**row, 'id': 'private-fixture-1'}) + '\n')
    runner = tmp_path / 'fixture-runner.py'
    # Synthetic scorer interface; no private payload/code copied into fixtures.
    runner.write_text('''def validate(rows):
    assert rows and len({r['id'] for r in rows}) == len(rows)
def metrics(h5, h10, expected):
    ranks = [i for i, h in enumerate(h10, 1) if h['path'] in expected]
    return {'hit@10': int(bool(ranks)), 'mrr@10': 1 / ranks[0] if ranks else 0}
''')
    class QueryFake(FakeEmbedder):
        def embed_query(self, text):
            vector = np.zeros(1024, dtype='<f4')
            vector[0] = 1
            return vector
    monkeypatch.setattr(nightly, 'get_embedder', lambda *a, **kw: QueryFake())
    receipt = nightly.run(pointer, vault, tmp_path / 'staging', tmp_path / 'receipts',
                          golden, runner, embedder=QueryFake())
    assert receipt['outcome'] == 'FAIL'
    assert receipt['reasons'] == ['gold_drift_excessive']
    assert receipt['gold_drift'] == {'renamed': 0, 'stale': 2,
        'ids': ['private-fixture-1', 'synthetic-1']}
    assert 'current_metrics' not in receipt and 'candidate_metrics' not in receipt
    assert pointer.resolve() == src
    assert not (tmp_path / '__pycache__').exists()
    print('synthetic nightly dry-run:', json.dumps({
        'outcome': receipt['outcome'], 'seconds': receipt['seconds'],
        'gold_drift': receipt['gold_drift']}))


def test_external_pointer_change_during_eval_is_not_overwritten(tmp_path):
    def evaluate(old, candidate, *args):
        pointer = tmp_path / 'serving.db'
        replace_pointer(pointer, candidate)
        return scores(), scores(), {}
    r, src, pointer = run(tmp_path, evaluate=evaluate)
    assert r['outcome'] == 'FAIL'
    assert r['reasons'] == ['recheck_failed']
    assert pointer.resolve() != src


def test_vault_drift_during_eval_holds_pointer(tmp_path):
    def evaluate(*args):
        (tmp_path / 'vault' / 'a.md').write_text('# Drift\nFreshness changed during eval.')
        return scores(), scores(), {}
    r, src, pointer = run(tmp_path, evaluate=evaluate)
    assert r['outcome'] == 'FAIL'
    assert r['reasons'] == ['recheck_failed']
    assert pointer.resolve() == src


def test_cli_real_subprocess_fail_line_and_receipt(tmp_path):
    import subprocess
    import sys
    pointer = tmp_path / 'serving.db'
    pointer.symlink_to(tmp_path / 'missing.db')
    result = subprocess.run([sys.executable, '-m', 'quoth.cli', 'refresh-nightly',
        '--pointer', str(pointer), '--vault', str(tmp_path / 'vault'),
        '--staging', str(tmp_path / 'staging'), '--receipts', str(tmp_path / 'receipts'),
        '--gate-set', str(tmp_path / 'golden.jsonl'),
        '--private-runner', str(tmp_path / 'private-runner.py')],
        capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1],
        env={'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')})
    assert result.returncode == 1
    # The legacy flags still work; off a terminal the deprecation is in the receipt only.
    assert not result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith('FAIL quoth-nightly receipt=')
    receipt = Path(lines[0].split('receipt=', 1)[1])
    assert json.loads(receipt.read_text())['outcome'] == 'FAIL'
    assert json.loads(receipt.read_text())['deprecated'] == ['private_runner']
    assert lines[1] == ('RED quoth-heartbeat serving_pointer_invalid,last_run_fail,'
                        'freshness_unconfirmed')
    beat = json.loads((tmp_path / 'heartbeat.json').read_text())
    assert beat['status'] == 'red' and beat['last_run']['outcome'] == 'FAIL'


def test_golden_is_required(tmp_path, capsys):
    from quoth.cli import main
    # The packaged fixture set must never silently stand in for the install's private set.
    with pytest.raises(SystemExit) as exc:
        main(['refresh-nightly', '--pointer', str(tmp_path / 'p'), '--vault', str(tmp_path),
              '--staging', str(tmp_path), '--receipts', str(tmp_path),
              '--private-runner', str(tmp_path / 'r.py')])
    assert exc.value.code == 2 and '--gate-set' in capsys.readouterr().err
