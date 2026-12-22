"""Real local CLI/build/evidence consumption with synthetic gold and vectors."""
import json
from pathlib import Path
import signal
import sqlite3
import time

import numpy as np
import pytest

from quoth import nightly
from quoth.cli import main
from quoth.freshness import successor
from quoth.refresh import sha
from test_nightly import setup, suite_eval, suite_file
from test_refresh import FakeEmbedder
from conftest import gate_set


class QueryFake(FakeEmbedder):
    def embed_query(self, text):
        vector = np.zeros(1024, dtype='<f4')
        vector[0] = 1
        return vector


def corpus(tmp_path, paths):
    """A one-set suite of 40 synthetic rows (row i's gold is `paths(i)`)."""
    rows = [{'id': f'q{i}', 'question': f'SYNTHETIC SECRET question {i}', 'kind': 'ordinary',
             'expected_paths': paths(i)} for i in range(40)]
    golden = gate_set(tmp_path / 'golden.jsonl', rows)
    return suite_file(tmp_path, [{'id': 'guard', 'path': golden.name, 'role': 'regression'}], fixture='tests')


def test_real_pair_rename_and_deletion_resolve_on_the_suite_gate(tmp_path):
    src, vault, pointer = setup(tmp_path)
    (vault / 'deleted.md').rename(vault / 'renamed.md')
    suite = nightly.gate_suite(corpus(tmp_path, lambda i: ['a.md', 'deleted.md']), 'tests')[0]
    before = sha(src)
    target = tmp_path / 'candidate.db'
    successor(src, target, vault, embedder=QueryFake())

    def evaluate(current, candidate, run):
        return nightly.evaluate_suite_pair(current, candidate, suite, tmp_path / run,
                                           run_embedder=QueryFake)

    comparison, evidence = evaluate(src, target, 'first')
    assert comparison['exit'] == 0
    drift = {'renamed': 40, 'stale': 0, 'ids': sorted(f'q{i}' for i in range(40))}
    assert evidence['gold_drift'] == drift
    # Once the renamed snapshot serves, frozen gold must still resolve next night
    # using its retained old identity, not turn into newly stale gold.
    comparison, evidence = evaluate(target, target, 'served')
    assert comparison['exit'] == 0 and evidence['gold_drift'] == drift
    # A deleted gold note makes the whole row stale.
    suite = nightly.gate_suite(corpus(tmp_path, lambda i: ['renamed.md'] if i == 0 else ['a.md']), 'tests')[0]
    (vault / 'renamed.md').unlink()
    changed = tmp_path / 'changed.db'
    successor(src, changed, vault, embedder=QueryFake())
    comparison, evidence = evaluate(src, changed, 'deleted')
    assert evidence['gold_drift'] == {'renamed': 0, 'stale': 1, 'ids': ['q0']}
    assert sha(src) == before and pointer.resolve() == src


def test_excessive_drift_fails_the_run_with_an_ids_only_receipt(tmp_path, monkeypatch):
    src, vault, pointer = setup(tmp_path)
    (vault / 'deleted.md').unlink()
    suite = corpus(tmp_path, lambda i: ['deleted.md'] if i < 5 else ['a.md'])
    monkeypatch.setattr(nightly, 'get_embedder', lambda *a, **kw: QueryFake())
    result = nightly.run(pointer, vault, tmp_path / 'stage', tmp_path / 'receipts',
                         suite=suite, suite_fixture='tests', embedder=QueryFake())
    assert result['outcome'] == 'FAIL' and result['reasons'] == ['gold_drift_excessive']
    saved = json.loads(Path(result['receipt']).read_text())
    assert saved['gold_drift'] == {'renamed': 0, 'stale': 5, 'ids': [f'q{i}' for i in range(5)]}
    assert pointer.resolve() == src
    assert 'SYNTHETIC SECRET' not in json.dumps(saved) and 'deleted.md' not in json.dumps(saved)


def test_cli_deadline_receipt_checkpoint_committed_batch_and_resume(tmp_path, monkeypatch, capsys):
    src, vault, pointer = setup(tmp_path)
    (vault / 'new.md').write_text('# New\nSynthetic evidence.')
    calls = 0
    def slow_second():
        nonlocal calls
        calls += 1
        if calls == 2:
            time.sleep(2)
    embedder = QueryFake(slow_second)
    original = nightly.run
    def configured(*a, **kw):
        return original(*a, **kw, embedder=embedder, batch_size=1,
            suite_evaluate=suite_eval(),
            self_check=lambda *a: {'synthetic': True})
    monkeypatch.setattr(nightly, 'run', configured)
    staging, receipts = tmp_path / 'stage', tmp_path / 'receipts'
    args = ['refresh-nightly', '--pointer', str(pointer), '--vault', str(vault),
            '--staging', str(staging), '--receipts', str(receipts),
            '--suite', str(suite_file(tmp_path)), '--deadline-seconds', '0.5']
    handler = signal.getsignal(signal.SIGALRM)
    before = sha(src)
    # INCOMPLETE is non-zero so the scheduler cannot report a stuck refresh as ok.
    assert main(args) == 3
    line, red = capsys.readouterr().out.strip().splitlines()
    assert line.startswith('INCOMPLETE quoth-nightly receipt=')
    assert red.startswith('RED quoth-heartbeat ') and 'last_run_incomplete' in red
    cold = json.loads(Path(line.split('receipt=', 1)[1]).read_text())
    target = Path(cold['candidate'])
    assert cold['reasons'] == ['internal_deadline']
    assert cold['seconds']['total'] < 1.5
    assert cold['serving_quality'] == {'status': 'deferred', 'reason': 'internal_deadline'}
    assert target.with_suffix('.checkpoint.json').is_file()
    assert not target.with_suffix('.manifest.json').exists()
    assert nightly.resumable_target(staging, before) == target
    with sqlite3.connect(target) as conn:
        committed = conn.execute('SELECT chunk_id, vector FROM embeddings ORDER BY chunk_id').fetchall()
    assert pointer.resolve() == src and sha(src) == before
    assert signal.getsignal(signal.SIGALRM) == handler
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)
    embedder = QueryFake()
    assert main(args[:-2]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith('SWITCH quoth-nightly receipt=')
    resumed = json.loads(Path(line.split('receipt=', 1)[1]).read_text())
    assert resumed['resumed_from'] == resumed['candidate'] == str(target)
    assert pointer.resolve() == target and sha(src) == before
    assert not target.with_suffix('.checkpoint.json').exists()
    with sqlite3.connect(target) as conn:
        vectors = conn.execute('SELECT chunk_id, vector FROM embeddings ORDER BY chunk_id').fetchall()
        current = {r[0] for r in conn.execute(
            'SELECT c.id FROM chunks c JOIN source_versions v ON v.id = c.source_version_id'
            ' WHERE v.is_current = 1')}
    # Committed vectors of current chunks survive the resume; retired ones are pruned.
    assert all(row in vectors for row in committed if row[0] in current)
    print('synthetic cold/resumed seconds:', json.dumps({'cold': cold['seconds'], 'resumed': resumed['seconds']}))


@pytest.mark.parametrize('phase', ['eval', 'self_check'])
def test_deadline_outside_build_still_receipts_and_safe_pointer(tmp_path, phase):
    src, vault, pointer = setup(tmp_path)
    def slow(*a, **kw):
        time.sleep(2)
    settings = dict(suite_evaluate=suite_eval(), self_check=lambda *a: {})
    settings[{'eval': 'suite_evaluate', 'self_check': 'self_check'}[phase]] = slow
    args = (pointer, vault, tmp_path / 'stage', tmp_path / 'receipts')
    result = nightly.run(*args, suite=suite_file(tmp_path), embedder=QueryFake(), deadline_seconds=.5,
                         **settings)
    assert Path(result['receipt']).is_file()
    assert result['seconds']['total'] < 1.5
    assert result['outcome'] == 'INCOMPLETE' and pointer.resolve() == src
    assert result['serving_quality'] == {'status': 'deferred', 'reason': 'internal_deadline'}
    if phase == 'self_check':
        assert result['rollback'] == 'restored_previous'
    candidate = Path(result['candidate'])
    frozen_before = sha(candidate)
    resumed = nightly.run(*args, suite=suite_file(tmp_path), embedder=QueryFake(),
                          suite_evaluate=suite_eval(), self_check=lambda *a: {})
    assert resumed['outcome'] == 'SWITCH'
    assert resumed['reused_frozen_from'] == str(candidate)
    assert pointer.resolve() == candidate and sha(candidate) == frozen_before


def test_frozen_reuse_ignores_symlinks_bad_contract_and_stale_source(tmp_path):
    src, vault, pointer = setup(tmp_path)
    staging = tmp_path / 'stage'
    staging.mkdir()
    target = staging / 'nightly-frozen.db'
    successor(src, target, vault, embedder=QueryFake())
    (staging / 'nightly-link.db').symlink_to(target)
    (staging / 'nightly-dangling.db').symlink_to(staging / 'absent.db')
    assert nightly.reusable_frozen_target(staging, sha(src), vault) == target
    assert nightly.reusable_frozen_target(staging, 'a' * 64, vault) is None
    (vault / 'a.md').write_text('# Source changed again\nNot fresh.')
    assert nightly.reusable_frozen_target(staging, sha(src), vault) is None


def test_successful_receipt_drift_report_is_ids_only(tmp_path):
    from test_nightly import run
    report = {'renamed': 1, 'stale': 0, 'ids': ['q1'], 'paths': ['SECRET/private.md']}
    result, src, pointer = run(tmp_path, suite_evaluate=suite_eval(evidence={'gold_drift': report}))
    saved = json.loads(Path(result['receipt']).read_text())
    assert saved['outcome'] == 'SWITCH'
    assert saved['gold_drift'] == saved['eval']['gold_drift'] == {'renamed': 1, 'stale': 0, 'ids': ['q1']}
    assert 'SECRET' not in json.dumps(saved)
